"""Bounded local background work. Never replay a paid request on process restart."""

import json
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from .store import encode


class TaskError(ValueError):
    """Only messages constructed locally may be shown to the browser."""


class Jobs:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, timeout=15, check_same_thread=False)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS experiment_jobs (id TEXT PRIMARY KEY, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS forward_tests (
                id TEXT PRIMARY KEY, metadata TEXT NOT NULL, archive TEXT NOT NULL, recordings TEXT NOT NULL
            );
        """)
        # The exclusive desk file lock has already been acquired by the owner.
        with self.db:
            self.db.execute("""
                UPDATE experiment_jobs SET body=json_set(body,
                    '$.status','interrupted','$.stage','Interrupted',
                    '$.error','Server stopped. Review the inputs before resubmitting.')
                WHERE json_extract(body,'$.status') IN ('queued','running')
            """)
        self.replays = ThreadPoolExecutor(max_workers=3, thread_name_prefix="replay")
        self.imports = ThreadPoolExecutor(max_workers=1, thread_name_prefix="history")
        self.live = ThreadPoolExecutor(max_workers=1, thread_name_prefix="forward")

    def close(self):
        self.replays.shutdown(wait=True)
        self.live.shutdown(wait=True)
        self.imports.shutdown(wait=True)
        self.db.close()

    def list(self):
        with self.lock:
            return [
                json.loads(r[0])
                for r in self.db.execute("""
                 SELECT body FROM experiment_jobs
                 WHERE rowid IN (SELECT rowid FROM experiment_jobs ORDER BY rowid DESC LIMIT 200)
                   OR json_extract(body,'$.status') IN ('queued','running')
                 ORDER BY rowid DESC
                 """)
            ]

    def _save(self, job, **changes):
        job.update(changes)
        self.db.execute("UPDATE experiment_jobs SET body=? WHERE id=?", (encode(job), job["id"]))

    def progress(self, job, percent, stage):
        if job["progress"] == percent and job["stage"] == stage:
            return
        with self.lock, self.db:
            started = job.get("started_at") or time.time()
            self._save(job, status="running", progress=percent, stage=stage, started_at=started)

    def complete(self, job, report=None, *, run_id=None):
        """Caller holds the write transaction for the report and its completion marker."""
        if report is not None:
            run_id = self.db.execute(
                "INSERT INTO runs(result) VALUES(?)", (encode(report),)
            ).lastrowid
        self._save(
            job,
            status="completed",
            progress=100,
            stage="Completed",
            run_id=run_id,
            finished_at=time.time(),
        )
        return run_id

    def _perform(self, work, group):
        try:
            work(group)
        except Exception as exc:
            # Never expose upstream payloads, API keys, filesystem paths or traceback details.
            error = (
                str(exc)
                if isinstance(exc, TaskError)
                else f"Task failed ({type(exc).__name__}). Check local inputs and service availability."
            )
            with self.lock, self.db:
                for job in group:
                    self._save(job, status="failed", stage="Failed", error=error, run_id=None)

    def submit(self, kind, name, variants, work, *, register=None):
        batch_id = uuid.uuid4().hex
        created = int(time.time())
        jobs = [
            dict(
                id=uuid.uuid4().hex,
                batch_id=batch_id,
                kind=kind,
                name=name,
                variant=variant,
                status="queued",
                progress=0,
                stage="Queued",
                error=None,
                run_id=None,
                created_at=created,
            )
            for variant in variants
        ]
        with self.lock:
            active = [j for j in self.list() if j["status"] in ("queued", "running")]
            if len(active) + len(jobs) > 48:
                raise BlockingIOError("Too many pending jobs. Wait for the current batch.")
            if kind != "backtest" and any(j["kind"] == kind for j in active):
                raise BlockingIOError(f"A {kind} operation is already in progress.")
            with self.db:
                self.db.executemany(
                    "INSERT INTO experiment_jobs VALUES(?,?)", [(j["id"], encode(j)) for j in jobs]
                )
                if register:
                    register(self.db, jobs[0])
            initial = [j.copy() for j in jobs]
            if kind == "backtest":
                for j in jobs:
                    self.replays.submit(self._perform, work, [j])
            elif kind == "dataset":
                self.imports.submit(self._perform, work, jobs)
            else:
                # Keep the experimental arms together so each sees identical quotes.
                self.live.submit(self._perform, work, jobs)
            return dict(batch_id=batch_id, jobs=initial)
