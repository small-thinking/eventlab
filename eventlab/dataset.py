"""Immutable input streams for sample sessions and point-in-time replay."""

import hashlib
import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Timestamp = Annotated[int, Field(gt=0)]
Price = Annotated[float, Field(gt=0, lt=1)]
Amount = Annotated[float, Field(ge=0)]
Venue = Literal["sample", "kalshi", "polymarket_us"]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_min_length=1, strict=True)


class Snapshot(Record):
    venue: Venue
    ticker: str
    event: str
    title: str
    category: str
    rules: str
    created_at: Timestamp
    opens_at: Timestamp
    closes_at: Timestamp
    as_of: Timestamp  # first observable time, including ingestion delay
    yes_ask: Price | None
    no_ask: Price | None
    yes_size: Amount | None
    no_size: Amount | None
    volume: Amount
    status: Literal["upcoming", "open", "paused"] = "open"

    @model_validator(mode="after")
    def chronological(self):
        if not self.created_at <= self.as_of < self.closes_at:
            raise ValueError("snapshot outside its market lifetime")
        if self.opens_at >= self.closes_at or (
            self.status == "open" and self.opens_at > self.as_of
        ):
            raise ValueError("invalid opening time")
        return self


class Evidence(Record):
    event: str
    source: str
    url: str
    text: str
    published_at: Timestamp
    available_at: Timestamp  # when this exact version became available
    signal: Annotated[float, Field(ge=0, le=1)]

    @model_validator(mode="after")
    def chronological(self):
        if self.published_at > self.available_at:
            raise ValueError("a source cannot be available before publication")
        return self


class Settlement(Record):
    ticker: str
    settled_at: Timestamp
    outcome: Literal[0, 1]


class Dataset(Record):
    name: str
    snapshots: list[Snapshot] = Field(min_length=1)
    evidence: list[Evidence]
    settlements: list[Settlement]

    @model_validator(mode="after")
    def consistent(self):
        if len({row.venue for row in self.snapshots}) != 1:
            raise ValueError("one venue per dataset")
        seen = set()
        events = {}
        latest = {}
        for row in self.snapshots:
            key = row.ticker, row.as_of
            if key in seen or events.setdefault(row.ticker, row.event) != row.event:
                raise ValueError("duplicate snapshot or inconsistent event key")
            seen.add(key)
            latest[row.ticker] = max(row.as_of, latest.get(row.ticker, 0))
        if len({item.ticker for item in self.settlements}) != len(self.settlements):
            raise ValueError("duplicate settlement")
        for item in self.settlements:
            if item.ticker not in latest or item.settled_at <= latest[item.ticker]:
                raise ValueError("settlement must follow all snapshots of a known market")
        return self

    @property
    def label(self):
        digest = hashlib.sha256(self.model_dump_json().encode()).hexdigest()[:12]
        return f"{self.name} / {digest}"

    def timeline(self):
        """Wake only when an observable input changes. The engine also wakes on timers."""
        return sorted(
            {x.as_of for x in self.snapshots}
            | {x.available_at for x in self.evidence}
            | {x.settled_at for x in self.settlements}
        )

    def evidence_at(self, event: str, now: int) -> list[dict]:
        # Revision replaces an old version only when that revision becomes visible.
        versions = {}
        for e in self.evidence:
            if e.event == event and e.published_at <= e.available_at <= now:
                if e.url not in versions or e.available_at > versions[e.url].available_at:
                    versions[e.url] = e
        return [e.model_dump() for e in versions.values()]


def load(path: Path) -> Dataset:
    return Dataset.model_validate(json.loads(path.read_bytes()))


HOUR = 3600
START = 1790812800  # 2026-10-01 00:00 UTC


