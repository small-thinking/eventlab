from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event, Thread
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StringConstraints
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .service import Desk

STATIC = Path(__file__).parent / "static"


class Variant(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    cutoff: int | None = Field(None, gt=0)
    variant: str = Field("production", pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
    forecast_set: str | None = Field(None, pattern="^[a-f0-9]{20}$")
    estimator: Literal["mean", "shrink"] | None = None
    min_edge: float | None = Field(None, ge=0, le=1)


def create_app(desk: Desk, interval=0):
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

    @asynccontextmanager
    async def lifespan(app):
        if interval:
            thread = Thread(target=worker, daemon=True)
            thread.start()
        yield
        stop.set()
        if interval:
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
        return desk.state()

    def execute(fn):
        try:
            return desk.update(fn)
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

    app.mount("/static", StaticFiles(directory=STATIC))
    return app
