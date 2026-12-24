"""Durable control/test comparisons. Scoring labels are joined only after both ledgers finish."""

import json
import time
from collections import defaultdict

from .dataset import Dataset
from .experiments import policy_for, select_recording
from .jobs import TaskError
from .replay import run
from .store import encode
from .variants import load_variant


def historical_inputs(data: Dataset) -> Dataset:
    """The stored archive has no depth. Assume one contract only for this simulation."""
    quotes = []
    for m in data.snapshots:
        quotes.append(
            m.model_copy(
                update={
                    # Each temperature band has its own earlier midpoint. Do not share it with siblings.
                    "event": m.ticker,
                    "yes_size": 1.0 if m.yes_ask else None,
                    "no_size": 1.0 if m.no_ask else None,
                }
            )
        )
    return data.model_copy(update={"snapshots": quotes})


def _outcomes(data):
    labels = {s.ticker: s for s in data.settlements}
    markets = {}
    for quote in sorted(data.snapshots, key=lambda m: (m.opens_at, m.ticker, m.as_of)):
        label = labels.get(quote.ticker)
        markets.setdefault(
            quote.ticker,
            dict(
                ticker=quote.ticker,
                title=quote.title,
                event=quote.event,
                opens_at=quote.opens_at,
                as_of=quote.as_of,
                ground_truth=label.outcome if label else None,
                settled_at=label.settled_at if label else None,
            ),
        )
    return markets


def _decisions(report):
    latest = {}
    # Keep the decision corresponding to the fill, otherwise the last actual estimate.
    for d in sorted(report["decisions"], key=lambda d: (d["created_at"], d["id"])):
        ticker = d["ticker"]
        old = latest.get(ticker)
        if not old or (
            old["action"] != "buy" and (d["probability"] is not None or old["probability"] is None)
        ):
            latest[ticker] = d
    orders = {o["ticker"]: o for o in report["orders"]}
    return latest, orders


def _arm(ticker, index):
    decisions, orders = index
    d = decisions.get(ticker, {})
    o = orders.get(ticker, {})
    return dict(
        probability=d.get("probability"),
        action=d.get("action", "none"),
        reason=d.get("reason", "No decision within replay window"),
        side=o.get("side"),
        quantity=o.get("quantity", 0),
        price=o.get("price"),
        pnl=o.get("pnl", 0),
        cost=o.get("cost", 0),
        fee=o.get("fee", 0),
        decision_at=d.get("created_at"),
        market_probability=d.get("market_probability"),
    )


def compare_markets(facts, control, test):
    left, right = _decisions(control), _decisions(test)
    rows = []
    for ticker, market in facts.items():
        a, b = _arm(ticker, left), _arm(ticker, right)
        rows.append(
            dict(
                market,
                control=a,
                test=b,
                delta_pnl=round(b["pnl"] - a["pnl"], 6)
                if None not in (a["pnl"], b["pnl"])
                else None,
            )
        )
    return rows


def _summary(row):
    metadata = json.loads(row["metadata"])
    job = json.loads(row["job"]) if row["job"] else None
    status = job["status"] if job else "completed"
    progress = job["progress"] if job else 100
    eta = None
    if status == "running" and progress >= 5 and job.get("started_at"):
        elapsed = time.time() - job["started_at"]
        if elapsed >= 2:
            eta = max(1, round(elapsed * (100 - progress) / progress))
    return dict(
        metadata,
        id=row["id"],
        status=status,
        progress=progress,
        eta_seconds=eta,
        stage=job["stage"] if job else "Completed",
        error=job["error"] if job else None,
        deletable=status not in ("running", "queued"),
    )


