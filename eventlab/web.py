from contextlib import asynccontextmanager
from datetime import date as Day
from datetime import datetime
from pathlib import Path
from threading import Event, Thread
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .intrinsic import NY
from .jobs import TaskError
from .service import Desk

STATIC = Path(__file__).parent / "static"


class Variant(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    cutoff: int | None = Field(None, gt=0)
    variant: str = Field("production", pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
    forecast_set: str | None = Field(None, pattern="^[a-f0-9]{20}$")
    estimator: Literal["mean", "shrink"] | None = None
    min_edge: float | None = Field(None, ge=0, le=1)


Strategy = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")]


class Experiment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(default="", max_length=80)


class Batch(Experiment):
    source_id: str = Field("default", pattern=r"^(default|[a-f0-9]{32})$")
    variants: list[Strategy] = Field(max_length=24)
    cutoff: int | None = Field(None, gt=0)
    estimator: Literal["mean", "shrink"] | None = None
    min_edge: float | None = Field(None, ge=0, le=1)


class Forward(Experiment):
    date: Day
    variants: list[Strategy] = Field(min_length=1, max_length=5)
    confirm_cost: StrictBool


def create_app(desk: Desk, interval=0, settle_interval=0):
    stop = Event()

    def worker():
        while not stop.is_set():
            try:
                desk.update(desk.step)
            except BlockingIOError:
                pass
            except Exception as exc:
                with desk.guard, desk.s.db:
                    desk.s.put("last_error", f"Worker: {type(exc).__name__}")
            stop.wait(interval)

    def settlement_worker():
        # Only check past NYC dates. Never start or repeat any inference here.
        while not stop.is_set():
            today = datetime.now(NY).date().isoformat()
            for study in desk.lab.history():
                if stop.is_set():
                    return
                if study["date"] >= today or study["status"] == "settled":
                    continue
                try:
                    batch = desk.lab.settle(study["id"])
                except (TaskError, BlockingIOError):
                    continue
                while any(
                    j["batch_id"] == batch["batch_id"] and j["status"] in {"running", "queued"}
                    for j in desk.lab.jobs.list()
                ):
                    if stop.wait(1):
                        return
            stop.wait(settle_interval)

    @asynccontextmanager
    async def lifespan(app):
        threads = [
            Thread(target=fn, daemon=True)
            for seconds, fn in ((interval, worker), (settle_interval, settlement_worker))
            if seconds
        ]
        for thread in threads:
            thread.start()
        try:
            yield
        finally:
            stop.set()
            for thread in threads:
                thread.join()

    app = FastAPI(title="EventLab", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"]
    )

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        if request.method == "POST":
            if (
                request.headers.get("origin", str(request.base_url).rstrip("/"))
                != str(request.base_url).rstrip("/")
                or request.headers.get("content-type", "").split(";")[0] != "application/json"
            ):
                return JSONResponse({"detail": "Local JSON requests only"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def home():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/state")
    def state():
        # SELECTs are safe alongside the single write worker.
        return dict(desk.state(), settle_interval=settle_interval)

    def execute(fn):
        try:
            return dict(desk.update(fn), settle_interval=settle_interval)
        except BlockingIOError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                422, "Check the variant, archive, recording and policy settings"
            ) from exc
        except Exception as exc:
            raise HTTPException(500, f"Operation failed ({type(exc).__name__})") from exc

    @app.post("/api/step")
    def step():
        return execute(desk.step)

    @app.post("/api/backtests")
    def backtest(body: Variant):
        if body.cutoff is not None and body.cutoff < min(m.as_of for m in desk.data.snapshots):
            raise HTTPException(422, "The cutoff predates the first market snapshot")
        return execute(lambda: desk.experiment(**body.model_dump()))

    def submit(fn, **options):
        try:
            return fn(**options)
        except BlockingIOError as exc:
            raise HTTPException(409, str(exc)) from exc
        except TaskError as exc:
            raise HTTPException(422, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, "Check your strategy names and configuration.") from exc

    @app.get("/api/jobs")
    def jobs():
        return {"jobs": desk.lab.jobs.list()}

    @app.post("/api/backtests/batch", status_code=202)
    def batch(body: Batch):
        return submit(desk.lab.backtest, **body.model_dump())

    @app.post("/api/forward", status_code=202)
    def forward(body: Forward):
        return submit(desk.lab.forward, **body.model_dump())

    @app.post("/api/forward/{identifier}/settle", status_code=202)
    def settle(identifier: str):
        return submit(desk.lab.settle, identifier=identifier)

    app.mount("/static", StaticFiles(directory=STATIC))
    return app
