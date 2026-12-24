"""Public, point-in-time KXHIGHNY daily history; no credentials or model calls.

The market's current listing supplies immutable identifiers and contract terms.
Quotes, volume, and lagged signals come exclusively from older hourly candles.
A snapshot's closes_at is a one-hour replay decision window capped by Kalshi's
reported close time, not a claim that the market remained open throughout it.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from . import markets, weather
from .dataset import Dataset, Evidence, Settlement, Snapshot

_SERIES = "KXHIGHNY"
_NY = ZoneInfo("America/New_York")
_PAGE_LIMIT = 100
_MAX_PAGES = 10
_LAG_HOURS = 6
_DECISION_HOURS = 12
_MAX_QUOTE_AGE = 2 * 3600
_PERIOD = 3600


def _ts(value: object) -> int:
    return markets._time(value)


def _number(value: object, *, price: bool = False) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite() or number < 0 or (price and not 0 < number < 1):
        return None
    return float(number)


def _get(client: httpx.Client, path: str, params: dict | None = None) -> dict:
    """One fixed-host GET with bounded 429 backoff; never convert errors to empty data."""
    for attempt in range(3):
        response = client.get(markets.KALSHI + path, params=params, follow_redirects=False)
        if response.status_code == 429 and attempt < 2:
            retry = response.headers.get("Retry-After", "")
            try:
                delay = min(5.0, max(0.0, float(retry)))
            except ValueError:
                delay = 0.5 * 2**attempt
            time.sleep(delay)
            continue
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError("Invalid Kalshi response")
        return body
    raise AssertionError("unreachable")


def _pages(client: httpx.Client, path: str, event: str) -> list[dict]:
    cursor = ""
    seen = set()
    found = []
    for _ in range(_MAX_PAGES):
        params = {"event_ticker": event, "limit": _PAGE_LIMIT}
        if cursor:
            params["cursor"] = cursor
        body = _get(client, path, params)
        rows = body.get("markets")
        if not isinstance(rows, list):
            raise ValueError("Missing Kalshi market page")
        found.extend(row for row in rows if isinstance(row, dict))
        next_cursor = body.get("cursor") or ""
        if not isinstance(next_cursor, str):
            raise ValueError("Invalid Kalshi market cursor")
        if not next_cursor:
            return found
        if next_cursor in seen:
            raise ValueError("Repeated Kalshi market cursor")
        seen.add(next_cursor)
        cursor = next_cursor
    raise ValueError("Kalshi market page limit exceeded")


def _event_candidates(day: date) -> list[str]:
    return [
        f"{_SERIES}-{(day + timedelta(days=delta)).strftime('%y%b%d').upper()}"
        for delta in (-1, 0, 1)
    ]


def _eligible(raw: dict, day: date) -> bool:
    opened = _ts(raw.get("open_time"))
    created = _ts(raw.get("created_time"))
    return bool(
        raw.get("market_type") == "binary"
        and isinstance(raw.get("ticker"), str)
        and raw["ticker"].startswith(str(raw.get("event_ticker")) + "-")
        and raw.get("event_ticker") in _event_candidates(day)
        and opened > 0
        and created > 0
        and datetime.fromtimestamp(opened, _NY).date() == day
        and isinstance(raw.get("title"), str)
        and raw["title"]
        and isinstance(raw.get("rules_primary"), str)
        and "temperature" in raw["rules_primary"].lower()
        and (
            "clinyc" in raw["rules_primary"].lower()
            or "central park" in raw["rules_primary"].lower()
        )
        and weather._bounds(raw) is not None
    )


def _cutoff(client: httpx.Client) -> int:
    body = _get(client, "/historical/cutoff")
    stamp = _ts(body.get("market_settled_ts"))
    if stamp <= 0:
        raise ValueError("Missing Kalshi historical cutoff")
    return stamp


def _close(candle: dict, field: str) -> float | None:
    side = candle.get(field)
    if not isinstance(side, dict):
        return None
    return _number(side.get("close_dollars", side.get("close")), price=True)


def _pick_earlier(candles: list[dict], opened: int, target: int) -> dict | None:
    eligible = [
        c
        for c in candles
        if isinstance(c.get("end_period_ts"), int)
        and opened <= c["end_period_ts"] <= target
        and target - c["end_period_ts"] <= _MAX_QUOTE_AGE
    ]
    return max(eligible, key=lambda c: c["end_period_ts"], default=None)


def _pick_decision(candles: list[dict], opened: int, target: int) -> dict | None:
    # The quote becomes observable at the end of its own period. Never execute
    # at +12h using a candle that ended before +12h.
    eligible = [
        c
        for c in candles
        if isinstance(c.get("end_period_ts"), int)
        and opened <= c["end_period_ts"]
        and target <= c["end_period_ts"] <= target + _PERIOD
    ]
    return min(eligible, key=lambda c: c["end_period_ts"], default=None)


def _build(raw: dict, candles: list[dict]) -> tuple[Snapshot, Evidence | None]:
    opened = _ts(raw["open_time"])
    created = _ts(raw["created_time"])
    closed = _ts(raw.get("close_time"))
    if closed <= opened:
        raise ValueError("Missing or invalid Kalshi close time")
    decision = _pick_decision(candles, opened, opened + _DECISION_HOURS * 3600)
    at = decision["end_period_ts"] if decision else opened + _DECISION_HOURS * 3600
    if at <= created:
        raise ValueError("Kalshi market created after replay decision")
    if at >= closed:
        raise ValueError("Replay decision at or after Kalshi close")
    ask = _close(decision, "yes_ask") if decision else None
    bid = _close(decision, "yes_bid") if decision else None
    if ask is not None and bid is not None and bid > ask:
        ask = bid = None
    no_ask = float(Decimal(1) - Decimal(str(bid))) if bid is not None else None
    volume = (
        sum(
            (_number(c.get("volume_fp", c.get("volume"))) or 0.0)
            for c in candles
            if isinstance(c.get("end_period_ts"), int) and opened <= c["end_period_ts"] <= at
        )
        if decision
        else 0.0
    )
    rules = "\n".join(str(raw[k]) for k in ("rules_primary", "rules_secondary") if raw.get(k))
    if decision is None:
        rules += "\nHistorical replay: no decision candle at or after the target; unpriced."
    snapshot = Snapshot(
        venue="kalshi",
        ticker=raw["ticker"],
        event=raw["event_ticker"],
        title=raw["title"],
        category="Weather",
        rules=rules,
        created_at=created,
        opens_at=opened,
        closes_at=min(at + 3600, closed),
        as_of=at,
        yes_ask=ask,
        no_ask=no_ask,
        yes_size=None,
        no_size=None,
        volume=volume,
        status="open",
    )
    earlier = _pick_earlier(candles, opened, opened + _LAG_HOURS * 3600)
    evidence = None
    if decision and earlier and earlier["end_period_ts"] <= at - _PERIOD:
        old_ask, old_bid = _close(earlier, "yes_ask"), _close(earlier, "yes_bid")
        if old_ask is not None and old_bid is not None and old_bid <= old_ask:
            midpoint = float((Decimal(str(old_ask)) + Decimal(str(old_bid))) / 2)
            previous_at = earlier["end_period_ts"]
            evidence = Evidence(
                event=raw["ticker"],
                source="Kalshi hourly candlestick",
                url=f"{markets.KALSHI}/series/{_SERIES}/markets/{quote(raw['ticker'], safe='')}/candlesticks",
                text="Earlier two-sided YES bid/ask midpoint; no future candle used.",
                published_at=previous_at,
                available_at=previous_at,
                signal=midpoint,
            )
    return snapshot, evidence


def _settlement(raw: dict, quote_at: int) -> Settlement | None:
    if raw.get("status") != "finalized":
        return None
    outcome = {"yes": 1, "no": 0}.get(raw.get("result"))
    at = _ts(raw.get("settlement_ts"))
    if outcome is None or at <= quote_at or at > int(time.time()):
        return None
    return Settlement(ticker=raw["ticker"], settled_at=at, outcome=outcome)


def _day(
    client: httpx.Client, day: date, cutoff: int, page_cache: dict[tuple[str, str], list[dict]]
) -> Dataset | None:
    now = int(time.time())
    current_day = day == datetime.fromtimestamp(now, _NY).date()
    raw_by_ticker: dict[str, dict] = {}
    for event in _event_candidates(day):
        for path in ("/markets", "/historical/markets"):
            key = (path, event)
            if key not in page_cache:
                page_cache[key] = _pages(client, path, event)
            for raw in page_cache[key]:
                if _eligible(raw, day):
                    ticker = raw["ticker"]
                    # Prefer the archived copy if both partitions briefly contain it.
                    if ticker not in raw_by_ticker or path.startswith("/historical/"):
                        raw_by_ticker[ticker] = raw
    if not raw_by_ticker:
        return None
    snapshots, evidence, settlements = [], [], []
    for raw in raw_by_ticker.values():
        opened = _ts(raw["open_time"])
        if current_day and opened + _DECISION_HOURS * 3600 > now:
            continue
        settled = _ts(raw.get("settlement_ts"))
        ticker = quote(raw["ticker"], safe="")
        path = (
            f"/historical/markets/{ticker}/candlesticks"
            if settled and settled < cutoff
            else f"/series/{_SERIES}/markets/{ticker}/candlesticks"
        )
        body = _get(
            client,
            path,
            {
                "start_ts": opened,
                "end_ts": min(opened + (_DECISION_HOURS + 1) * 3600, now)
                if current_day
                else opened + (_DECISION_HOURS + 1) * 3600,
                "period_interval": 60,
            },
        )
        if body.get("ticker") != raw["ticker"] or not isinstance(body.get("candlesticks"), list):
            raise ValueError("Mismatched Kalshi candle response")
        candles = [
            c
            for c in body["candlesticks"]
            if isinstance(c, dict)
            and (
                not current_day
                or (isinstance(c.get("end_period_ts"), int) and c["end_period_ts"] <= now)
            )
        ]
        if current_day and _pick_decision(candles, opened, opened + _DECISION_HOURS * 3600) is None:
            continue
        built = _build(raw, candles)
        snapshot, earlier = built
        if current_day and (snapshot.yes_ask is None or snapshot.no_ask is None):
            continue
        snapshots.append(snapshot)
        if earlier:
            evidence.append(earlier)
        final = _settlement(raw, snapshot.as_of)
        if final:
            settlements.append(final)
    if not snapshots:
        return None
    return Dataset(
        name=f"KXHIGHNY opened {day.isoformat()}",
        snapshots=snapshots,
        evidence=evidence,
        settlements=settlements,
    )


def fetch_days(days: list[date], progress: Callable[[date], None]) -> dict[date, Dataset | None]:
    """Fetch only supplied days. Call progress once after each successful day."""
    if not callable(progress):
        raise TypeError("progress must be callable")
    unique = list(dict.fromkeys(days))
    if any(type(day) is not date for day in unique):
        raise TypeError("days must contain datetime.date values")
    result: dict[date, Dataset | None] = {}
    if not unique:
        return result
    with httpx.Client(timeout=10, follow_redirects=False, trust_env=False) as client:
        cutoff = _cutoff(client)
        page_cache: dict[tuple[str, str], list[dict]] = {}
        for day in unique:
            result[day] = _day(client, day, cutoff, page_cache)
            progress(day)
    return result


def refresh_settlements(data: Dataset) -> Dataset:
    """Recheck unresolved known tickers, without fetching any candlesticks."""
    if not isinstance(data, Dataset):
        raise TypeError("data must be a Dataset")
    known = {
        s.ticker: s
        for s in data.snapshots
        if s.venue == "kalshi"
        and weather._EVENT.fullmatch(s.event)
        and s.ticker.startswith(s.event + "-")
    }
    existing = {s.ticker for s in data.settlements}
    added = []
    with httpx.Client(timeout=10, follow_redirects=False, trust_env=False) as client:
        for ticker, snapshot in known.items():
            if ticker in existing:
                continue
            safe = quote(ticker, safe="")
            raw = None
            for path in (f"/historical/markets/{safe}", f"/markets/{safe}"):
                try:
                    body = _get(client, path)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 404:
                        continue
                    raise
                raw = body.get("market")
                if not isinstance(raw, dict) or raw.get("ticker") != ticker:
                    raise ValueError("Mismatched Kalshi market lookup")
                break
            if raw is None:
                raise ValueError("Kalshi market unavailable in both partitions")
            latest_quote = max(s.as_of for s in data.snapshots if s.ticker == ticker)
            final = _settlement(raw, latest_quote)
            if final:
                added.append(final)
    if not added:
        return data
    return Dataset.model_validate(
        {
            **data.model_dump(),
            "settlements": [
                *[s.model_dump() for s in data.settlements],
                *[s.model_dump() for s in added],
            ],
        }
    )
