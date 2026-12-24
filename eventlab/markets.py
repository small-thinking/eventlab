"""Read-only market discovery and quote refresh for two US event venues.

Checkpoint dictionaries are JSON-serializable. Persist a discovery batch and its
returned checkpoint atomically; replay after a crash is safe when callers upsert
markets by (venue, ticker).
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

import httpx

KALSHI = "https://external-api-read.kalshi.com/trade-api/v2"
POLYMARKET_US = "https://gateway.polymarket.us"
PAGE_SIZE = 50
OVERLAP = 120


def _get(client: httpx.Client, base: str, path: str, params: dict | None = None) -> dict:
    response = client.get(base + path, params=params)
    response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict):
        raise ValueError("Expected a JSON object from market API")
    return body


def _number(value: object, *, low: float = 0, high: float | None = None) -> float | None:
    if isinstance(value, dict):
        value = value.get("value")
    if isinstance(value, bool) or value is None:
        return None
    try:
        decimal = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not decimal.is_finite() or decimal < Decimal(str(low)):
        return None
    if high is not None and decimal > Decimal(str(high)):
        return None
    return float(decimal)


def _time(value: object) -> int:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return int(parsed.timestamp())
        except ValueError:
            pass
    return 0


def _kalshi_status(raw: dict) -> tuple[str, int | None]:
    result = str(raw.get("result") or "").lower()
    status = str(raw.get("status") or "").lower()
    outcome = {"yes": 1, "no": 0}.get(result)
    if status == "finalized" and outcome is not None:
        return "settled", outcome
    return {
        "active": "open",
        "inactive": "paused",
        "paused": "paused",
        "closed": "closed",
        "determined": "closed",
        "disputed": "closed",
        "amended": "closed",
        "finalized": "closed",
        "initialized": "upcoming",
        "unopened": "upcoming",
    }.get(status, "paused"), None


def _kalshi(raw: dict, now: int) -> dict | None:
    ticker = raw.get("ticker")
    if not isinstance(ticker, str) or not ticker or raw.get("market_type") not in (None, "binary"):
        return None
    created, opens, closes = (
        _time(raw.get(key)) for key in ("created_time", "open_time", "close_time")
    )
    if not (created > 0 and opens > 0 and closes > opens):
        return None
    status, outcome = _kalshi_status(raw)
    yes = _number(raw.get("yes_ask_dollars"), high=1) if status == "open" else None
    no = _number(raw.get("no_ask_dollars"), high=1) if status == "open" else None
    yes_size = _number(raw.get("yes_ask_size_fp")) if yes is not None else None
    no_size = _number(raw.get("yes_bid_size_fp")) if no is not None else None
    return {
        "venue": "kalshi",
        "ticker": ticker,
        "event": str(raw.get("event_ticker") or ticker),
        "title": str(raw.get("title") or ""),
        "category": str(raw.get("category") or ""),
        "rules": "\n".join(str(raw[k]) for k in ("rules_primary", "rules_secondary") if raw.get(k)),
        "created_at": created,
        "opens_at": opens,
        "closes_at": closes,
        "as_of": now,
        "yes_ask": yes,
        "no_ask": no,
        "yes_size": yes_size,
        "no_size": no_size,
        "volume": _number(raw.get("volume_fp")) or 0.0,
        "status": status,
        "outcome": outcome,
    }


def _poly_status(raw: dict) -> str:
    status = str(raw.get("status") or raw.get("ep3Status") or "").upper()
    if "SETTLED" in status or "RESOLVED" in status:
        return "closed"  # settlement endpoint establishes the binary outcome
    if raw.get("closed") is True or "EXPIRED" in status or "TERMINATED" in status:
        return "closed"
    if "SUSPENDED" in status or "HALTED" in status:
        return "paused"
    if "PREOPEN" in status or "UPCOMING" in status:
        return "upcoming"
    if raw.get("active") is True or status in ("MARKET_STATE_OPEN", "MARKET_STATUS_OPEN", "OPEN"):
        return "open"
    return "paused"


def _poly(raw: dict, now: int) -> dict | None:
    ticker = raw.get("slug")
    if not isinstance(ticker, str) or not ticker:
        return None
    created, opens, closes = (_time(raw.get(key)) for key in ("createdAt", "startDate", "endDate"))
    if not (created > 0 and opens > 0 and closes > opens):
        return None
    status = _poly_status(raw)
    meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    title = str(raw.get("question") or raw.get("title") or "")
    option = raw.get("title")
    if option and option != title:
        title = f"{title} · {option}"
    # Market-side display quotes may be stale and have no executable quantity.
    # Only a fresh order book can supply the ask and size used for a paper fill.
    return {
        "venue": "polymarket_us",
        "ticker": ticker,
        "event": str(meta.get("event_id") or raw.get("eventId") or ticker),
        "title": title,
        "category": str(raw.get("category") or ""),
        "rules": str(raw.get("description") or "")
        + ("\n" + str(raw["importantUpdate"]) if raw.get("importantUpdate") else ""),
        "created_at": created,
        "opens_at": opens,
        "closes_at": closes,
        "as_of": now,
        "yes_ask": None,
        "no_ask": None,
        "yes_size": None,
        "no_size": None,
        "volume": _number(raw.get("volume")) or 0.0,
        "status": status,
        "outcome": None,
    }


def _poly_book(
    raw: dict,
) -> tuple[float | None, float | None, float | None, float | None, str | None]:
    book = raw.get("marketData")
    if not isinstance(book, dict):
        raise ValueError("Missing Polymarket US order book")
    offers = book.get("offers") if isinstance(book.get("offers"), list) else []
    bids = book.get("bids") if isinstance(book.get("bids"), list) else []
    valid_offers = [
        (p, q)
        for entry in offers
        if isinstance(entry, dict)
        if (p := _number(entry.get("px"), high=1)) is not None
        if (q := _number(entry.get("qty"))) is not None and q > 0
    ]
    valid_bids = [
        (p, q)
        for entry in bids
        if isinstance(entry, dict)
        if (p := _number(entry.get("px"), high=1)) is not None
        if (q := _number(entry.get("qty"))) is not None and q > 0
    ]
    ask = min(valid_offers, default=(None, None))
    bid = max(valid_bids, default=(None, None))
    # Shorting one YES instrument is the NO exposure. Its cash cost is 1 - bid.
    no_ask = float(Decimal(1) - Decimal(str(bid[0]))) if bid[0] is not None else None
    return ask[0], no_ask, ask[1], bid[1], book.get("state")


def discover(
    venue: str, checkpoint: dict, now: int, *, client: httpx.Client | None = None
) -> tuple[list[dict], dict]:
    """Fetch one page. Caller persists rows and checkpoint together.

    Kalshi scans a frozen creation-time window and resumes by cursor. Polymarket
    uses a bounded offset scan with page overlap and restarts after the final page.
    """
    if venue not in ("kalshi", "polymarket_us"):
        raise ValueError(f"Unknown venue: {venue}")
    if not isinstance(checkpoint, dict):
        raise TypeError("checkpoint must be a dict")
    owned = client is None
    client = client or httpx.Client(timeout=10, headers={"User-Agent": "eventlab-read-only/1"})
    try:
        if venue == "kalshi":
            upper = int(checkpoint.get("upper") or now) if checkpoint.get("cursor") else now
            lower = int(checkpoint.get("lower", max(0, upper - 7 * 86400)))
            cursor = checkpoint.get("cursor") or ""
            params = {
                "limit": PAGE_SIZE,
                "min_created_ts": lower,
                "max_created_ts": upper,
                "mve_filter": "exclude",
            }
            if cursor:
                params["cursor"] = cursor
            body = _get(client, KALSHI, "/markets", params)
            raws = body.get("markets")
            if not isinstance(raws, list):
                raise ValueError("Missing Kalshi markets list")
            next_cursor = body.get("cursor") or ""
            if next_cursor == cursor and cursor:
                raise ValueError("Kalshi repeated a pagination cursor")
            next_checkpoint = (
                {"lower": lower, "upper": upper, "cursor": next_cursor}
                if next_cursor
                else {"lower": max(0, upper - OVERLAP), "upper": now, "cursor": ""}
            )
            return [
                market for raw in raws if isinstance(raw, dict) if (market := _kalshi(raw, now))
            ], next_checkpoint
        offset = max(0, int(checkpoint.get("offset") or 0))
        # Overlap one tenth of a page to tolerate inserts in a shifting offset listing.
        query_offset = max(0, offset - PAGE_SIZE // 10) if offset else 0
        body = _get(
            client,
            POLYMARKET_US,
            "/v1/markets",
            {
                "limit": PAGE_SIZE,
                "offset": query_offset,
                "active": "true",
                "closed": "false",
                "orderBy": "createdAt",
                "orderDirection": "desc",
            },
        )
        raws = body.get("markets")
        if not isinstance(raws, list):
            raise ValueError("Missing Polymarket US markets list")
        next_offset = 0 if len(raws) < PAGE_SIZE else query_offset + len(raws)
        return [market for raw in raws if isinstance(raw, dict) if (market := _poly(raw, now))], {
            "offset": next_offset
        }
    finally:
        if owned:
            client.close()


def refresh(market: dict, now: int, *, client: httpx.Client | None = None) -> dict:
    """Refresh listing state, executable top-of-book, and final outcome."""
    venue, ticker = market["venue"], market["ticker"]
    if venue not in ("kalshi", "polymarket_us"):
        raise ValueError(f"Unknown venue: {venue}")
    owned = client is None
    client = client or httpx.Client(timeout=10, headers={"User-Agent": "eventlab-read-only/1"})
    try:
        path_ticker = quote(ticker, safe="")
        if venue == "kalshi":
            body = _get(client, KALSHI, f"/markets/{path_ticker}")
            raw = body.get("market")
            if not isinstance(raw, dict) or raw.get("ticker") != ticker:
                raise ValueError("Kalshi market lookup mismatch")
            current = _kalshi(raw, now)
            if current is None:
                raise ValueError("Unsupported Kalshi market")
            return {**market, **current}
        body = _get(client, POLYMARKET_US, f"/v1/market/slug/{path_ticker}")
        raw = body.get("market")
        if not isinstance(raw, dict) or raw.get("slug") != ticker:
            raise ValueError("Polymarket US market lookup mismatch")
        current = _poly(raw, now)
        if current is None:
            raise ValueError("Missing Polymarket US market times")
        if current["status"] == "open":
            payload = _get(client, POLYMARKET_US, f"/v1/markets/{path_ticker}/book")
            ask, no_ask, ask_size, bid_size, state = _poly_book(payload)
            book = payload["marketData"]
            if book.get("marketSlug", ticker) != ticker:
                raise ValueError("Mismatched quote")
            stats = book.get("stats") or {}
            volume = _number(stats.get("sharesTraded"))
            if volume is not None:
                current["volume"] = volume
            stamp = _time(book.get("transactTime"))
            if stamp:
                current["as_of"] = min(stamp, now)
            if state and state != "MARKET_STATE_OPEN":
                current["status"] = "upcoming" if state == "MARKET_STATE_PREOPEN" else "paused"
            else:
                current.update(yes_ask=ask, no_ask=no_ask, yes_size=ask_size, no_size=bid_size)
        if current["status"] == "closed":
            response = client.get(POLYMARKET_US + f"/v1/markets/{path_ticker}/settlement")
            if response.status_code != 404:
                response.raise_for_status()
                settled = response.json()
                if isinstance(settled, dict) and settled.get("slug") == ticker:
                    value = _number(settled.get("settlement"), high=1)
                    if value in (0.0, 1.0):
                        current["outcome"] = int(value)
                        current["status"] = "settled"
        return current
    finally:
        if owned:
            client.close()