def sample() -> Dataset:
    """Synthetic, entirely offline, with late evidence, wide spreads and deferred jobs."""
    rows, evidence, results = [], [], []
    # ticker, event title, initial ask, research signal, result, start hour, close hour
    cases = [
        ("NYC-72", "New York high above 72°F?", 0.46, 0.64, 1, 0, 3),
        ("OIL-80", "Will Brent close above $80?", 0.58, 0.43, 1, 1, 4),
        ("SEATTLE", "Rain in Seattle by noon?", 0.65, 0.72, 1, 2, 5),
        ("JOBS", "Payroll growth above 150k?", 0.43, 0.51, 0, 3, 8),
        ("DEN-60", "Denver high above 60°F?", 0.67, 0.47, 0, 4, 10),
        ("GOLD", "Gold higher at the close?", 0.52, 0.54, 1, 5, 9),
        ("WIND", "Boston wind above 20 mph?", 0.28, 0.49, 1, 5, 11),
        ("CPI", "Core CPI above 0.3%?", 0.38, 0.49, 0, 6, 13),
        ("RETAIL", "Retail sales up this month?", 0.55, 0.37, 0, 6, 15),
        ("CHI-50", "Chicago high above 50°F?", 0.75, 0.82, 0, 6, 12),
        ("ATL", "Rain in Atlanta by sunset?", 0.33, 0.56, 1, 7, 14),
        ("FED", "Rate cut at the next meeting?", 0.44, 0.56, 1, 7, 17),
        ("PMI", "Manufacturing PMI above 50?", 0.48, 0.51, 0, 8, 16),
        ("GAS", "Natural gas higher this week?", 0.35, 0.49, 0, 9, 18),
        ("DALLAS", "Dallas high above 85°F?", 0.61, 0.47, 0, 10, 19),
        ("SFO", "Fog at San Francisco airport?", 0.44, 0.46, 0, 10, 16),
        ("HOU", "Houston high above 80°F?", 0.71, 0.79, 1, 12, 18),
        ("BONDS", "10-year yield above 4%?", 0.55, 0.39, 1, 12, 20),
        ("SOLAR", "Solar generation above 5 GW?", 0.43, 0.68, 1, 0, 13),
        ("GDP", "GDP growth above 2%?", 0.45, 0.68, 1, 0, 176),
    ]
    for i, (ticker, title, ask, signal, outcome, start, end) in enumerate(cases):
        t = START + start * HOUR
        close = START + end * HOUR
        event = "EX-" + ticker
        category = (
            "Weather"
            if ticker
            in {"NYC-72", "SEATTLE", "DEN-60", "WIND", "CHI-50", "ATL", "DALLAS", "SFO", "HOU"}
            else "Commodities"
            if ticker in {"OIL-80", "GOLD", "GAS", "SOLAR"}
            else "Economics"
        )
        row = Snapshot(
            venue="sample",
            ticker=ticker,
            event=event,
            title=title,
            category=category,
            rules="Synthetic binary contract. Pays $1 when the sample resolves YES.",
            created_at=t,
            opens_at=t,
            closes_at=close,
            as_of=t,
            yes_ask=ask,
            no_ask=round(1.02 - ask, 2),
            yes_size=100,
            no_size=80,
            volume=24 if ticker == "SOLAR" else 850 + 230 * i,
        )
        rows.append(row)
        if ticker == "GDP":
            rows.append(row.model_copy(update={"as_of": t + 8 * HOUR}))
        for source, delta in [("Forecast desk", 0.02), ("Reference series", -0.02)]:
            evidence.append(
                Evidence(
                    event=event,
                    source=source,
                    url=f"https://example.org/{i}/{delta}",
                    text=f"Synthetic estimate: {signal + delta:.2f}",
                    published_at=t - 900,
                    available_at=t - 60,
                    signal=round(signal + delta, 2),
                )
            )
        results.append(Settlement(ticker=ticker, settled_at=close + 60, outcome=outcome))
    return Dataset(name="October sample", snapshots=rows, evidence=evidence, settlements=results)
