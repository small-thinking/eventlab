"""Offline replay integration: observable inputs, queue state, and accounting."""

import pytest

from eventlab.dataset import Dataset, Evidence, Settlement, Snapshot
from eventlab.engine import Policy
from eventlab.replay import Replay, run
from eventlab.store import Store

T = 1_000_000


def quote(
    *,
    ticker="ONE",
    event="E1",
    title="Will E1 happen?",
    at=T,
    close=T + 10_000,
    ask=0.5,
    volume=200,
):
    return Snapshot(
        venue="sample",
        ticker=ticker,
        event=event,
        title=title,
        category="Test",
        rules="Fixture contract",
        created_at=T,
        opens_at=T,
        closes_at=close,
        as_of=at,
        yes_ask=ask,
        no_ask=0.5,
        yes_size=50,
        no_size=50,
        volume=volume,
    )


def fact(
    *,
    event="E1",
    url="https://example.test/fact",
    available=T,
    published=None,
    signal=0.5,
    text="version one",
):
    return Evidence(
        event=event,
        source="fixture",
        url=url,
        text=text,
        published_at=published if published is not None else available - 1,
        available_at=available,
        signal=signal,
    )


def archive(*, snapshots, evidence=(), settlements=(), name="fixture"):
    return Dataset(
        name=name, snapshots=list(snapshots), evidence=list(evidence), settlements=list(settlements)
    )


def decisions(store):
    return sorted(store.decisions(), key=lambda row: (row["created_at"], row["id"]))


def test_delayed_revision_and_future_price_are_not_visible_early():
    data = archive(
        snapshots=[quote(), quote(at=T + 300, ask=0.3)],
        evidence=[
            fact(available=T, signal=0.4),
            fact(available=T + 200, published=T + 100, signal=0.8, text="revision"),
        ],
        settlements=[Settlement(ticker="ONE", settled_at=T + 10_001, outcome=1)],
    )
    store = Store()
    try:
        replay = Replay(data, store, Policy(min_edge=0.5, max_age=1000))
        replay.advance(T + 199)
        first = decisions(store)
        assert len(first) == 1
        assert first[0]["probability"] == pytest.approx(0.4)
        assert first[0]["features"]["evidence"][0]["text"] == "version one"
        assert first[0]["features"]["quote"]["yes_ask"] == 0.5
        assert store.db.execute("SELECT count(*) FROM outcomes").fetchone()[0] == 0

        replay.advance(T + 200)
        second = decisions(store)
        assert len(second) == 2
        assert second[-1]["probability"] == pytest.approx(0.8)
        assert len(second[-1]["features"]["evidence"]) == 1
        assert second[-1]["features"]["evidence"][0]["text"] == "revision"
        assert second[-1]["features"]["quote"]["yes_ask"] == 0.5
        assert store.db.execute("SELECT count(*) FROM outcomes").fetchone()[0] == 0

        replay.advance(T + 300)
        third = decisions(store)
        assert len(third) == 3
        assert third[-1]["features"]["quote"]["yes_ask"] == 0.3
        assert third[-1]["probability"] == pytest.approx(0.8)
    finally:
        store.close()


def test_future_evidence_and_outcome_cannot_affect_earlier_decision():
    data = archive(
        snapshots=[quote()],
        evidence=[
            fact(available=T + 50, published=T - 100, signal=0.9),
            fact(
                url="https://example.test/late", available=T + 500, published=T + 400, signal=0.01
            ),
        ],
        settlements=[Settlement(ticker="ONE", settled_at=T + 10_001, outcome=0)],
    )
    store = Store()
    try:
        replay = Replay(data, store, Policy(max_age=1000))
        replay.advance(T)
        initial = decisions(store)
        assert len(initial) == 1
        assert initial[0]["probability"] is None
        assert initial[0]["action"] == "pass"
        assert store.orders() == []
        assert store.db.execute("SELECT count(*) FROM outcomes").fetchone()[0] == 0
        replay.advance(T + 50)
        after = decisions(store)
        assert after[-1]["probability"] == pytest.approx(0.9)
        assert [e["url"] for e in after[-1]["features"]["evidence"]] == [
            "https://example.test/fact"
        ]
    finally:
        store.close()


