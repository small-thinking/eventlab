"""Replay a versioned archive on a simulated clock without network clients."""

import hashlib
import json
import time
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path

from .dataset import Dataset
from .engine import Engine, Policy
from .intrinsic import ForecastSet, RecordedPipeline
from .reasoning import build_pipeline
from .store import Store
from .variants import Variant, load_variant


def revision():
    files = sorted(Path(__file__).parent.glob("*.py"))
    return hashlib.sha256(b"".join(f.read_bytes() for f in files)).hexdigest()[:12]


class Replay:
    def __init__(
        self,
        data: Dataset,
        store: Store,
        policy: Policy,
        variant: Variant | None = None,
        recording: ForecastSet | None = None,
    ):
        self.data = data
        variant = variant or load_variant()
        if recording is not None:
            recording.validate_for(data, variant)
            pipeline = RecordedPipeline(recording, variant)
        else:
            pipeline = build_pipeline("offline", replay=True)
            pipeline.screening = variant.config["screening"]
        self.engine = Engine(store, pipeline, policy)
        self.s = store
        self.snapshots = defaultdict(list)
        self.settlements = defaultdict(list)
        self.updates = defaultdict(set)
        for m in data.snapshots:
            self.snapshots[m.as_of].append(m)
        for result in data.settlements:
            self.settlements[result.settled_at].append(result)
        for evidence in data.evidence:
            self.updates[evidence.available_at].add(evidence.event)

    def ingest(self, now):
        with self.s.db as db:
            for result in self.settlements[now]:
                self.s.settle(result.ticker, result.outcome, now)
            for m in self.snapshots[now]:
                self.s.enqueue(dict(m.model_dump(), outcome=None), now)
            for event in self.updates[now]:
                rows = db.execute(
                    "SELECT ticker FROM jobs WHERE json_extract(market,'$.event')=?", (event,)
                )
                for row in rows.fetchall():
                    self.s.wake(row[0], now, "New evidence")
            self.s.put("now", now)

    def advance(self, until, hold_last=False):
        now = self.s.get("now", 0)
        if until < now:
            raise ValueError("cannot rewind an existing desk")
        # Consume overdue pending work at its original time, including on restart.
        self.engine.drain(now, self.data.evidence_at)
        for timestamp in [t for t in self.data.timeline() if now < t <= until] + [until]:
            while True:
                due = self.s.db.execute("""SELECT min(due_at) FROM jobs
                                       WHERE status IN ('pending','deferred')""").fetchone()[0]
                if due is None or due >= timestamp:
                    break
                self.engine.drain(due, self.data.evidence_at)
            if timestamp != self.s.get("now", 0):
                self.ingest(timestamp)
            if not (hold_last and timestamp == until):
                self.engine.drain(timestamp, self.data.evidence_at)


def run(
    data: Dataset,
    name: str,
    policy: Policy,
    cutoff: int | None = None,
    *,
    variant: Variant | None = None,
    recording: ForecastSet | None = None,
):
    variant = variant or load_variant()
    store = Store()
    try:
        replay = Replay(data, store, policy, variant, recording)
        timeline = data.timeline()
        # A frozen strategy may use settlement labels after the cutoff for scoring only.
        end = min(cutoff, timeline[-1]) if cutoff is not None else timeline[-1]
        if end < min(m.as_of for m in data.snapshots):
            raise ValueError("Cutoff predates every market in this archive")
        replay.advance(end)
        decision_portfolio = store.portfolio()
        if cutoff is not None:
            with store.db:
                for item in sorted(data.settlements, key=lambda item: item.settled_at):
                    if item.settled_at > end:
                        store.settle(item.ticker, item.outcome, item.settled_at)
        orders = store.orders()
        decisions = store.decisions()
        labels = {s.ticker: s.outcome for s in data.settlements}
        scored = [
            d
            for d in decisions
            if d["ticker"] in labels
            and d["probability"] is not None
            and d["market_probability"] is not None
        ]

        def score(key):
            if not scored:
                return None
            return sum((d[key] - labels[d["ticker"]]) ** 2 for d in scored) / len(scored)

        curve = [dict(time=timeline[0], equity=1000)]
        changes = defaultdict(float)
        for order in orders:
            if order["settled_at"]:
                changes[order["settled_at"]] += order["pnl"]
        for t in sorted(changes):
            curve.append(dict(time=t, equity=round(curve[-1]["equity"] + changes[t], 6)))
        curve_end = max(end, curve[-1]["time"])
        if curve[-1]["time"] != curve_end:
            curve.append(dict(time=curve_end, equity=curve[-1]["equity"]))
        return dict(
            name=name,
            dataset=data.label + (f" @ {cutoff}" if cutoff is not None else ""),
            cutoff=cutoff,
            decision_portfolio=decision_portfolio,
            model_stages=list(recording.forecast.stages) if recording else [],
            backend="intrinsic" if recording else "offline",
            variant=variant.name,
            fingerprint=variant.fingerprint,
            snapshot=variant.snapshot(),
            forecast_set=recording.id if recording else None,
            revision=revision(),
            min_edge=policy.min_edge,
            estimator=policy.estimator,
            policy=asdict(policy),
            created_at=int(time.time()),
            **store.portfolio(),
            brier=score("probability"),
            market_brier=score("market_probability"),
            predictions=len(scored),
            decisions=decisions,
            orders=orders,
            curve=curve,
        )
    finally:
        store.close()


def evidence_reader(path: Path | None):
    """Optional append-only JSONL sources for forward paper runs, keyed by event."""
    from .dataset import Evidence

    if path is None:
        return lambda event, now: []
    rows = [
        Evidence.model_validate(json.loads(line))
        for line in path.read_bytes().splitlines()
        if line.strip()
    ]

    def evidence_at(event, now):
        latest = {}
        for e in sorted(rows, key=lambda r: r.available_at):
            if e.event == event and e.available_at <= now:
                latest[e.url] = e.model_dump()
        return list(latest.values())

    return evidence_at
