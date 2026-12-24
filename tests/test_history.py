from datetime import date, datetime, timezone

import httpx
import pytest

from eventlab import history


def stamp(iso):
    return int(datetime.fromisoformat(iso).replace(tzinfo=timezone.utc).timestamp())


OPEN = stamp("2026-10-19T14:00:00")
EVENT = "KXHIGHNY-26OCT20"
TICKER = EVENT + "-T60"


def market(**changes):
    row = dict(
        ticker=TICKER,
        event_ticker=EVENT,
        market_type="binary",
        open_time="2026-10-19T14:00:00Z",
        created_time="2026-10-19T13:00:00Z",
        close_time="2026-10-20T17:00:00Z",
        title="NYC high temperature above 60",
        rules_primary="Maximum temperature at CLINYC, Central Park",
        strike_type="greater",
        floor_strike=60,
        cap_strike=None,
        status="finalized",
        result="yes",
        settlement_ts="2026-10-21T11:00:00Z",
    )
    row.update(changes)
    return row


def candle(hour, bid="0.40", ask="0.50", volume="30", *, live=False):
    key = "close_dollars" if live else "close"
    return dict(
        end_period_ts=OPEN + hour * 3600,
        yes_bid={key: bid},
        yes_ask={key: ask},
        **({"volume_fp": volume} if live else {"volume": volume}),
    )


def test_open_day_lagged_signal_and_predecision_volume(monkeypatch):
    monkeypatch.setattr(history.time, "time", lambda: OPEN + 3 * 86400)
    raw = market()
    assert history._eligible(raw, date(2026, 10, 19))
    assert not history._eligible(raw, date(2026, 10, 20))
    snap, evidence = history._build(
        raw, [candle(5), candle(6), candle(12, volume="45"), candle(13, volume="100000")]
    )
    assert snap.event == EVENT and snap.as_of == OPEN + 12 * 3600
    assert snap.yes_ask == 0.5 and snap.no_ask == 0.6
    assert snap.yes_size is None and snap.no_size is None
    assert snap.volume == 105
    assert evidence.event == TICKER and evidence.signal == 0.45
    assert evidence.available_at == OPEN + 6 * 3600 < snap.as_of
    assert history._settlement(raw, snap.as_of).outcome == 1


def test_decision_never_uses_stale_candle_and_placeholder_has_no_signal():
    snap, evidence = history._build(market(), [candle(6), candle(11)])
    assert snap.as_of == OPEN + 12 * 3600
    assert snap.yes_ask is None and snap.no_ask is None and snap.volume == 0
    assert evidence is None
    assert "no decision candle" in snap.rules
    snap, evidence = history._build(market(), [candle(6), candle(13, live=True)])
    assert snap.as_of == OPEN + 13 * 3600 and evidence.signal == 0.45
    assert snap.volume == 60


def test_replay_window_is_capped_by_actual_close():
    snap, _ = history._build(market(close_time="2026-10-20T02:30:00Z"), [candle(6), candle(12)])
    assert snap.as_of == OPEN + 12 * 3600
    assert snap.closes_at == OPEN + 12 * 3600 + 1800
    with pytest.raises(ValueError, match="at or after Kalshi close"):
        history._build(market(close_time="2026-10-20T02:00:00Z"), [candle(6), candle(12)])
    with pytest.raises(ValueError, match="at or after Kalshi close"):
        history._build(market(close_time="2026-10-20T02:30:00Z"), [candle(6), candle(13)])
    with pytest.raises(ValueError, match="Missing or invalid Kalshi close time"):
        history._build(market(close_time=None), [candle(6), candle(12)])


def test_no_earlier_two_sided_quote_keeps_decision_snapshot():
    snap, evidence = history._build(market(), [candle(6, ask=None), candle(12)])
    assert snap.yes_ask == 0.5 and evidence is None
    snap, evidence = history._build(market(), [candle(6), candle(12, bid="0.60", ask="0.50")])
    assert snap.yes_ask is None and snap.no_ask is None and evidence is not None


def test_page_cursor_and_repeated_cursor(monkeypatch):
    calls = []

    def get(client, path, params=None):
        calls.append(params.copy())
        return {"markets": [market()], "cursor": "next" if len(calls) == 1 else ""}

    monkeypatch.setattr(history, "_get", get)
    assert len(history._pages(None, "/markets", EVENT)) == 2
    assert calls[1]["cursor"] == "next"
    monkeypatch.setattr(history, "_get", lambda *a: {"markets": [], "cursor": "same"})
    with pytest.raises(ValueError, match="Repeated"):
        history._pages(None, "/markets", EVENT)


