from contextlib import closing

import anyio
import httpx
import pytest

from eventlab.dataset import HOUR, START, sample
from eventlab.engine import Policy
from eventlab.replay import run
from eventlab.service import Desk
from eventlab.web import create_app


def test_dashboard_persistent_comparison_and_explicit_cutoff(tmp_path):
    async def check(desk):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(desk)), base_url="http://127.0.0.1"
        ) as client:
            assert (await client.get("/")).status_code == 200
            before = (await client.get("/api/state")).json()
            assert len(before["runs"]) == 2 and before["synthetic"]
            assert before["runs"][0]["brier"] != before["runs"][1]["brier"]
            assert (
                await client.post("/api/step", json={}, headers={"Origin": "https://other.test"})
            ).status_code == 403
            after = (await client.post("/api/step", json={})).json()
            assert after["now"] == before["now"] + HOUR
            assert len(after["decisions"]) > len(before["decisions"])
            test = {"name": "A", "min_edge": 0.1, "estimator": "shrink", "cutoff": START + HOUR}
            compared = (await client.post("/api/backtests", json=test)).json()
            latest = compared["runs"][0]
            assert latest["cutoff"] == START + HOUR
            assert latest["dataset"] != before["dataset"]
            assert max(d["created_at"] for d in latest["decisions"]) <= test["cutoff"]
            assert latest["orders"] and all(
                o["settled_at"] > test["cutoff"] for o in latest["orders"]
            )
            for key in ("portfolio", "queue", "orders", "decisions"):
                assert compared[key] == after[key]
            for invalid in ({"cutoff": 1}, {"min_edge": 1.1}, {"name": "  "}, {"estimator": "bad"}):
                assert (
                    await client.post("/api/backtests", json={**test, **invalid})
                ).status_code == 422

    with closing(Desk(tmp_path)) as desk:
        anyio.run(check, desk)
        with pytest.raises(RuntimeError):
            Desk(tmp_path)
    with closing(Desk(tmp_path)) as desk:
        assert len(desk.s.runs()) == 3
        assert desk.s.get("now") == START + 7 * HOUR


def test_future_signal_cannot_influence_frozen_run():
    data = sample()
    a = run(data, "original", Policy(), START + 2 * HOUR)
    for row in data.evidence:
        if row.available_at > START + 2 * HOUR:
            row.signal = 1 - row.signal
            row.text = "Post-cutoff news"
    b = run(data, "changed", Policy(), START + 2 * HOUR)
    assert a["decisions"] == b["decisions"]
    assert a["orders"] == b["orders"]
    assert a["dataset"] != b["dataset"]


def test_invalid_venue_guard_and_replay_input(tmp_path):
    with pytest.raises(ValueError):
        Desk(tmp_path, mode="kalshi", backend="openai")
    custom = sample()
    custom.name = "Second archive"
    path = tmp_path / "archive.json"
    path.write_text(custom.model_dump_json())
    with closing(Desk(tmp_path, archive=path)) as desk:
        desk.experiment("B", 0.03)
        assert desk.s.runs()[0]["dataset"] == custom.label
        assert len(desk.s.runs()) == 1
