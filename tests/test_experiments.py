"""Exercise asynchronous controls with deterministic time, market and model fixtures."""

import json
import threading
import time
from contextlib import asynccontextmanager, closing, nullcontext
from datetime import datetime, timedelta

import anyio
import httpx
import pytest

from eventlab import experiments, weather
from eventlab.dataset import START, Dataset, Settlement, sample
from eventlab.intrinsic import NY, Distribution, Factors, Research, ScreeningDecision
from eventlab.service import Desk
from eventlab.web import create_app

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@asynccontextmanager
async def session(path, **kwargs):
    with closing(Desk(path, **kwargs)) as desk:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(desk)), base_url="http://127.0.0.1"
        ) as client:
            yield desk, client


async def wait(client, response, expected="completed"):
    assert response.status_code == 202, response.text
    info = response.json()
    assert all(job["status"] == "queued" for job in info["jobs"])
    for _ in range(120):
        jobs = [
            j
            for j in (await client.get("/api/jobs")).json()["jobs"]
            if j["batch_id"] == info["batch_id"]
        ]
        if jobs and all(j["status"] not in ("queued", "running") for j in jobs):
            assert all(j["status"] == expected for j in jobs), jobs
            return jobs
        await anyio.sleep(0.025)
    raise AssertionError("Job timeout")


async def test_parallel_batch_reports_progress_and_does_not_block_desk(tmp_path, monkeypatch):
    entered = threading.Barrier(4)
    done = threading.Event()
    real = experiments.run

    def stall(*args, **kwargs):
        kwargs["progress"](4, "Testing")
        entered.wait(timeout=5)
        done.wait(timeout=5)
        return real(*args, **kwargs)

    async with session(tmp_path) as (desk, client):
        monkeypatch.setattr(experiments, "run", stall)
        state = (await client.get("/api/state")).json()
        response = await client.post(
            "/api/backtests/batch",
            json={
                "name": "",
                "variants": ["wider_edge", "cautious"],
                "min_edge": 0.21,
                "cutoff": START + 3600,
            },
        )
        try:
            entered.wait(timeout=5)
            jobs = (await client.get("/api/jobs")).json()["jobs"]
            assert len(jobs) == 3 and all(
                j["status"] == "running" and j["progress"] == 4 for j in jobs
            )
            assert (await client.get("/api/state")).json()["runs"] == state["runs"]
        finally:
            done.set()
        jobs = await wait(client, response)
        assert all(j["run_id"] and j["progress"] == 100 for j in jobs)
        after = (await client.get("/api/state")).json()
        reports = {
            r["variant"]: r for r in after["runs"] if r["batch_id"] == response.json()["batch_id"]
        }
        assert len({r["dataset"] for r in reports.values()}) == 1
        assert (
            reports["production"]["min_edge"] == 0.05 and reports["wider_edge"]["min_edge"] == 0.21
        )
        assert reports["cautious"]["model_stages"] == []
        assert after["portfolio"] == state["portfolio"] and after["orders"] == state["orders"]
        for body in (
            {"variants": ["../"]},
            {"variants": ["invalid"]},
            {"variants": ["a", "a"]},
            {"variants": [], "cutoff": 1},
            {"variants": [], "source_id": "0" * 32},
        ):
            assert (await client.post("/api/backtests/batch", json=body)).status_code == 422
    with closing(Desk(tmp_path)) as desk:
        assert len(desk.state()["jobs"]) == 3
        assert len(desk.s.runs()) == 5


class FakeSol:
    def __init__(self):
        self.responses = self
        self.calls = []

    def parse(self, **kw):
        self.calls.append(kw)
        assert not kw["tools"] and "exchange-only" not in str(kw)
        values = {
            ScreeningDecision: dict(action="research", reason="independent", delay_seconds=0),
            Research: dict(background="Winter", missing_information=[]),
            Factors: dict(summary="Prior", drivers=["Season"], uncertainties=["Weather"]),
            Distribution: dict(
                mean_f=42, sd_f=7 if len(self.calls) == 4 else 10, rationale="Prior"
            ),
        }
        return {"output_parsed": values[kw["text_format"]]}


def fake_quotes(day):
    now = int(time.time())
    row = (
        sample()
        .snapshots[0]
        .model_copy(
            update=dict(
                title="exchange-only",
                venue="kalshi",
                as_of=now,
                created_at=now - 30,
                opens_at=now - 30,
                closes_at=now + 400,
                yes_ask=0.25,
                no_ask=0.77,
            )
        )
    )
    return Dataset(name=str(day), snapshots=[row], evidence=[], settlements=[]), {
        row.ticker: (None, 49)
    }


def forward_request():
    return {
        "date": (datetime.now(NY).date() + timedelta(days=1)).isoformat(),
        "variants": ["cautious", "wider_edge"],
        "confirm_cost": True,
        "name": "Prior comparison",
    }


