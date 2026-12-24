"""Paired reports, deletion boundaries, archive retention and point-in-time signals."""

import sys
import threading
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta
from types import SimpleNamespace

import anyio
import httpx
import pytest

from eventlab import comparisons
from eventlab.dataset import Dataset, Settlement, sample
from eventlab.intrinsic import NY
from eventlab.service import Desk
from eventlab.web import create_app

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@asynccontextmanager
async def session(folder):
    with closing(Desk(folder)) as desk:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(desk)), base_url="http://127.0.0.1"
        ) as client:
            yield desk, client


async def wait(client, response):
    assert response.status_code == 202, response.text
    identifier = response.json()["batch_id"]
    for _ in range(150):
        status = (await client.get("/api/jobs")).json()
        job = next(j for j in status["jobs"] if j["batch_id"] == identifier)
        if job["status"] not in ("running", "queued"):
            return job
        await anyio.sleep(0.02)
    raise AssertionError("comparison timeout")


async def pair(client, control="wider_edge", test="production", source_id="default"):
    job = await wait(
        client,
        await client.post(
            "/api/backtests/pair", json={"control": control, "test": test, "source_id": source_id}
        ),
    )
    assert job["status"] == "completed", job
    return (await client.get("/api/backtests/" + job["batch_id"])).json()


async def test_reverse_control_relative_metrics_ground_truth_and_restart(tmp_path):
    async with session(tmp_path) as (desk, client):
        before = desk.state()
        for invalid in (
            {"control": "production", "test": "production"},
            {"control": "../", "test": "production"},
            {"test": "missing"},
            {"control": "cautious", "test": "production", "source_id": "../../xxx"},
        ):
            assert (
                await client.post("/api/backtests/pair", json={"source_id": "default", **invalid})
            ).status_code == 422
        first = await pair(client)
        second = await pair(client, "production", "wider_edge")
        assert (
            first["control"]["variant"] == "wider_edge" and first["test"]["variant"] == "production"
        )
        assert first["test"]["pnl"] == second["control"]["pnl"]
        assert first["delta_pnl"] == -second["delta_pnl"] != 0
        assert first["delta_return"] == pytest.approx(first["delta_pnl"] / 1000)
        assert len(first["markets"]) == len({s.ticker for s in sample().snapshots}) == 20
        labels = {r.ticker: r.outcome for r in sample().settlements}
        assert all(m["ground_truth"] == labels[m["ticker"]] for m in first["markets"])
        assert any(m["control"]["action"] == "skip" for m in first["markets"])
        for key in ("control", "test"):
            assert sum(m[key]["pnl"] for m in first["markets"]) == pytest.approx(first[key]["pnl"])
        assert all(
            before[k] == desk.state()[k] for k in ("queue", "portfolio", "orders", "decisions")
        )
        assert len(desk.state()["backtests"]) == 2
    async with session(tmp_path) as (_, client):
        url = "/api/backtests/" + first["summary"]["id"]
        assert (await client.get(url)).json() == first
        assert (
            await client.post(url + "/delete", json={}, headers={"Origin": "https://other.example"})
        ).status_code == 403
        assert (await client.post(url + "/delete", json={})).status_code == 200
        assert (await client.get(url)).status_code == 404
        summaries = (await client.get("/api/jobs")).json()["backtests"]
        assert [r["id"] for r in summaries] == [second["summary"]["id"]]


def day_data(day):
    source = sample()
    event = "KXHIGHNY-" + day.strftime("%y%b%d").upper()
    opened = int(datetime(day.year, day.month, day.day, 10, tzinfo=NY).timestamp())
    bars = []
    signals = []
    outcomes = []
    for i, lag in enumerate([0.80, 0.15, None]):
        t = f"{event}-B{i}"
        bars.append(
            source.snapshots[0].model_copy(
                update=dict(
                    venue="kalshi",
                    ticker=t,
                    event=event,
                    opens_at=opened,
                    created_at=opened - 60,
                    as_of=opened + 43200,
                    closes_at=opened + 90000,
                    yes_ask=0.50,
                    no_ask=0.52,
                    yes_size=None,
                    no_size=None,
                    volume=300,
                )
            )
        )
        if lag is not None:
            signals.append(
                source.evidence[0].model_copy(
                    update=dict(
                        event=t,
                        published_at=opened + 21600,
                        available_at=opened + 21600,
                        signal=lag,
                    )
                )
            )
        if i != 2:
            outcomes.append(Settlement(ticker=t, outcome=int(i == 0), settled_at=opened + 91000))
    return Dataset(name=str(day), snapshots=bars, evidence=signals, settlements=outcomes)


