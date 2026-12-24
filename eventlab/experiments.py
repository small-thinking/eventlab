"""Run isolated replays in parallel and commit prospective A/B studies as a unit."""

import json
import time
from dataclasses import replace
from datetime import datetime

from . import weather
from .dataset import Dataset, sample
from .engine import Policy
from .intrinsic import NY, ForecastSet, capture_forward, inputs_id
from .jobs import Jobs, TaskError
from .replay import run, settle_frozen
from .store import encode
from .variants import load_variant, policy_kwargs


def policy_for(variant, min_edge=None, estimator=None):
    policy = Policy(**policy_kwargs(variant.config))
    if estimator is not None:
        policy = replace(policy, estimator=estimator)
    if min_edge is not None:
        policy = replace(policy, min_edge=min_edge)
    return policy


def select_recording(sets, data, variant, forecast_set=None):
    if forecast_set is not None:
        if forecast_set not in sets:
            raise ValueError("unknown forecast recording")
        return sets[forecast_set]
    if not sets or data.evidence:
        return None
    for item in sets.values():
        if item.snapshot == variant.snapshot():
            return item
    for item in sets.values():
        if item.compatible(variant):
            return item
    raise TaskError(
        f"{variant.name} has no matching forecast. Record this version in a forward test first."
    )


def study_summary(identifier, name, day, created, data, variants, run_ids):
    total = len({m.ticker for m in data.snapshots})
    settled = len(data.settlements)
    return dict(
        id=identifier,
        name=name,
        date=day,
        created_at=created,
        variants=variants,
        run_ids=run_ids,
        total=total,
        settled=settled,
        status="settled" if settled == total else "partial" if settled else "pending",
    )


def _arms(names):
    if len(set(names)) != len(names):
        raise TaskError("Choose each strategy only once.")
    # Freeze every file at submission, including inherited prompts.
    return {name: load_variant(name) for name in dict.fromkeys(["production", *names])}


def _title(name, kind):
    return name.strip() or f"{kind} {datetime.now(NY):%b %d · %H:%M:%S}"


