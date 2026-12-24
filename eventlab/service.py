"""Local control plane for a single desk and isolated A/B experiments."""

import fcntl
import os
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path

from .dataset import HOUR, START, load, sample
from .engine import Engine, Policy
from .intrinsic import read_sets
from .reasoning import build_pipeline
from .replay import Replay, evidence_reader, run
from .store import Store
from .variants import list_variants, load_variant, restore_variant


class Desk:
    def __init__(
        self, folder: Path, mode="sample", backend="offline", archive=None, evidence=None, batch=3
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
        policy = Policy(**production.config["policy"])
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

    def close(self):
        self.s.close()
        self.lock.close()

    def _apply_capture(self):
        # The first capture is the desk. Comparisons always get isolated ledgers.
        first = next(iter(self.sets.values()))
        base = restore_variant(first.snapshot)
        self.replay = Replay(self.data, self.s, Policy(**base.config["policy"]), base, first)
        self.replay.advance(self.data.timeline()[-1])
        if self.s.get("evaluated") != self.data.label:
            for recording in self.sets.values():
                v = restore_variant(recording.snapshot)
                report = run(
                    self.data, v.name, Policy(**v.config["policy"]), variant=v, recording=recording
                )
                self.s.save_run(report)
            with self.s.db:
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
        policy = Policy(**v.config["policy"])
        if estimator is not None:
            policy = replace(policy, estimator=estimator)
        if min_edge is not None:
            policy = replace(policy, min_edge=min_edge)
        if forecast_set is not None:
            if forecast_set not in self.sets:
                raise ValueError("unknown forecast recording")
            recording = self.sets[forecast_set]
        elif self.sets and not self.data.evidence:
            recording = next((r for r in self.sets.values() if r.snapshot == v.snapshot()), None)
            if recording is None:
                recording = next((r for r in self.sets.values() if r.compatible(v)), None)
            if recording is None:
                raise ValueError("this model or prompt needs a compatible forward recording")
        else:
            recording = None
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
        return dict(
            mode=self.mode,
            backend=self.backend,
            dataset=self.data.label,
            variants=[v.snapshot() for v in variants],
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
            runs=self.s.runs(),
        )

    def update(self, operation):
        if not self.guard.acquire(False):
            raise BlockingIOError("A cycle is in progress")
        try:
            operation()
            return self.state()
        finally:
            self.guard.release()