async def test_generated_dataset_reuse_then_delete_without_erasing_results(tmp_path, monkeypatch):
    calls = []

    def get(days, progress):
        out = {}
        for day in days:
            calls.append(day)
            out[day] = None if day == datetime.now(NY).date() else day_data(day)
            progress(day)
        return out

    monkeypatch.setitem(
        sys.modules,
        "eventlab.history",
        SimpleNamespace(fetch_days=get, refresh_settlements=lambda d: d),
    )
    async with session(tmp_path) as (desk, client):
        now = datetime.now(NY).date()
        defaults = desk.state()["dataset_defaults"]
        assert defaults["start"] == (now - timedelta(days=30)).isoformat()
        assert defaults["end"] == now.isoformat()
        endpoint = "/api/datasets"
        bad = {"start": (now - timedelta(days=91)).isoformat(), "end": defaults["end"]}
        assert (await client.post(endpoint, json=bad)).status_code == 422
        assert (
            await client.post(
                endpoint,
                json={"start": defaults["start"], "end": (now + timedelta(days=1)).isoformat()},
            )
        ).status_code == 422
        old = {k: (now - timedelta(days=n)).isoformat() for k, n in [("start", 32), ("end", 3)]}
        first = await wait(client, await client.post(endpoint, json=old))
        assert first["fetched_days"] == 30
        job = await wait(client, await client.post(endpoint, json=defaults))
        assert job["reused_days"] == 28 and job["fetched_days"] == 3 and len(calls) == 33
        assert job["provisional_days"] == 1 and job["omitted_days"] == 1
        assert not (desk.library.days / f"{now.isoformat()}.json").exists()
        again = await wait(client, await client.post(endpoint, json=defaults))
        assert again["reused_days"] == 30 and again["fetched_days"] == 1
        assert len(calls) == 34 and calls[-1] == now
        identifier = job["source_id"]
        trial = await pair(client, "production", "wider_edge", identifier)
        assert len(trial["markets"]) == 90
        by_ticker = {m["ticker"][-1]: m for m in trial["markets"]}
        assert by_ticker["0"]["control"]["probability"] == 0.8
        assert by_ticker["1"]["control"]["probability"] == 0.15
        assert by_ticker["2"]["ground_truth"] is None
        assert by_ticker["2"]["control"]["probability"] is None
        assert by_ticker["0"]["control"]["quantity"] == 1
        assert trial["control"]["backend"] == "lagged_midpoint"
        assert (await client.post(endpoint + "/default/delete", json={})).status_code == 422
        assert (
            await client.post(endpoint + "/" + identifier + "/delete", json={})
        ).status_code == 200
        assert (await client.get("/api/backtests/" + trial["summary"]["id"])).json() == trial
        assert identifier not in [d["id"] for d in desk.state()["replay_sources"]]
        assert (
            await client.post(
                "/api/backtests/pair", json={"test": "cautious", "source_id": identifier}
            )
        ).status_code == 422


async def test_inflight_inspection_failure_and_delete_guard(tmp_path, monkeypatch):
    start = threading.Event()
    release = threading.Event()

    def fail(*args, **kwargs):
        kwargs["progress"](40, "Replaying archive")
        start.set()
        release.wait(timeout=4)
        raise RuntimeError("private information")

    monkeypatch.setattr(comparisons, "run", fail)
    async with session(tmp_path) as (_, client):
        response = await client.post(
            "/api/backtests/pair", json={"test": "wider_edge", "source_id": "default"}
        )
        url = "/api/backtests/" + response.json()["batch_id"]
        try:
            assert start.wait(timeout=3)
            item = (await client.get(url)).json()
            assert item["summary"]["status"] == "running" and 0 < item["summary"]["progress"] < 100
            assert not item["summary"]["deletable"] and item["markets"] == []
            import time
            from unittest.mock import patch

            with patch("eventlab.comparisons.time.time", return_value=time.time() + 20):
                assert (await client.get(url)).json()["summary"]["eta_seconds"] > 0
            assert (await client.post(url + "/delete", json={})).status_code == 409
        finally:
            release.set()
        job = await wait(client, response)
        assert job["status"] == "failed" and "private information" not in job["error"]
        assert (await client.post(url + "/delete", json={})).status_code == 200


async def test_previous_multiarm_batch_can_remove_one_without_losing_other(tmp_path):
    async with session(tmp_path) as (_, client):
        batch = await client.post(
            "/api/backtests/batch", json={"variants": ["cautious", "wider_edge"]}
        )
        assert batch.status_code == 202
    async with session(tmp_path) as (desk, client):
        old = desk.comparisons.list()
        assert len(old) == 2
        assert (
            await client.post(f"/api/backtests/{old[0]['id']}/delete", json={})
        ).status_code == 200
        assert desk.comparisons.detail(old[1]["id"])["control"]["variant"] == "production"
    async with session(tmp_path) as (desk, client):
        assert len(desk.comparisons.list()) == 1


async def test_ungraded_pair_is_pending_even_when_both_have_same_open_exposure(tmp_path):
    async with session(tmp_path) as (desk, client):
        desk.data = desk.data.model_copy(update={"settlements": []})
        detail = await pair(client)
        assert detail["control"]["orders"] and detail["test"]["orders"]
        assert detail["delta_pnl"] is None and detail["delta_return"] is None
        assert all(m["ground_truth"] is None for m in detail["markets"])


async def test_local_comparisons_can_overlap(tmp_path, monkeypatch):
    original = comparisons.run
    gate = threading.Barrier(2)

    def together(*args, **kwargs):
        if args[1].startswith("Control"):
            gate.wait(timeout=5)
        return original(*args, **kwargs)

    monkeypatch.setattr(comparisons, "run", together)
    async with session(tmp_path) as (_, client):
        responses = [
            await client.post(
                "/api/backtests/pair", json={"control": a, "test": b, "source_id": "default"}
            )
            for a, b in [("production", "wider_edge"), ("wider_edge", "production")]
        ]
        for response in responses:
            assert (await wait(client, response))["status"] == "completed"
        left, right = (await client.get("/api/jobs")).json()["backtests"]
        assert left["id"] != right["id"]
        assert left["delta_pnl"] == -right["delta_pnl"] != 0
