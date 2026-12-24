"""Forward-only, independent forecasts. The model never receives a venue record."""

from __future__ import annotations

import hashlib
import json
import time
from datetime import date, datetime
from pathlib import Path
from statistics import NormalDist
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, model_validator

from .dataset import Dataset, Record, Timestamp
from .reasoning import ReasoningPipeline, ScreeningDecision, _parsed
from .variants import Variant, restore_variant

NY = ZoneInfo("America/New_York")


class Research(BaseModel):
    background: str
    missing_information: list[str]


class Factors(BaseModel):
    summary: str
    drivers: list[str]
    uncertainties: list[str]


class Distribution(BaseModel):
    mean_f: float = Field(ge=-60, le=140)
    sd_f: float = Field(ge=0.5, le=60)
    rationale: str

    def mass(self, lower: int | None, upper: int | None) -> float:
        """Integrate over integer Fahrenheit observations with inclusive bounds."""
        if (
            lower is None
            and upper is None
            or (lower is not None and upper is not None and lower > upper)
        ):
            raise ValueError("invalid interval")
        normal = NormalDist(self.mean_f, self.sd_f)
        left = 0.0 if lower is None else normal.cdf(lower - 0.5)
        right = 1.0 if upper is None else normal.cdf(upper + 0.5)
        return round(right - left, 10)


class Forecast(Record):
    available_at: Timestamp
    question: str
    screen: ScreeningDecision
    stages: dict[str, str]
    research: Research | None = None
    factors: Factors | None = None
    distribution: Distribution | None = None

    @model_validator(mode="after")
    def complete(self):
        outputs = (self.research, self.factors, self.distribution)
        if any((x is not None) != (self.screen.action == "research") for x in outputs):
            raise ValueError("inconsistent forecast stages")
        return self


def forecast(client, variant: Variant, day: date, cache: dict, progress=None) -> Forecast:
    """Share identical stage results within this one capture only."""
    if day <= datetime.now(NY).date():
        raise ValueError("only future calendar days can be forecast")
    question = (
        f"What will the daily maximum air temperature be at Central Park, New York City, "
        f"on {day.isoformat()} local time, rounded to whole degrees Fahrenheit? "
        "The task is to forecast a distribution from a seasonal prior, even without "
        "any observations, weather reports or live data. A broad prior is useful now."
    )
    models = {}
    config = variant.config

    def ask(stage, schema, **payload):
        if progress:
            progress(variant.name, 10 + 17 * len(models), stage.capitalize())
        model = config["models"][stage]
        params = dict(
            model=model,
            instructions=variant.prompts[stage],
            input=json.dumps(dict(question=question, **payload)),
            tools=[],
            store=False,
            max_output_tokens=1800,
            reasoning={"effort": config["reasoning_effort"]},
        )
        key = (stage, json.dumps(params, sort_keys=True))
        if key not in cache:
            response = client.responses.parse(**params, text_format=schema)
            cache[key] = (_parsed(response, schema), getattr(response, "model", None) or model)
        output, models[stage] = cache[key]
        return output

    screen = ask("screening", ScreeningDecision)
    research = factors = distribution = None
    if screen.action == "research":
        research = ask("research", Research)
        factors = ask("feature", Factors, research=research.model_dump())
        distribution = ask("probability", Distribution, features=factors.model_dump())
    if day <= datetime.now(NY).date():
        raise ValueError("forecast crossed the start of the target date")
    return Forecast(
        available_at=int(time.time()),
        question=question,
        screen=screen,
        stages=models,
        research=research,
        factors=factors,
        distribution=distribution,
    )


def inputs_id(data: Dataset) -> str:
    # Attaching a later settlement is allowed. Changing any input requires a new capture.
    return hashlib.sha256(data.model_dump_json(exclude={"settlements"}).encode()).hexdigest()


