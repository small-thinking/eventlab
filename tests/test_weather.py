from datetime import date, datetime, timezone

import pytest

from eventlab import markets, weather
from eventlab.dataset import Dataset, Snapshot

DAY = date(2026, 12, 25)
EVENT = "KXHIGHNY-26DEC25"
OBSERVED = int(datetime(2026, 12, 24, 18, tzinfo=timezone.utc).timestamp())
RULES = "The market resolves Yes if the highest temperature in Central Park is in range."


def raw(suffix, strike_type, floor=None, cap=None, **changes):
    row = {
        "ticker": f"{EVENT}-{suffix}",
        "event_ticker": EVENT,
        "market_type": "binary",
        "title": f"NYC high {suffix}?",
        "rules_primary": RULES,
        "status": "active",
        "result": "",
        "created_time": "2026-12-20T00:00:00Z",
        "open_time": "2026-12-20T00:00:00Z",
        "close_time": "2026-12-25T23:00:00Z",
        "yes_ask_dollars": "0.25",
        "no_ask_dollars": "0.77",
        "yes_ask_size_fp": "5",
        "yes_bid_size_fp": "8",
        "volume_fp": "100",
        "strike_type": strike_type,
        "floor_strike": floor,
        "cap_strike": cap,
    }
    row.update(changes)
    return row


def capture_fixture(monkeypatch, items, *, cursor=""):
    calls = []

    def get(client, base, path, params):
        calls.append((base, path, params))
        return {"markets": items, "cursor": cursor}

    monkeypatch.setattr(markets, "_get", get)
    monkeypatch.setattr(weather.time, "time", lambda: OBSERVED)
    return calls


def test_capture_one_page_three_strike_shapes(monkeypatch):
    calls = capture_fixture(
        monkeypatch,
        [
            raw("T58", "greater", 58),
            raw("T51", "less", cap=51),
            raw("B57.5", "between", 57, 58),
            raw("WRONG", "greater", 10, event_ticker="OTHER-26DEC25"),
        ],
    )
    data, bounds = weather.capture(DAY)
    assert len(calls) == 1
    assert calls[0] == (
        markets.KALSHI,
        "/markets",
        {
            "series_ticker": "KXHIGHNY",
            "status": "open",
            "limit": 50,
        },
    )
    assert bounds == {
        f"{EVENT}-T58": (59, None),
        f"{EVENT}-T51": (None, 50),
        f"{EVENT}-B57.5": (57, 58),
    }
    assert data.name == "NYC high 2026-12-25"
    assert data.evidence == [] and data.settlements == []
    assert all(row.as_of == OBSERVED and row.category == "Weather" for row in data.snapshots)
    assert all(row.venue == "kalshi" and row.event == EVENT for row in data.snapshots)


def test_capture_removes_malformed_and_nonexecutable_quotes(monkeypatch):
    capture_fixture(
        monkeypatch,
        [
            raw(
                "VALID",
                "greater",
                58,
                yes_ask_dollars="1.0",
                no_ask_dollars="0",
                yes_ask_size_fp="50",
                yes_bid_size_fp="60",
            ),
            raw("BADSTRIKE", "greater", "NaN"),
            raw("BADTYPE", "equal", 58),
            raw("BADRULES", "less", cap=51, rules_primary="No rule supplied"),
            raw("WRONG_STATION", "greater", 58, rules_primary="Maximum temperature in Chicago"),
            raw("WRONG_METRIC", "greater", 58, rules_primary="Minimum temperature in Central Park"),
            raw("BADTIME", "between", 57, 58, close_time="bad"),
            raw("TOOLATE", "between", 57, 58, close_time="2026-12-23T00:00:00Z"),
            raw("WRONGEVENT", "greater", 58, event_ticker="KXHIGHNY-26DEC26"),
        ],
    )
    data, bounds = weather.capture(DAY)
    assert list(bounds) == [f"{EVENT}-VALID"]
    row = data.snapshots[0]
    assert row.yes_ask is None and row.no_ask is None
    assert row.yes_size is None and row.no_size is None


def test_capture_fails_closed_on_empty_or_truncated_page(monkeypatch):
    capture_fixture(monkeypatch, [raw("T58", "greater", 58)], cursor="next")
    with pytest.raises(ValueError, match="Incomplete"):
        weather.capture(DAY)
    capture_fixture(monkeypatch, [raw("BAD", "unknown", 58)])
    with pytest.raises(ValueError, match="No eligible"):
        weather.capture(DAY)


def test_resolve_only_known_finalized_and_observed_later(monkeypatch):
    capture_fixture(monkeypatch, [raw("T58", "greater", 58), raw("T51", "less", cap=51)])
    data, _ = weather.capture(DAY)
    clock = [OBSERVED + 60]
    monkeypatch.setattr(weather.time, "time", lambda: clock[0])
    calls = []

    def refresh(row, now):
        calls.append(row["ticker"])
        assert row["venue"] == "kalshi" and row["outcome"] is None
        if row["ticker"].endswith("T58"):
            return {**row, "status": "settled", "outcome": 1}
        return {**row, "status": "closed", "outcome": None}

    monkeypatch.setattr(markets, "refresh", refresh)
    resolved = weather.resolve(data)
    assert calls == [f"{EVENT}-T58", f"{EVENT}-T51"]
    assert [(x.ticker, x.settled_at, x.outcome) for x in resolved.settlements] == [
        (f"{EVENT}-T58", OBSERVED + 60, 1)
    ]
    calls.clear()
    assert weather.resolve(resolved) is resolved
    assert calls == [f"{EVENT}-T51"]
    clock[0] = OBSERVED
    assert weather.resolve(data).settlements == []


def test_resolve_never_fetches_non_weather_ticker(monkeypatch):
    capture_fixture(monkeypatch, [raw("T58", "greater", 58)])
    data, _ = weather.capture(DAY)
    original = data.snapshots[0]
    wrong = Snapshot.model_validate(
        {**original.model_dump(), "ticker": "OTHER-123", "event": "OTHER-EVENT"}
    )
    mixed = Dataset(name="mixed", snapshots=[original, wrong], evidence=[], settlements=[])
    calls = []

    def refresh(row, now):
        calls.append(row["ticker"])
        return {**row, "status": "closed", "outcome": None}

    monkeypatch.setattr(markets, "refresh", refresh)
    weather.resolve(mixed)
    assert calls == [original.ticker]