def test_rate_limit_retry_is_bounded(monkeypatch):
    attempts = []
    sleeps = []

    def reply(request):
        attempts.append(request.url.path)
        if len(attempts) < 3:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"markets": []})

    monkeypatch.setattr(history.time, "sleep", sleeps.append)
    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        assert history._get(client, "/markets") == {"markets": []}
    assert len(attempts) == 3 and sleeps == [0, 0]


def test_fetch_days_progress_and_page_cache(monkeypatch):
    calls = []

    def get(client, path, params=None):
        calls.append((path, params))
        if path == "/historical/cutoff":
            return {"market_settled_ts": "2026-11-08T00:00:00Z"}
        if path.endswith("/candlesticks"):
            return {"ticker": TICKER, "candlesticks": [candle(6), candle(12)]}
        if path == "/historical/markets" and params["event_ticker"] == EVENT:
            return {"markets": [market()], "cursor": ""}
        return {"markets": [], "cursor": ""}

    monkeypatch.setattr(history, "_get", get)
    done = []
    got = history.fetch_days([date(2026, 10, 19), date(2026, 10, 20)], done.append)
    assert done == list(got)
    assert len(got[date(2026, 10, 19)].snapshots) == 1
    assert got[date(2026, 10, 20)] is None
    assert (
        len([p for p, q in calls if p == "/historical/markets" and q["event_ticker"] == EVENT]) == 1
    )
    assert not any("/candlesticks" in p and p.startswith("/series/") for p, _ in calls)


def test_failed_network_never_becomes_empty_day(monkeypatch):
    def get(client, path, params=None):
        if path == "/historical/cutoff":
            return {"market_settled_ts": "2026-11-08T00:00:00Z"}
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(history, "_get", get)
    done = []
    with pytest.raises(httpx.ConnectError):
        history.fetch_days([date(2026, 10, 19)], done.append)
    assert done == []


def test_current_day_waits_for_observed_decision_candle(monkeypatch):
    calls = []

    def get(client, path, params=None):
        calls.append((path, params))
        if path.endswith("/candlesticks"):
            return {"ticker": TICKER, "candlesticks": [candle(6), candle(12), candle(13)]}
        if path == "/markets" and params["event_ticker"] == EVENT:
            return {"markets": [market()], "cursor": ""}
        return {"markets": [], "cursor": ""}

    monkeypatch.setattr(history, "_get", get)
    day = date(2026, 10, 19)
    monkeypatch.setattr(history.time, "time", lambda: OPEN + 11 * 3600)
    assert history._day(None, day, 1, {}) is None
    assert not any(path.endswith("/candlesticks") for path, _ in calls)
    monkeypatch.setattr(history.time, "time", lambda: OPEN + 12 * 3600)
    data = history._day(None, day, 1, {})
    assert next(params for path, params in calls if path.endswith("/candlesticks"))["end_ts"] == (
        OPEN + 12 * 3600
    )
    assert data.snapshots[0].as_of == OPEN + 12 * 3600
    assert data.snapshots[0].yes_ask == 0.5
    assert data.evidence[0].available_at == OPEN + 6 * 3600
    assert data.settlements == []


def test_future_settlement_is_never_a_label(monkeypatch):
    monkeypatch.setattr(history.time, "time", lambda: OPEN + 13 * 3600)
    assert history._settlement(market(), OPEN + 12 * 3600) is None


def test_current_day_omits_unpriced_decision_candle(monkeypatch):
    monkeypatch.setattr(history.time, "time", lambda: OPEN + 13 * 3600)

    def get(client, path, params=None):
        if path.endswith("/candlesticks"):
            return {"ticker": TICKER, "candlesticks": [candle(6), candle(12, ask=None)]}
        if path == "/markets" and params["event_ticker"] == EVENT:
            return {"markets": [market()], "cursor": ""}
        return {"markets": [], "cursor": ""}

    monkeypatch.setattr(history, "_get", get)
    assert history._day(None, date(2026, 10, 19), 1, {}) is None


def test_settlement_refresh_uses_only_market_lookup(monkeypatch):
    from eventlab.dataset import Dataset

    monkeypatch.setattr(history.time, "time", lambda: OPEN + 3 * 86400)

    snap, signal = history._build(
        market(status="active", result="", settlement_ts=None), [candle(6), candle(12)]
    )
    data = Dataset(name="test", snapshots=[snap], evidence=[signal], settlements=[])
    calls = []

    def get(client, path, params=None):
        calls.append(path)
        if path.startswith("/historical/markets/"):
            return {"market": market()}
        raise AssertionError(path)

    monkeypatch.setattr(history, "_get", get)
    updated = history.refresh_settlements(data)
    assert updated.settlements[0].outcome == 1
    assert updated.snapshots == data.snapshots
    assert not any("candlesticks" in path for path in calls)