def test_skip_defer_requeue_and_filled_order_stays_terminal():
    far = T + 9 * 86400
    data = archive(
        snapshots=[
            quote(ticker="SKIP", event="ES", volume=99),
            quote(ticker="WAIT", event="EW", close=far),
            quote(ticker="ONE", event="E1"),
        ],
        evidence=[
            fact(event="E1", available=T, signal=0.5),
            fact(event="E1", available=T + 100, signal=0.8, text="new version"),
            fact(event="E1", available=T + 200, signal=0.1, text="after fill"),
            fact(event="ES", available=T + 100, signal=0.9),
        ],
    )
    store = Store()
    try:
        replay = Replay(data, store, Policy(max_age=1000))
        replay.advance(T)
        states = {job["ticker"]: job for job in store.queue()}
        assert states["SKIP"]["status"] == "skipped"
        assert states["WAIT"]["status"] == "deferred"
        assert states["WAIT"]["due_at"] == T + 3600
        assert states["ONE"]["status"] == "done"
        assert store.orders() == []

        replay.advance(T + 100)
        assert len(store.orders()) == 1
        one_before = len([d for d in decisions(store) if d["ticker"] == "ONE"])
        replay.advance(T + 200)
        one_after = len([d for d in decisions(store) if d["ticker"] == "ONE"])
        assert one_after == one_before
        assert len([d for d in decisions(store) if d["ticker"] == "SKIP"]) == 1
        assert {job["ticker"]: job for job in store.queue()}["WAIT"]["due_at"] == T + 3600
        replay.advance(T + 3600)
        waiting = {job["ticker"]: job for job in store.queue()}["WAIT"]
        assert waiting["status"] == "deferred"
        assert waiting["due_at"] == T + 7200
        assert len([d for d in decisions(store) if d["ticker"] == "WAIT"]) == 2
    finally:
        store.close()


def test_portfolio_cash_exposure_equity_and_settlement_derive_from_order():
    data = archive(
        snapshots=[quote()],
        evidence=[fact(available=T, signal=0.9)],
        settlements=[Settlement(ticker="ONE", settled_at=T + 10_001, outcome=1)],
    )
    store = Store()
    try:
        replay = Replay(data, store, Policy())
        replay.advance(T)
        order = store.orders()[0]
        before = store.portfolio()
        assert before["cash"] == pytest.approx(before["initial"] - order["cost"])
        assert before["exposure"] == pytest.approx(order["cost"])
        assert before["equity"] == before["initial"]
        assert before["pnl"] == 0
        assert order["status"] == "open"

        replay.advance(T + 10_001)
        settled = store.orders()[0]
        after = store.portfolio()
        expected_pnl = (order["quantity"] if order["side"] == "YES" else 0) - order["cost"]
        assert settled["status"] == ("won" if order["side"] == "YES" else "lost")
        assert settled["pnl"] == pytest.approx(expected_pnl)
        assert after["cash"] == pytest.approx(after["initial"] + expected_pnl)
        assert after["exposure"] == 0
        assert after["equity"] == pytest.approx(after["initial"] + expected_pnl)
    finally:
        store.close()


def test_independent_runs_are_reproducible_and_existing_desk_cannot_rewind(tmp_path):
    data = archive(
        snapshots=[quote()],
        evidence=[fact(available=T, signal=0.9)],
        settlements=[Settlement(ticker="ONE", settled_at=T + 10_001, outcome=1)],
    )
    first = run(data, "run A", Policy())
    second = run(data, "run B", Policy())
    for key in (
        "dataset",
        "backend",
        "revision",
        "policy",
        "cash",
        "equity",
        "pnl",
        "exposure",
        "brier",
        "market_brier",
        "predictions",
        "decisions",
        "orders",
        "curve",
    ):
        assert first[key] == second[key]
    assert first["name"] == "run A" and second["name"] == "run B"

    path = tmp_path / "desk.sqlite"
    store = Store(path)
    try:
        replay = Replay(data, store, Policy())
        replay.advance(T)
        with pytest.raises(ValueError, match="rewind"):
            replay.advance(T - 1)
        assert len(store.orders()) == 1
    finally:
        store.close()

    independent = Store(tmp_path / "other.sqlite")
    try:
        assert independent.orders() == []
        assert independent.decisions() == []
        assert independent.portfolio()["exposure"] == 0
    finally:
        independent.close()