async def test_forward_gate_freeze_settle_and_replay(tmp_path, monkeypatch):
    fake = FakeSol()
    monkeypatch.setattr(weather, "capture", fake_quotes)
    body = forward_request()
    async with session(tmp_path, forward_client=lambda: nullcontext(fake)) as (desk, client):
        for invalid in (
            dict(confirm_cost=False),
            dict(confirm_cost="true"),
            dict(date="2000-01-01"),
            dict(variants=["production"]),
        ):
            assert (await client.post("/api/forward", json={**body, **invalid})).status_code == 422
        assert (
            await client.post(
                "/api/forward", json=body, headers={"Origin": "https://untrusted.example"}
            )
        ).status_code == 403
        assert not fake.calls
        init = await client.post("/api/forward", json=body)
        jobs = await wait(client, init)
        assert len(jobs) == 3 and len(fake.calls) == 5
        state = (await client.get("/api/state")).json()
        study = state["forward_tests"][0]
        assert study["status"] == "pending" and study["variants"] == [
            "production",
            "cautious",
            "wider_edge",
        ]
        original = {r["id"]: r for r in state["runs"]}[study["run_ids"][0]]
        assert original["orders"][0]["status"] == "open" and original["brier"] is None
        assert state["replay_sources"][1]["id"] == study["id"]
        endpoint = f"/api/forward/{study['id']}/settle"
        monkeypatch.setattr(weather, "resolve", lambda data: data)
        await wait(client, await client.post(endpoint, json={}))
        assert len((await client.get("/api/state")).json()["runs"]) == len(state["runs"])

    # A restart or a policy change must never cause a new model call to grade existing predictions.
    def resolve(data):
        m = data.snapshots[0]
        return data.model_copy(
            update={
                "settlements": [Settlement(ticker=m.ticker, settled_at=m.closes_at + 3, outcome=1)]
            }
        )

    monkeypatch.setattr(weather, "resolve", resolve)
    async with session(tmp_path) as (desk, client):
        assert (await client.post("/api/forward", json=body)).status_code == 422
        with monkeypatch.context() as patch:
            patch.setattr(
                experiments,
                "run",
                lambda *a, **kw: (_ for _ in ()).throw(AssertionError("reran decisions")),
            )
            await wait(client, await client.post(endpoint, json={}))
        state = (await client.get("/api/state")).json()
        final = state["forward_tests"][0]
        assert final["status"] == "settled" and final["total"] == final["settled"] == 1
        reports = {r["id"]: r for r in state["runs"]}
        scored = reports[final["run_ids"][0]]
        assert reports[original["id"]] == original
        assert scored["decisions"] == original["decisions"]
        assert scored["revision"] == original["revision"] and scored["orders"][0]["status"] == "won"
        assert scored["brier"] is not None and scored["pnl"] > 0
        assert (await client.post(endpoint, json={})).status_code == 422
        batch = await client.post(
            "/api/backtests/batch", json={"variants": ["wider_edge"], "source_id": study["id"]}
        )
        ids = await wait(client, batch)
        reports = {r["id"]: r for r in desk.s.runs()}
        assert all(reports[j["run_id"]]["dataset"] == scored["dataset"] for j in ids)
        assert len(fake.calls) == 5


async def test_forward_overlap_failure_sanitization_and_restart(tmp_path, monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def failure(*args):
        started.set()
        release.wait(timeout=4)
        raise RuntimeError("private upstream body")

    monkeypatch.setattr(experiments, "capture_forward", failure)
    async with session(tmp_path, forward_client=lambda: nullcontext(FakeSol())) as (desk, client):
        body = forward_request()
        response = await client.post("/api/forward", json=body)
        assert started.wait(timeout=4)
        try:
            assert (await client.post("/api/forward", json=body)).status_code == 409
        finally:
            release.set()
        jobs = await wait(client, response, "failed")
        assert "private upstream body" not in json.dumps(jobs)
        assert not desk.state()["forward_tests"]
        with desk.lab.jobs.db as db:
            db.execute("UPDATE experiment_jobs SET body=json_set(body,'$.status','running')")
    with closing(Desk(tmp_path)) as desk:
        assert all(job["status"] == "interrupted" for job in desk.lab.jobs.list())


async def test_read_only_scheduler_only_checks_past_dates(tmp_path, monkeypatch):
    from eventlab import web

    fake = FakeSol()
    monkeypatch.setattr(weather, "capture", fake_quotes)
    async with session(tmp_path, forward_client=lambda: nullcontext(fake)) as (desk, client):
        await wait(client, await client.post("/api/forward", json=forward_request()))
    checks = []

    def resolve(data):
        checks.append(data.name)
        return data

    monkeypatch.setattr(weather, "resolve", resolve)
    async with session(tmp_path) as (desk, client):
        app = create_app(desk, settle_interval=3600)
        async with app.router.lifespan_context(app):
            await anyio.sleep(0.05)
        assert not checks

        class Future:
            @staticmethod
            def now(zone):
                return datetime.now(zone) + timedelta(days=2)

        monkeypatch.setattr(web, "datetime", Future)
        app = create_app(desk, settle_interval=3600)
        async with app.router.lifespan_context(app):
            for _ in range(50):
                if checks:
                    break
                await anyio.sleep(0.02)
        assert len(checks) == 1 and len(fake.calls) == 5


async def test_progress_measures_archive_work_before_scoring(tmp_path, monkeypatch):
    with closing(Desk(tmp_path)) as desk:
        progress = []
        original = desk.lab.jobs.progress

        def observe(job, percent, stage):
            progress.append((percent, stage))
            original(job, percent, stage)

        monkeypatch.setattr(desk.lab.jobs, "progress", observe)
        desk.lab.backtest(name="Checked", variants=[])
        for _ in range(100):
            current = desk.lab.jobs.list()[0]
            if current["status"] == "completed":
                break
            await anyio.sleep(0.02)
        assert current["progress"] == 100
        ticks = [n for n, stage in progress if stage == "Replaying archive"]
        assert len(set(ticks)) > 10
        assert ticks == sorted(ticks) and ticks[-1] == 90
        assert progress[-1] == (98, "Saving report")
