"""A/B from independent model outputs to replay and observed results, without credentials."""

import json
import time
from contextlib import closing
from datetime import datetime, timedelta
from types import SimpleNamespace

import anyio
import httpx
import pytest

from eventlab import weather
from eventlab.dataset import Dataset, Settlement, load, sample
from eventlab.engine import Policy
from eventlab.intrinsic import (
    NY,
    Distribution,
    Factors,
    Research,
    ScreeningDecision,
    read_sets,
    record,
    recording_path,
)
from eventlab.replay import run
from eventlab.service import Desk
from eventlab.variants import load_variant
from eventlab.web import create_app


class Client:
    def __init__(self, action="research"):
        self.responses = self
        self.calls = []
        self.action = action

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        assert kwargs["tools"] == [] and kwargs["store"] is False
        assert kwargs["model"] == "gpt-6.2-sol"
        assert "DO_NOT_SEND" not in str(kwargs)
        assert "kalshi" not in str(kwargs).lower()
        output = {
            ScreeningDecision: dict(action=self.action, delay_seconds=180, reason="Calendar"),
            Research: dict(background="Seasonal prior", missing_information=["Weather"]),
            Factors: dict(summary="Prior", drivers=["Winter"], uncertainties=["No observations"]),
            Distribution: dict(
                mean_f=42, sd_f=14 if len(self.calls) == 5 else 7, rationale="Prior"
            ),
        }
        return SimpleNamespace(output_parsed=output[kwargs["text_format"]], model=kwargs["model"])


@pytest.fixture
def trial(tmp_path, monkeypatch):
    day = datetime.now(NY).date() + timedelta(days=1)
    path = tmp_path / "example.json"

    def fake_capture(target):
        assert day == target
        now = int(time.time())
        row = (
            sample()
            .snapshots[0]
            .model_copy(
                update=dict(
                    venue="kalshi",
                    event="DO_NOT_SEND",
                    ticker="DO_NOT_SEND-T50",
                    rules="DO_NOT_SEND",
                    title="DO_NOT_SEND",
                    created_at=now - 100,
                    opens_at=now - 100,
                    closes_at=now + 900,
                    as_of=now,
                    yes_ask=0.32,
                    no_ask=0.70,
                )
            )
        )
        data = Dataset(name="forecast fixture", snapshots=[row], evidence=[], settlements=[])
        return data, {row.ticker: (None, 49)}

    monkeypatch.setattr(weather, "capture", fake_capture)
    return path, day


def capture_pair(trial):
    client = Client()
    path, day = trial
    rows = record(path, day, [load_variant(), load_variant("cautious")], client)
    assert len(client.calls) == 5
    assert rows[0]["fingerprint"] != rows[1]["fingerprint"]
    assert rows[0]["dataset"] == rows[1]["dataset"]
    assert rows[0]["id"] != rows[1]["id"]
    return rows


def test_no_retroactive_model_calls_or_rewrites(trial):
    path, day = trial
    client = Client()
    with pytest.raises(ValueError, match="future"):
        record(path, day - timedelta(days=2), [load_variant()], client)
    capture_pair(trial)
    with pytest.raises(FileExistsError):
        record(path, day, [load_variant()], client)
    assert not client.calls


def test_distribution_covers_disjoint_integer_bins():
    d = Distribution(mean_f=40, sd_f=7, rationale="Test")
    assert d.mass(None, 39) + d.mass(40, 41) + d.mass(42, None) == pytest.approx(1.0)
    with pytest.raises(ValueError):
        d.mass(42, 39)


def test_declined_research_stops_model_and_paper_orders(trial):
    client = Client("skip")
    path, day = trial
    record(path, day, [load_variant()], client)
    assert len(client.calls) == 1
    with closing(Desk(path.parent, "kalshi", "intrinsic", path)) as desk:
        assert desk.s.decisions()[0]["action"] == "skip"
        assert not desk.s.orders()


def test_input_or_time_or_model_mismatch_is_rejected(trial):
    path, _ = trial
    capture_pair(trial)
    data = load(path)
    base = next(iter(read_sets(path, data).values()))
    with pytest.raises(ValueError, match="strategy"):
        run(data, "wrong", Policy(), variant=load_variant("cautious"), recording=base)
    data.snapshots[0].yes_ask = 0.1
    with pytest.raises(ValueError, match="dataset"):
        read_sets(path, data)
    material = json.loads(recording_path(path).read_text())
    material[0]["forecast"]["available_at"] += 300
    recording_path(path).write_text(json.dumps(material))
    with pytest.raises(ValueError, match="available"):
        read_sets(path, load(path))


def test_same_quotes_ab_settle_after_cutoff_without_model_recall(trial, monkeypatch):
    path, _ = trial
    rows = capture_pair(trial)
    with closing(Desk(path.parent, "kalshi", "intrinsic", path)) as desk:
        before = desk.state()
        assert len(before["forecast_sets"]) == 2
        assert len(before["orders"]) == 1
        b, a = before["runs"]
        assert a["dataset"] == b["dataset"] and a["brier"] is None
        assert a["decisions"][0]["probability"] != b["decisions"][0]["probability"]
        assert a["decisions"][0]["features"]["quote"] == b["decisions"][0]["features"]["quote"]
        assert a["snapshot"]["prompts"]["research"] == b["snapshot"]["prompts"]["research"]
        assert a["forecast_set"] == rows[0]["id"]

        def settle(data):
            row = data.snapshots[0]
            return data.model_copy(
                update={
                    "settlements": [
                        Settlement(ticker=row.ticker, outcome=1, settled_at=row.closes_at + 5)
                    ]
                }
            )

        monkeypatch.setattr(weather, "resolve", settle)
        desk.step()
        assert desk.s.orders()[0]["status"] == "won"
        assert len(desk.s.runs()) == 4
        assert desk.s.runs()[1]["brier"] == pytest.approx(
            (1 - a["decisions"][0]["probability"]) ** 2
        )
        assert desk.s.runs()[-1] == a
        desk.experiment("Frozen", cutoff=before["now"], variant="wider_edge")
        scored = desk.s.runs()[0]
        assert scored["policy"]["min_edge"] == 0.10
        assert scored["forecast_set"] == rows[0]["id"]
        assert scored["decisions"] == a["decisions"]
        assert scored["orders"][0]["settled_at"] > before["now"]
        assert scored["decision_portfolio"] == before["portfolio"]
        assert scored["pnl"] > 0 and scored["decision_portfolio"]["pnl"] == 0
    with closing(Desk(path.parent, "kalshi", "intrinsic", path)) as desk:
        assert len(desk.s.runs()) == 5
        assert desk.s.orders()[0]["status"] == "won"


def test_dashboard_recording_compatibility(trial):
    path, _ = trial
    rows = capture_pair(trial)

    async def request(desk):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(desk)), base_url="http://127.0.0.1"
        ) as client:
            body = dict(name="Replay", variant="cautious", forecast_set=rows[0]["id"])
            assert (await client.post("/api/backtests", json=body)).status_code == 422
            body.update(forecast_set=rows[1]["id"], min_edge=0.81)
            state = (await client.post("/api/backtests", json=body)).json()
            report = state["runs"][0]
            assert report["variant"] == "cautious" and report["policy"]["min_edge"] == 0.81
            assert report["snapshot"]["config"]["policy"]["min_edge"] == 0.05
            assert report["orders"] == [] and len(state["orders"]) == 1
            assert (
                await client.post("/api/backtests", json=dict(name="Bad", variant="../"))
            ).status_code == 422

    with closing(Desk(path.parent, "kalshi", "intrinsic", path)) as desk:
        anyio.run(request, desk)
