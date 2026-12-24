"""One-page NYC high-temperature capture and observed Kalshi settlement enrichment."""

from __future__ import annotations

import re
import time
from datetime import date
from decimal import Decimal, InvalidOperation

import httpx

from . import markets
from .dataset import Dataset, Settlement, Snapshot

_SERIES = "KXHIGHNY"
_EVENT = re.compile(r"^KXHIGHNY-\d{2}[A-Z]{3}\d{2}$")


def _integer(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite() or number != number.to_integral_value():
        return None
    return int(number)


def _bounds(raw: dict) -> tuple[int | None, int | None] | None:
    kind = raw.get("strike_type")
    floor, cap = _integer(raw.get("floor_strike")), _integer(raw.get("cap_strike"))
    if kind == "greater" and floor is not None and raw.get("cap_strike") is None:
        return floor + 1, None
    if kind == "less" and cap is not None and raw.get("floor_strike") is None:
        return None, cap - 1
    if kind == "between" and floor is not None and cap is not None and floor <= cap:
        return floor, cap
    return None


def _event_ticker(day: date) -> str:
    month = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()[day.month - 1]
    return f"{_SERIES}-{day.year % 100:02d}{month}{day.day:02d}"


def capture(day: date) -> tuple[Dataset, dict[str, tuple[int | None, int | None]]]:
    """Capture the open contracts for one date from exactly one public GET.

    Skips anything that cannot be represented as an integer high-temperature
    interval or a point-in-time Snapshot. A nonempty cursor fails closed.
    """
    if type(day) is not date:
        raise TypeError("day must be a datetime.date")
    expected_event = _event_ticker(day)
    with httpx.Client(timeout=10, follow_redirects=False, trust_env=False) as client:
        payload = markets._get(
            client,
            markets.KALSHI,
            "/markets",
            {"series_ticker": _SERIES, "status": "open", "limit": 50},
        )
    observed_at = int(time.time())
    if payload.get("cursor"):
        raise ValueError("Incomplete KXHIGHNY market page")
    rows = payload.get("markets")
    if not isinstance(rows, list):
        raise ValueError("Missing KXHIGHNY markets")
    snapshots: list[Snapshot] = []
    intervals: dict[str, tuple[int | None, int | None]] = {}
    for raw in rows:
        if not isinstance(raw, dict) or raw.get("event_ticker") != expected_event:
            continue
        rules = raw.get("rules_primary")
        if not isinstance(rules, str):
            continue
        terms = rules.lower()
        if (
            "temperature" not in terms
            or not ("clinyc" in terms or "central park" in terms)
            or not ("maximum" in terms or "highest" in terms)
            or not str(raw.get("ticker")).startswith(expected_event + "-")
        ):
            continue
        bounds = _bounds(raw)
        if bounds is None:
            continue
        normalized = markets._kalshi(raw, observed_at)
        if normalized is None or normalized["status"] != "open":
            continue
        if normalized["ticker"] in intervals or not normalized["title"]:
            continue
        normalized.pop("outcome", None)
        normalized["category"] = normalized["category"] or "Weather"
        for side in ("yes", "no"):
            quote = normalized[f"{side}_ask"]
            if quote is None or not 0 < quote < 1:
                normalized[f"{side}_ask"] = None
                normalized[f"{side}_size"] = None
        try:
            snapshot = Snapshot.model_validate(normalized)
        except ValueError:
            continue
        snapshots.append(snapshot)
        intervals[snapshot.ticker] = bounds
    if not snapshots:
        raise ValueError("No eligible KXHIGHNY markets for requested day")
    return Dataset(
        name=f"NYC high {day.isoformat()}", snapshots=snapshots, evidence=[], settlements=[]
    ), intervals


def resolve(data: Dataset) -> Dataset:
    """Append only settlements observed after the last quote of known NYC contracts."""
    if not isinstance(data, Dataset):
        raise TypeError("data must be a Dataset")
    already = {item.ticker for item in data.settlements}
    latest: dict[str, Snapshot] = {}
    for row in data.snapshots:
        if row.venue != "kalshi" or not _EVENT.fullmatch(row.event):
            continue
        if not row.ticker.startswith(row.event + "-"):
            continue
        if row.ticker not in latest or row.as_of > latest[row.ticker].as_of:
            latest[row.ticker] = row
    added: list[Settlement] = []
    for ticker, row in latest.items():
        if ticker in already:
            continue
        current = markets.refresh({**row.model_dump(), "outcome": None}, int(time.time()))
        observed_at = int(time.time())
        if current.get("status") != "settled" or current.get("outcome") not in (0, 1):
            continue
        if observed_at <= row.as_of:
            continue
        added.append(Settlement(ticker=ticker, settled_at=observed_at, outcome=current["outcome"]))
    if not added:
        return data
    return Dataset.model_validate(
        {
            **data.model_dump(),
            "settlements": [
                *[item.model_dump() for item in data.settlements],
                *[item.model_dump() for item in added],
            ],
        }
    )
