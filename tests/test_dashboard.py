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


def test_dashboard_assets_match_running_api_after_checkout_changes(tmp_path, monkeypatch):
    from eventlab import web

    assets = tmp_path / "static"
    assets.mkdir()
    monkeypatch.setattr(web, "STATIC", assets)
    names = {"index.html": "/", "app.js": "/static/app.js", "style.css": "/static/style.css"}
    for name in names:
        (assets / name).write_text("before")
    with closing(Desk(tmp_path)) as desk:
        app = create_app(desk)
        for name in names:
            (assets / name).write_text("after")

        async def check():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
            ) as client:
                for url in names.values():
                    response = await client.get(url)
                    assert response.text == "before"
                    assert response.headers["cache-control"] == "no-store"

        anyio.run(check)


def test_shared_library_does_not_merge_accounts_and_baseline_survives_bad_metadata(tmp_path):
    root = tmp_path / "shared"
    path = tmp_path / "custom.json"
    archive = sample()
    archive.name = "custom"
    path.write_text(archive.model_dump_json())
    with (
        closing(Desk(tmp_path / "a", dataset_dir=root)) as a,
        closing(Desk(tmp_path / "b", archive=path, dataset_dir=root)) as b,
    ):
        assert a.library.sets.samefile(b.library.sets)
        assert len(a.s.runs()) == 2 and not b.s.runs()
        assert a.state()["replay_sources"][0]["label"].startswith("Offline baseline")
        assert b.state()["replay_sources"][0]["label"] == archive.label
        assert not a.state()["dataset_warning"]
        (a.library.sets / ("hist-" + "c" * 32 + ".json")).write_text("broken")
        state = b.state()
        assert state["dataset_warning"] and "broken" not in state["dataset_warning"]
        baseline = next(r for r in state["replay_sources"] if r["id"] == "baseline")
        assert baseline["synthetic"] and baseline["market_count"] == 20
        assert "production" in baseline["compatible"] and not baseline["deletable"]
        data, records = b.lab.source("baseline")
        assert data.label == sample().label and not records
        assert a.state()["dataset_warning"]