class ForecastSet(Record):
    inputs: str
    snapshot: dict
    forecast: Forecast
    bounds: dict[str, list[int | None]]

    @property
    def id(self):
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()[:20]

    def describe(self, data):
        return dict(
            id=self.id,
            variant=self.snapshot["name"],
            fingerprint=self.snapshot["fingerprint"],
            dataset=data.label,
            count=len(self.bounds) if self.forecast.distribution else 0,
        )

    def compatible(self, variant):
        # Only local screening rules and order policy can change after inference.
        saved = restore_variant(self.snapshot)
        return saved.prompts == variant.prompts and all(
            saved.config[k] == variant.config[k] for k in ("models", "reasoning_effort")
        )

    def validate_for(self, data, variant):
        if self.inputs != inputs_id(data) or not self.compatible(variant):
            raise ValueError("recording does not match dataset or resolved strategy")
        if set(self.bounds) != {m.ticker for m in data.snapshots}:
            raise ValueError("recording is missing market bounds")
        if any(self.forecast.available_at > m.as_of for m in data.snapshots):
            raise ValueError("forecast was not available at the time of the quote")


class RecordedPipeline(ReasoningPipeline):
    """Only the local adapter can see both market terms and the independent forecast."""

    def __init__(self, recording: ForecastSet, variant: Variant):
        super().__init__("offline", True, screening=variant.config["screening"])
        self.recording = recording

    def screen(self, market, now):
        rule = super().screen(market, now)
        if rule["action"] != "research":
            return rule
        f = self.recording.forecast
        if f.available_at > now:
            raise ValueError("future forecast")
        screen = f.screen.model_dump()
        if screen["action"] == "defer" and now >= f.available_at + max(60, screen["delay_seconds"]):
            return dict(action="skip", reason="Deferred forecast needs a new recording")
        return dict(**screen, model=f.stages["screening"])

    def research(self, market, evidence, now):
        f = self.recording.forecast
        if f.available_at > now or not f.distribution:
            raise ValueError("no eligible forecast")
        return dict(
            event=market["event"],
            as_of=now,
            available_at=f.available_at,
            question=f.question,
            stage_models=dict(f.stages),
            intrinsic_research=f.research.model_dump(),
            **f.factors.model_dump(),
            distribution=f.distribution.model_dump(),
            rationale=f.distribution.rationale,
            bounds_f=self.recording.bounds[market["ticker"]],
            evidence=[],
            citations=[],
        )

    def predict(self, market, features, now):
        if features["as_of"] != now or features["event"] != market["event"]:
            raise ValueError("stale features")
        return self.recording.forecast.distribution.mass(*self.recording.bounds[market["ticker"]])


def recording_path(archive: Path) -> Path:
    return archive.with_name(archive.name + ".forecasts.json")


def read_sets(archive, data):
    if not archive or not recording_path(archive).exists():
        return {}
    rows = json.loads(recording_path(archive).read_bytes())
    result = {}
    for row in rows:
        item = ForecastSet.model_validate(row)
        item.validate_for(data, restore_variant(item.snapshot))
        result[item.id] = item
    return result


def record(archive: Path, day: date, variants: list[Variant], client):
    """One bounded experiment, with fresh quotes captured after all model stages."""
    companion = recording_path(archive)
    if archive.exists() or companion.exists():
        raise FileExistsError("use a new path for each capture")
    archive.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data, sets = capture_forward(day, variants, client)
    with companion.open("x") as out:
        json.dump([item.model_dump() for item in sets], out)
    with archive.open("x") as out:
        out.write(data.model_dump_json(indent=2))
    return [item.describe(data) for item in sets]


def capture_forward(day: date, variants: list[Variant], client, progress=None):
    """Produce all arms and a shared quote after the last model response."""
    from .weather import capture

    if day <= datetime.now(NY).date():
        raise ValueError("recordings require a future day")
    # Confirm a market exists before spending tokens. No exchange data enters forecast().
    capture(day)
    cache = {}
    results = []
    for v in variants:
        results.append((v, forecast(client, v, day, cache, progress)))
        if progress:
            progress(v.name, 78, "Waiting for shared quotes")
    data, bounds = capture(day)
    if day <= datetime.now(NY).date():
        raise ValueError("capture crossed the start of the target date")
    sets = []
    for variant, result in results:
        item = ForecastSet(
            inputs=inputs_id(data),
            snapshot=variant.snapshot(),
            forecast=result,
            bounds={k: list(v) for k, v in bounds.items()},
        )
        item.validate_for(data, variant)
        sets.append(item)
    return data, sets