class Comparisons:
    def __init__(self, lab, library):
        self.lab = lab
        self.jobs = lab.jobs
        self.library = library
        with self.jobs.lock, self.jobs.db as db:
            db.execute("""CREATE TABLE IF NOT EXISTS comparisons(
                id TEXT PRIMARY KEY, job_id TEXT UNIQUE, metadata TEXT NOT NULL,
                details TEXT)""")
            self._import_previous(db)

    def _import_previous(self, db):
        """Index old production batches once. No positions, labels or forecast sets are changed."""
        groups = defaultdict(list)
        for row in db.execute("""SELECT id,result FROM runs
          WHERE json_extract(result,'$.kind')='backtest'
          AND json_extract(result,'$.batch_id') IS NOT NULL ORDER BY id"""):
            report = json.loads(row[1])
            groups[report["batch_id"]].append((row[0], report))
        for group in groups.values():
            baseline = next((pair for pair in group if pair[1]["variant"] == "production"), None)
            if not baseline:
                continue
            cid, control = baseline
            for tid, test in group:
                if tid == cid or test["dataset"] != control["dataset"]:
                    continue
                identifier = f"legacy-{cid}-{tid}"
                if db.execute("SELECT 1 FROM comparisons WHERE id=?", (identifier,)).fetchone():
                    continue
                source = self.lab.desk.data
                if test["dataset"].split(" @ ")[0] != source.label:
                    # An archive may since have gained settlements. Never invent labels.
                    continue
                name = control["name"].rsplit(" · ", 1)[0]
                meta = dict(
                    name=name,
                    control=control["variant"],
                    test=test["variant"],
                    source_id="default",
                    dataset=source.label,
                    created_at=test["created_at"],
                    legacy_ids=[cid, tid],
                    **_totals(control, test),
                )
                details = dict(
                    markets=compare_markets(_outcomes(source), control, test),
                    assumptions=_notes(source, control.get("backend") == "intrinsic", False),
                )
                db.execute(
                    "INSERT INTO comparisons(id,metadata,details) VALUES(?,?,?)",
                    (identifier, encode(meta), encode(details)),
                )

    def submit(self, *, control, test, source_id):
        if control == test:
            raise TaskError("Select two different strategies.")
        variants = [load_variant(control), load_variant(test)]
        historical = source_id.startswith("hist-")
        if historical:
            data, sets = self.library.load(source_id), {}
        else:
            data, sets = self.lab.source(source_id)
        recordings = [select_recording(sets, data, v) for v in variants]
        name = f"{control} vs {test}"
        frozen_label = data.label

        def register(db, job):
            meta = dict(
                name=name,
                control=control,
                test=test,
                source_id=source_id,
                dataset=frozen_label,
                created_at=job["created_at"],
                control_pnl=None,
                test_pnl=None,
                delta_pnl=None,
                delta_return=None,
            )
            db.execute(
                "INSERT INTO comparisons(id,job_id,metadata) VALUES(?,?,?)",
                (job["batch_id"], job["id"], encode(meta)),
            )

        def work(group):
            job = group[0]
            self.jobs.progress(job, 1, "Loading frozen inputs")
            inputs = historical_inputs(data) if historical else data
            results = []
            for i, (v, recording) in enumerate(zip(variants, recordings, strict=True)):
                label = "Control" if not i else "Test"

                def progress(percent, stage):
                    self.jobs.progress(job, 2 + i * 47 + percent * 47 // 100, f"{label} · {stage}")

                progress(0, "Preparing ledger")
                report = run(
                    inputs,
                    f"{label} · {v.name}",
                    policy_for(v),
                    variant=v,
                    recording=recording,
                    progress=progress,
                )
                report.update(batch_id=job["batch_id"], dataset=frozen_label)
                if historical:
                    report["backend"] = "lagged_midpoint"
                results.append(report)
            self.jobs.progress(job, 97, "Joining final outcomes")
            a, b = results
            details = dict(
                control=a,
                test=b,
                markets=compare_markets(_outcomes(data), a, b),
                assumptions=_notes(data, bool(sets), historical),
            )
            payload = encode(details)
            with self.jobs.lock, self.jobs.db as db:
                meta = json.loads(
                    db.execute(
                        "SELECT metadata FROM comparisons WHERE job_id=?", (job["id"],)
                    ).fetchone()[0]
                )
                meta.update(_totals(a, b))
                db.execute(
                    "UPDATE comparisons SET metadata=?,details=? WHERE job_id=?",
                    (encode(meta), payload, job["id"]),
                )
                self.jobs.complete(job)

        return self.jobs.submit("backtest", name, [test], work, register=register)

    def _rows(self, identifier=None):
        fields = ", c.details" if identifier else ""
        query = f"""SELECT c.id,c.metadata,j.body AS job {fields}
                 FROM comparisons c LEFT JOIN experiment_jobs j ON c.job_id=j.id"""
        args = ()
        if identifier is not None:
            query += " WHERE c.id=?"
            args = (identifier,)
        query += " ORDER BY json_extract(c.metadata,'$.created_at') DESC, c.rowid DESC"
        cur = self.jobs.db.execute(query, args)
        return [dict(zip([c[0] for c in cur.description], row)) for row in cur]

    def list(self):
        with self.jobs.lock:
            return [_summary(row) for row in self._rows()]

    def detail(self, identifier):
        with self.jobs.lock:
            rows = self._rows(identifier)
            if not rows:
                raise TaskError("Unknown backtest.")
            summary = _summary(rows[0])
            detail = (
                json.loads(rows[0]["details"])
                if rows[0]["details"]
                else dict(control=None, test=None, markets=[], assumptions=[])
            )
            for key, run_id in zip(("control", "test"), summary.get("legacy_ids", [])):
                detail[key] = json.loads(
                    self.jobs.db.execute(
                        "SELECT result FROM runs WHERE id=?", (run_id,)
                    ).fetchone()[0]
                )
            return dict(
                summary=summary,
                delta_pnl=summary["delta_pnl"],
                delta_return=summary["delta_return"],
                **detail,
            )

    def delete(self, identifier):
        with self.jobs.lock, self.jobs.db as db:
            row = db.execute(
                "SELECT job_id,metadata FROM comparisons WHERE id=?", (identifier,)
            ).fetchone()
            if not row:
                raise TaskError("Unknown backtest.")
            job_id, metadata = row
            if job_id:
                job = json.loads(
                    db.execute("SELECT body FROM experiment_jobs WHERE id=?", (job_id,)).fetchone()[
                        0
                    ]
                )
                if job["status"] in ("queued", "running"):
                    raise BlockingIOError("Wait for this comparison to finish before deleting it.")
                db.execute("DELETE FROM experiment_jobs WHERE id=?", (job_id,))
            db.execute("DELETE FROM comparisons WHERE id=?", (identifier,))
            for run_id in json.loads(metadata).get("legacy_ids", []):
                if not db.execute(
                    """SELECT 1 FROM comparisons c, json_each(c.metadata,'$.legacy_ids') item
                                    WHERE item.value=?""",
                    (run_id,),
                ).fetchone():
                    db.execute("DELETE FROM runs WHERE id=?", (run_id,))
                    db.execute(
                        "DELETE FROM experiment_jobs WHERE json_extract(body,'$.run_id')=? AND json_extract(body,'$.kind')='backtest'",
                        (run_id,),
                    )
        return {"deleted": identifier}


def _totals(a, b):
    # Do not present an ungraded portfolio as a tie.
    pending = any(r["orders"] and all(o["status"] == "open" for o in r["orders"]) for r in (a, b))
    return dict(
        control_pnl=a["pnl"],
        test_pnl=b["pnl"],
        delta_pnl=None if pending else round(b["pnl"] - a["pnl"], 6),
        delta_return=None
        if pending
        else round(b["pnl"] / b["initial"] - a["pnl"] / a["initial"], 10),
    )


def _notes(data, recorded, historical):
    if historical:
        return [
            "The baseline takes the midpoint of the last hourly candle ending 4–6 hours after open if both quotes exist. Trades use a candle ending 12–13 hours after open.",
            "Simulated fills assume one contract at the hourly quote. Depth and the exact time of the last quote within each hour are unknown.",
            "Screening rules, probability adjustments and order policies apply. No model calls. Prompt changes alone have no effect.",
        ]
    if recorded:
        return [
            "Previously recorded forecasts only. Open trades are carried at cost until settlement."
        ]
    if data.snapshots[0].venue == "sample":
        return ["Synthetic archive for testing. Offline signals do not exercise model prompts."]
    return ["Offline archive. No live model calls."]
