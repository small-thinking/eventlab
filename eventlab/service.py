"""Local control plane for a single desk and isolated A/B experiments."""

import fcntl
import os
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from .comparisons import Comparisons
from .dataset import HOUR, START, load, sample
from .engine import Engine
from .experiments import Experiments, policy_for, select_recording, study_summary
from .intrinsic import NY, read_sets
from .jobs import TaskError
from .library import DatasetLibrary
from .reasoning import build_pipeline
from .replay import Replay, evidence_reader, run, settle_frozen
from .store import Store
from .variants import list_variants, load_variant, prompt_sources, restore_variant


class Desk:
    def __init__(
        self,
        folder: Path,
        mode="sample",
        backend="offline",
        archive=None,
        evidence=None,
        batch=3,
        *,
        forward_client=None,
        dataset_dir: Path | None = None,
    ):
        if mode not in ("sample", "kalshi", "polymarket_us") or backend not in (
            "offline",
            "openai",
            "intrinsic",
        ):
            raise ValueError("unknown desk")
        if backend == "openai" and mode != "polymarket_us":
            raise ValueError(
                "OpenAI is available only on an explicitly selected Polymarket US desk"
            )
        self.mode = mode
        self.backend = backend
        self.batch = batch
        self.evidence = evidence
        self.archive = archive
        self.data = load(archive) if archive else sample()
        self.sets = read_sets(archive, self.data)
        if backend == "intrinsic" and (
            mode != "kalshi" or not self.sets or self.data.snapshots[0].venue != "kalshi"
        ):
            raise ValueError("intrinsic desk needs --mode kalshi and an archive made by record")
        self.guard = threading.Lock()
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        suffix = "-" + next(iter(self.sets)) if backend == "intrinsic" else ""
        if mode == "sample" and archive:
            suffix = "-" + self.data.label.rsplit(" / ", 1)[1]
        stem = folder / f"{mode}-{backend}{suffix}"
        self.lock = stem.with_suffix(".lock").open("a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.lock.close()
            raise RuntimeError(
                "desk in use, choose another --data-dir or stop the existing server"
            ) from exc
        self.s = Store(stem.with_suffix(".sqlite"))
        self.s.recover()
        with self.s.db:
            self.s.put("mode", mode)
        production = load_variant()
        policy = policy_for(production)
        if backend == "intrinsic":
            self._apply_capture()
        elif mode == "sample":
            self.replay = Replay(self.data, self.s, policy, production)
            if not self.s.get("now"):
                start = min(m.as_of for m in self.data.snapshots) if archive else START + 6 * HOUR
                self.replay.advance(start, hold_last=True)
            if archive is None and not self.s.runs():
                self.experiment("Baseline")
                self.experiment("Shrinkage", estimator="shrink")
        else:
            pipeline = build_pipeline(backend, False)
            pipeline.screening = production.config["screening"]
            self.engine = Engine(self.s, pipeline, policy, live=True)

        self.lab = Experiments(self, stem.with_suffix(".sqlite"), forward_client)
        self.library = DatasetLibrary(
            dataset_dir if dataset_dir is not None else folder / "datasets"
        )
        self.comparisons = Comparisons(self.lab, self.library)

    def close(self):
        self.lab.jobs.close()
        self.s.close()
        self.lock.close()

    def _apply_capture(self):
        # The first capture is the desk. Comparisons always get isolated ledgers.
        first = next(iter(self.sets.values()))
        base = restore_variant(first.snapshot)
        self.replay = Replay(self.data, self.s, policy_for(base), base, first)
        self.replay.advance(self.data.timeline()[-1])
        identifier = "capture-" + first.id
        prior = self.s.get("capture_study")
        if prior and self.s.get("evaluated") == self.data.label:
            return
        # Adopt existing CLI captures without regenerating past decisions or reports.
        previous = {r["id"]: r for r in self.s.runs()}
        ids = []
        versions = []
        for index, recording in enumerate(self.sets.values()):
            v = restore_variant(recording.snapshot)
            versions.append(v.name)
            existing = next(
                (
                    r
                    for r in previous.values()
                    if r.get("forecast_set") == recording.id
                    and r["dataset"] == self.data.label
                    and r["name"] == v.name
                    and r.get("fingerprint") == v.fingerprint
                    and r["cutoff"] is None
                ),
                None,
            )
            if existing:
                ids.append(existing["id"])
                continue
            if prior:
                report = settle_frozen(self.data, previous[prior["run_ids"][index]])
            else:
                report = run(self.data, v.name, policy_for(v), variant=v, recording=recording)
            report.update(kind="forward", batch_id=identifier)
            ids.append(self.s.save_run(report))
        summary = study_summary(
            identifier,
            self.data.name,
            self.data.name.split()[-1],
            first.forecast.available_at,
            self.data,
            versions,
            ids,
        )
        with self.s.db:
            self.s.put("capture_study", summary)
            self.s.put("evaluated", self.data.label)

    def experiment(
        self,
        name,
        min_edge=None,
        estimator=None,
        cutoff=None,
        variant="production",
        forecast_set=None,
    ):
        v = load_variant(variant)
        policy = policy_for(v, min_edge, estimator)
        recording = select_recording(self.sets, self.data, v, forecast_set)
        report = run(self.data, name, policy, cutoff, variant=v, recording=recording)
        return self.s.save_run(report)

    def _refresh_labels(self):
        from .weather import resolve

        if load(self.archive) != self.data:
            raise ValueError("archive changed on disk, restart this desk")
        updated = resolve(self.data)
        if updated == self.data:
            return
        # Only append observed results. Never rewrite a price or a prediction.
        with tempfile.NamedTemporaryFile(dir=self.archive.parent, delete=False, mode="w") as out:
            out.write(updated.model_dump_json(indent=2))
        os.replace(out.name, self.archive)
        self.data = updated
        self._apply_capture()

    def step(self):
        if self.backend == "intrinsic":
            self._refresh_labels()
        elif self.mode == "sample":
            self.replay.advance(self.s.get("now") + HOUR)
        else:
            self.engine.poll(self.batch, evidence_reader(self.evidence))

    def state(self):
        variants = [load_variant(name) for name in list_variants()]
        studies = self.lab.history()
        # An unreadable local manifest must not disable built-in replays or the live desk.
        library_error = None
        try:
            historical = self.library.list()
        except (TaskError, OSError):
            historical = []
            library_error = (
                "Cannot read the dataset library. Check saved files and permissions, then refresh."
            )
        runs = self.s.runs()
        # Older releases saved initial capture reports without kind/batch metadata.
        by_id = {r["id"]: r for r in runs}
        for study in studies:
            for run_id in study["run_ids"]:
                if run_id in by_id:
                    by_id[run_id].update(kind="forward", batch_id=study["id"])
        return dict(
            jobs=self.lab.jobs.list(),
            backtests=self.comparisons.list(),
            dataset_defaults=dataset_defaults(),
            forward_tests=studies,
            forward_enabled=self.lab.client_factory is not None,
            tomorrow=(datetime.now(NY).date() + timedelta(days=1)).isoformat(),
            mode=self.mode,
            backend=self.backend,
            dataset=self.data.label,
            variants=[dict(v.snapshot(), prompt_sources=prompt_sources(v)) for v in variants],
            dataset_warning=library_error,
            replay_sources=self.lab.sources(studies, variants)
            + [dict(m, compatible=[v.name for v in variants]) for m in historical],
            forecast_sets=[
                dict(
                    r.describe(self.data),
                    compatible=[v.fingerprint for v in variants if r.compatible(v)],
                )
                for r in self.sets.values()
            ],
            synthetic=self.data.snapshots[0].venue == "sample",
            now=self.s.get("now", int(time.time())),
            last_error=self.s.get("last_error"),
            portfolio=self.s.portfolio(),
            queue=self.s.queue(),
            orders=self.s.orders(),
            decisions=self.s.decisions(),
            runs=runs,
        )

    def update(self, operation):
        if not self.guard.acquire(False):
            raise BlockingIOError("A cycle is in progress")
        try:
            operation()
            return self.state()
        finally:
            self.guard.release()


def dataset_defaults():
    today = datetime.now(NY).date()
    return dict(start=(today - timedelta(days=30)).isoformat(), end=today.isoformat())
