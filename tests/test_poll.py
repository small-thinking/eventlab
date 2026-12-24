"""Offline integration checks for the live polling loop (no venue HTTP calls)."""

from eventlab import engine, markets
from eventlab.reasoning import build_pipeline
from eventlab.store import Store

NOW = 1_798_070_400


def market(ticker="M1", **changes):
    row = {
        "venue": "kalshi",
        "ticker": ticker,
        "event": "EVENT-" + ticker,
        "title": "Will it happen?",
        "category": "weather",
        "rules": "Official result",
        "created_at": NOW - 1000,
        "opens_at": NOW - 500,
        "closes_at": NOW + 86400,
        "as_of": NOW,
        "yes_ask": 0.3,
        "no_ask": 0.75,
        "yes_size": 5.0,
        "no_size": 5.0,
        "volume": 200.0,
        "status": "open",
        "outcome": None,
    }
    row.update(changes)
    return row


def evidence_at(event, now):
    return [
        {
            "event": event,
            "source": "fixture",
            "url": "https://example.test/source",
            "published_at": now - 100,
            "available_at": now - 100,
            "version": "1",
            "text": "Fixture evidence",
            "signal": 0.9,
        }
    ]


def desk(tmp_path):
    store = Store(tmp_path / "desk.sqlite")
    store.put("mode", "kalshi")
    return store, engine.Engine(
        store, build_pipeline("offline", replay=False), engine.Policy(), live=True
    )


def test_poll_paper_fill_refreshes_quote_and_bounds_research(tmp_path, monkeypatch):
    store, loop = desk(tmp_path)
    monkeypatch.setattr(engine.time, "time", lambda: NOW)
    monkeypatch.setattr(
        markets,
        "discover",
        lambda venue, checkpoint, now: (
            [market("M1"), market("M2"), market("M3")],
            {"cursor": "next"},
        ),
    )
    refreshes = []

    def refresh(row, now):
        refreshes.append(row["ticker"])
        return {**row, "as_of": now, "yes_ask": 0.3, "yes_size": 5.0}

    monkeypatch.setattr(markets, "refresh", refresh)
    try:
        loop.poll(limit=1, evidence_at=evidence_at)
        assert store.get("checkpoint") == {"cursor": "next"}
        assert len(store.queue()) == 3
        assert len(store.decisions()) == 1
        assert len(store.orders()) == 1
        assert refreshes == ["M1", "M1"]
        order = store.orders()[0]
        assert order["side"] == "YES" and order["quantity"] == 5
        assert order["price"] == 0.3
        assert order["status"] == "open"
        assert store.portfolio()["exposure"] == order["cost"]
    finally:
        store.close()


def test_failed_enqueue_rolls_back_page_and_checkpoint(tmp_path, monkeypatch):
    store, loop = desk(tmp_path)
    monkeypatch.setattr(engine.time, "time", lambda: NOW)
    monkeypatch.setattr(
        markets,
        "discover",
        lambda venue, checkpoint, now: ([market("M1"), market("M2")], {"cursor": "next"}),
    )
    original = store.enqueue

    def fail_second(row, now):
        if row["ticker"] == "M2":
            raise RuntimeError("fixture failure")
        original(row, now)

    monkeypatch.setattr(store, "enqueue", fail_second)
    try:
        loop.poll(limit=0, evidence_at=evidence_at)
        assert store.get("checkpoint") is None
        assert store.queue() == []
        assert store.get("last_error") == "Discovery: RuntimeError"
    finally:
        store.close()


def test_replayed_page_does_not_duplicate_order_or_decision(tmp_path, monkeypatch):
    store, loop = desk(tmp_path)
    monkeypatch.setattr(engine.time, "time", lambda: NOW)
    monkeypatch.setattr(
        markets, "discover", lambda venue, checkpoint, now: ([market()], {"cursor": "same"})
    )
    monkeypatch.setattr(markets, "refresh", lambda row, now: {**row, "as_of": now})
    try:
        loop.poll(limit=1, evidence_at=evidence_at)
        loop.poll(limit=1, evidence_at=evidence_at)
        assert len(store.orders()) == 1
        assert len(store.decisions()) == 1
        assert store.queue()[0]["status"] == "done"
    finally:
        store.close()


def test_settlement_updates_order_and_is_idempotent(tmp_path, monkeypatch):
    store, loop = desk(tmp_path)
    clock = [NOW]
    monkeypatch.setattr(engine.time, "time", lambda: clock[0])
    monkeypatch.setattr(
        markets,
        "discover",
        lambda venue, checkpoint, now: ([market()] if now == NOW else [], {"cursor": ""}),
    )

    def refresh(row, now):
        if now > NOW:
            return {**row, "as_of": now, "status": "settled", "outcome": 1}
        return {**row, "as_of": now}

    monkeypatch.setattr(markets, "refresh", refresh)
    try:
        loop.poll(limit=1, evidence_at=evidence_at)
        clock[0] = NOW + 86401
        loop.poll(limit=1, evidence_at=evidence_at)
        first = store.orders()[0]
        assert first["status"] == "won"
        assert first["pnl"] == round(first["quantity"] - first["cost"], 6)
        assert store.db.execute("SELECT outcome FROM outcomes WHERE ticker='M1'").fetchone()[0] == 1
        loop.poll(limit=1, evidence_at=evidence_at)
        assert store.orders()[0]["pnl"] == first["pnl"]
    finally:
        store.close()


def test_early_finalization_settles_open_order(tmp_path, monkeypatch):
    store, loop = desk(tmp_path)
    clock = [NOW]
    monkeypatch.setattr(engine.time, "time", lambda: clock[0])
    monkeypatch.setattr(
        markets,
        "discover",
        lambda venue, checkpoint, now: ([market()] if now == NOW else [], {"cursor": ""}),
    )
    monkeypatch.setattr(
        markets,
        "refresh",
        lambda row, now: (
            {**row, "as_of": now, "status": "settled", "outcome": 1}
            if now > NOW
            else {**row, "as_of": now}
        ),
    )
    try:
        loop.poll(limit=1, evidence_at=evidence_at)
        clock[0] = NOW + 3600
        loop.poll(limit=1, evidence_at=evidence_at)
        assert store.orders()[0]["status"] == "won"
    finally:
        store.close()


def test_restart_recovers_claimed_job_without_advancing_discovery(tmp_path, monkeypatch):
    store, loop = desk(tmp_path)
    monkeypatch.setattr(engine.time, "time", lambda: NOW)
    monkeypatch.setattr(
        markets, "discover", lambda venue, checkpoint, now: ([market()], {"cursor": "page-2"})
    )
    try:
        loop.poll(limit=0, evidence_at=evidence_at)
        claimed = store.claim(NOW)
        assert claimed["status"] == "running"
        assert store.get("checkpoint") == {"cursor": "page-2"}
    finally:
        store.close()

    restarted = Store(tmp_path / "desk.sqlite")
    restarted.recover()
    loop = engine.Engine(
        restarted, build_pipeline("offline", replay=False), engine.Policy(), live=True
    )
    monkeypatch.setattr(markets, "refresh", lambda row, now: {**row, "as_of": now})
    try:
        loop.poll(limit=1, evidence_at=evidence_at)
        assert len(restarted.orders()) == 1
        assert len(restarted.decisions()) == 1
        assert restarted.get("checkpoint") == {"cursor": "page-2"}
    finally:
        restarted.close()