class Experiments:
    def __init__(self, desk, path, client_factory):
        self.desk = desk
        self.jobs = Jobs(path)
        self.client_factory = client_factory

    def history(self):
        with self.jobs.lock:
            studies = [
                json.loads(row[0])
                for row in self.jobs.db.execute(
                    "SELECT metadata FROM forward_tests ORDER BY rowid DESC"
                )
            ]
        if self.desk.backend == "intrinsic":
            studies.append(self.desk.s.get("capture_study"))
        return studies

    def source(self, identifier):
        if identifier == "default":
            return self.desk.data, self.desk.sets
        if identifier == "baseline":
            return sample(), {}
        with self.jobs.lock:
            row = self.jobs.db.execute(
                "SELECT archive,recordings FROM forward_tests WHERE id=?", (identifier,)
            ).fetchone()
        if row is None:
            raise TaskError("Unknown recording source.")
        data = Dataset.model_validate_json(row[0])
        records = [ForecastSet.model_validate(r) for r in json.loads(row[1])]
        return data, {r.id: r for r in records}

    def sources(self, studies, variants):
        def describe(identifier, label):
            data, sets = self.source(identifier)
            compatible = [
                v.name for v in variants if not sets or any(r.compatible(v) for r in sets.values())
            ]
            return dict(
                id=identifier,
                label=label,
                compatible=compatible,
                synthetic=data.snapshots[0].venue == "sample",
                kind="builtin" if identifier in {"default", "baseline"} else "forward",
                deletable=False,
                market_count=len({m.ticker for m in data.snapshots}),
                settled=len(data.settlements),
            )

        baseline = "Offline baseline · 20 synthetic markets"
        offline_default = self.desk.archive is None
        sources = [describe("default", baseline if offline_default else self.desk.data.label)]
        sources.extend(
            describe(s["id"], s["name"] + " · " + s["date"])
            for s in studies
            if not s["id"].startswith("capture-")
        )
        if not offline_default:
            sources.append(describe("baseline", baseline))
        return sources

    def backtest(
        self, *, name, variants, cutoff=None, min_edge=None, estimator=None, source_id="default"
    ):
        arms = _arms(variants)
        data, sets = self.source(source_id)
        if cutoff is not None and cutoff < min(m.as_of for m in data.snapshots):
            raise TaskError("The cutoff predates the first market snapshot.")
        title = _title(name, "Replay")
        recordings = {k: select_recording(sets, data, v) for k, v in arms.items()}

        def work(group):
            job = group[0]
            v = arms[job["variant"]]

            def progress(percent, stage):
                self.jobs.progress(job, percent, stage)

            progress(2, "Preparing isolated ledger")
            policy = policy_for(v) if v.name == "production" else policy_for(v, min_edge, estimator)
            result = run(
                data,
                f"{title} · {v.name}",
                policy,
                cutoff,
                variant=v,
                recording=recordings[v.name],
                progress=progress,
            )
            result["batch_id"] = job["batch_id"]
            progress(98, "Saving report")
            with self.jobs.lock, self.jobs.db:
                self.jobs.complete(job, result)

        return self.jobs.submit("backtest", title, list(arms), work)

    def forward(self, *, name, variants, date, confirm_cost):
        if not self.client_factory:
            raise TaskError(
                "Start the local server with --enable-forward and configure the OpenAI key."
            )
        if not confirm_cost:
            raise TaskError("Confirm paid model usage for this test.")
        if date <= datetime.now(NY).date():
            raise TaskError("Choose a future day in New York.")
        arms = _arms(variants)
        if len(arms) < 2:
            raise TaskError("Select at least one challenger.")
        title = _title(name, "Forward")

        def work(group):
            batch = group[0]["batch_id"]
            by_variant = {job["variant"]: job for job in group}

            def progress(key, percent, stage):
                self.jobs.progress(by_variant[key], percent, stage)

            progress("production", 3, "Checking open markets")
            try:
                with self.client_factory() as client:
                    data, sets = capture_forward(date, list(arms.values()), client, progress)
            except ValueError as exc:
                if str(exc) == "No eligible KXHIGHNY markets for requested day":
                    raise TaskError(
                        "No eligible NYC high markets are open for this date. Try tomorrow."
                    ) from None
                raise
            reports = []
            for item, v in zip(sets, arms.values(), strict=True):
                progress(v.name, 85, "Simulating paper fills")
                result = run(data, f"{title} · {v.name}", policy_for(v), variant=v, recording=item)
                result.update(kind="forward", batch_id=batch)
                reports.append(result)
                progress(v.name, 96, "Freezing decisions")
            with self.jobs.lock, self.jobs.db as db:
                ids = [
                    self.jobs.complete(job, report)
                    for job, report in zip(group, reports, strict=True)
                ]
                meta = study_summary(
                    batch, title, date.isoformat(), int(time.time()), data, list(arms), ids
                )
                db.execute(
                    "INSERT INTO forward_tests VALUES(?,?,?,?)",
                    (
                        batch,
                        encode(meta),
                        data.model_dump_json(),
                        encode([r.model_dump() for r in sets]),
                    ),
                )

        return self.jobs.submit("forward", title, list(arms), work)

    def settle(self, identifier):
        meta = next((s for s in self.history() if s["id"] == identifier), None)
        if not meta:
            raise TaskError("Unknown study.")
        if meta["status"] == "settled":
            raise TaskError("This study is already settled.")

        def work(group):
            job = group[0]
            self.jobs.progress(job, 10, "Checking Kalshi results")
            if identifier.startswith("capture-"):
                with self.desk.guard:
                    self.desk._refresh_labels()
                    summary = self.desk.s.get("capture_study")
                with self.jobs.lock, self.jobs.db:
                    self.jobs.complete(job, run_id=summary["run_ids"][0])
                return
            data, records = self.source(identifier)
            saved = list(records.values())
            if not saved or any(r.inputs != inputs_id(data) for r in saved):
                raise TaskError("The saved market data no longer matches the study.")
            updated = weather.resolve(data)
            self.jobs.progress(job, 80, "Scoring frozen decisions")
            with self.jobs.lock, self.jobs.db as db:
                ids = meta["run_ids"]
                if updated != data:
                    new_ids = []
                    for run_id, recording in zip(ids, saved, strict=True):
                        original = json.loads(
                            db.execute("SELECT result FROM runs WHERE id=?", (run_id,)).fetchone()[
                                0
                            ]
                        )
                        if (
                            original["forecast_set"] != recording.id
                            or original["dataset"] != data.label
                        ):
                            raise TaskError("The archive no longer matches its frozen reports.")
                        report = settle_frozen(updated, original)
                        new_ids.append(
                            db.execute(
                                "INSERT INTO runs(result) VALUES(?)", (encode(report),)
                            ).lastrowid
                        )
                    ids = new_ids
                    summary = study_summary(
                        identifier,
                        meta["name"],
                        meta["date"],
                        meta["created_at"],
                        updated,
                        meta["variants"],
                        ids,
                    )
                    db.execute(
                        "UPDATE forward_tests SET metadata=?, archive=? WHERE id=?",
                        (encode(summary), updated.model_dump_json(), identifier),
                    )
                self.jobs.complete(job, run_id=ids[0])

        return self.jobs.submit("settlement", meta["name"], ["All strategies"], work)
