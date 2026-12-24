"""Local control plane for a single desk and isolated A/B experiments."""

import fcntl
import threading
import time
from pathlib import Path

from .dataset import HOUR, START, load, sample
from .engine import Engine, Policy
from .reasoning import build_pipeline
from .replay import Replay, evidence_reader, run
from .store import Store


class Desk:
    def __init__(
        self, folder: Path, mode="sample", backend="offline", archive=None, evidence=None, batch=3
    ):
        if mode not in ("sample", "kalshi", "polymarket_us") or backend not in (
            "offline",
            "openai",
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
        self.data = load(archive) if archive else sample()
        self.guard = threading.Lock()
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        stem = folder / f"{mode}-{backend}"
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
        if mode == "sample":
            self.replay = Replay(sample(), self.s, Policy())
            if not self.s.get("now"):
                self.replay.advance(START + 6 * HOUR, hold_last=True)
            if archive is None and not self.s.runs():
                self.experiment("Baseline", 0.05)
                self.experiment("Shrinkage", 0.05, "shrink")
        else:
            self.engine = Engine(self.s, build_pipeline(backend, False), Policy(), live=True)

    def close(self):
        self.s.close()
        self.lock.close()

    def experiment(self, name, min_edge, estimator="mean", cutoff=None):
        return self.s.save_run(run(self.data, name, Policy(min_edge, estimator=estimator), cutoff))

    def step(self):
        if self.mode == "sample":
            self.replay.advance(self.s.get("now") + HOUR)
        else:
            self.engine.poll(self.batch, evidence_reader(self.evidence))

    def state(self):
        return dict(
            mode=self.mode,
            backend=self.backend,
            dataset=self.data.label,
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
