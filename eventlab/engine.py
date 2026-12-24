"""Shared decision loop. Only the source of quotes and time differs between desks."""

import json
import math
import time
from dataclasses import dataclass

from . import markets
from .store import Store, encode


@dataclass(frozen=True)
class Policy:
    min_edge: float = 0.05
    fee: float = 0.01  # illustrative flat cost per share
    max_cost: float = 25
    max_age: int = 300
    estimator: str = "mean"

    def __post_init__(self):
        if not 0 <= self.min_edge <= 1 or not 0 <= self.fee <= 1 or not 0 < self.max_cost <= 1000:
            raise ValueError("invalid risk settings")
        if self.estimator not in {"mean", "shrink"}:
            raise ValueError("invalid estimator")

    def order(self, m, p, cash, now):
        if m["status"] != "open" or not m["opens_at"] <= now < m["closes_at"]:
            return None, "Market unavailable"
        if not 0 <= now - m["as_of"] <= self.max_age:
            return None, "Stale snapshot"
        choices = []
        for side, prob in (("YES", p), ("NO", 1 - p)):
            price = m[side.lower() + "_ask"]
            depth = m[side.lower() + "_size"]
            if price is None or not 0 < price < 1 or depth is None or depth < 1:
                continue
            unit = round(price + self.fee, 6)
            qty = min(int(depth), math.floor(min(self.max_cost, cash) / unit))
            if qty:
                choices.append((round(prob - unit, 8), side, price, qty))
        if not choices:
            return None, "No executable depth or cash"
        edge, side, price, qty = max(choices)
        if edge <= 0 or edge < self.min_edge:
            return None, "Net edge below threshold"
        return dict(
            side=side,
            quantity=qty,
            price=price,
            cost=round(qty * (price + self.fee), 6),
            fee=round(qty * self.fee, 6),
        ), f"{side} · {edge:.1%} net edge"


def benchmark(m):
    if m["yes_ask"] is None or m["no_ask"] is None:
        return None
    return round((m["yes_ask"] + 1 - m["no_ask"]) / 2, 8)


class Engine:
    def __init__(self, store: Store, pipeline, policy: Policy, live=False):
        self.s = store
        self.pipeline = pipeline
        self.policy = policy
        self.live = live

    def decide(self, job, now, evidence):
        m = json.loads(job["market"])
        if self.live:
            m = markets.refresh(m, int(time.time()))
            now = int(time.time())
        if m["as_of"] > now or m["created_at"] > now:
            raise ValueError("future quote")
        prediction = None
        features = {}
        order = None
        due = now
        if m["status"] in {"closed", "settled"} or now >= m["closes_at"]:
            action, reason = "skip", "Market closed"
        elif m["status"] != "open" or now < m["opens_at"]:
            action, reason = "defer", "Waiting for open market"
            due = max(now + 3600, m["opens_at"])
        else:
            screen = self.pipeline.screen(m, now)
            action, reason = screen["action"], screen["reason"]
            if action == "defer":
                due = now + max(60, int(screen["delay_seconds"]))
            elif action == "research":
                features = self.pipeline.research(m, evidence, now)
                action = "pass"
                reason = "No eligible evidence"
                if features.get("evidence") or features.get("intrinsic_research"):
                    prediction = self.pipeline.predict(m, features, now)
                    if not 0 <= prediction <= 1:
                        raise ValueError("bad probability")
                    if self.policy.estimator == "shrink":
                        prediction = 0.5 * prediction + 0.25
                    if self.live:
                        # Never trade on a quote obtained before the research call.
                        fresh = markets.refresh(m, int(time.time()))
                        if any(fresh[k] != m[k] for k in ("ticker", "title", "event", "rules")):
                            raise ValueError("market changed during research")
                        m, now = fresh, int(time.time())
                    order, reason = self.policy.order(
                        m, prediction, self.s.portfolio()["cash"], now
                    )
                    if order:
                        action = "buy"
            elif action != "skip":
                raise ValueError("unknown screening decision")
            if screen.get("model"):
                features.setdefault("stage_models", {})["screening"] = screen["model"]
                features["screen_reason"] = screen["reason"]
        state = {"skip": "skipped", "defer": "deferred", "pass": "done", "buy": "done"}[action]
        features["quote"] = {
            k: m.get(k) for k in ("as_of", "yes_ask", "no_ask", "yes_size", "no_size")
        }
        with self.s.db as db:
            db.execute(
                """UPDATE jobs SET status=?,due_at=?,reason=?,market=?,failures=0 WHERE id=?""",
                (state, due, reason, encode(m), job["id"]),
            )
            db.execute(
                """INSERT INTO decisions(ticker,title,created_at,reason,action,probability,
                         market_probability,features) VALUES(?,?,?,?,?,?,?,?)""",
                (
                    m["ticker"],
                    m["title"],
                    now,
                    reason,
                    action,
                    prediction,
                    benchmark(m),
                    encode(features),
                ),
            )
            if order:
                db.execute(
                    """INSERT INTO orders(venue,ticker,event,title,side,quantity,price,cost,fee,
                    created_at,status,probability) VALUES(?,?,?,?,?,?,?,?,?,?,'open',?)""",
                    (
                        m["venue"],
                        m["ticker"],
                        m["event"],
                        m["title"],
                        order["side"],
                        order["quantity"],
                        order["price"],
                        order["cost"],
                        order["fee"],
                        now,
                        prediction,
                    ),
                )

    def drain(self, now, evidence_at, limit=None):
        errors = []
        count = 0
        while limit is None or count < limit:
            job = self.s.claim(now)
            if job is None:
                break
            count += 1
            try:
                event = json.loads(job["market"])["event"]
                self.decide(job, now, evidence_at(event, now))
            except Exception as exc:
                # Do not persist third-party error bodies or credentials.
                msg = f"{job['ticker']}: {type(exc).__name__}"
                self.s.failure(job, now, msg)
                if not self.live:
                    raise
                errors.append(msg)
        return errors

    def poll(self, limit=3, evidence_at=lambda event, t: []):
        """One bounded discovery page and a budgeted number of research tasks."""
        now = int(time.time())
        venue = self.s.get("mode")
        errors = []
        try:
            batch, cursor = markets.discover(venue, self.s.get("checkpoint", {}), now)
            with self.s.db:
                for m in batch:
                    if m["created_at"] <= now and m["closes_at"] > now:
                        self.s.enqueue(m, now)
                self.s.put("checkpoint", cursor)
        except Exception as exc:
            errors.append(f"Discovery: {type(exc).__name__}")
        due = self.s.db.execute("""SELECT j.market FROM orders o JOIN jobs j USING(ticker)
                        WHERE o.status='open'
                        ORDER BY json_extract(j.market,'$.as_of'),o.id LIMIT 10""").fetchall()
        for row in due:
            try:
                m = markets.refresh(json.loads(row[0]), now)
                with self.s.db:
                    self.s.db.execute(
                        "UPDATE jobs SET market=? WHERE ticker=?", (encode(m), m["ticker"])
                    )
                    if m["status"] == "settled" and m["outcome"] in (0, 1):
                        self.s.settle(m["ticker"], m["outcome"], now)
            except Exception as exc:
                errors.append(f"Settlement: {type(exc).__name__}")
        errors.extend(self.drain(now, evidence_at, limit))
        with self.s.db:
            self.s.put("now", int(time.time()))
            self.s.put("last_error", " · ".join(errors) or None)
