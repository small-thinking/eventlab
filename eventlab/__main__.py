"""Run from repository root with uv run python -m eventlab."""

import argparse
import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv

from .dataset import Dataset, sample
from .intrinsic import NY, record
from .service import Desk
from .variants import PROMPT_NAMES, create_variant, load_variant


def forward_client():
    from openai import OpenAI

    return OpenAI(base_url="https://api.openai.com/v1", timeout=90, max_retries=0)


def main():
    parser = argparse.ArgumentParser(description="EventLab · paper trading only")
    parser.add_argument(
        "action",
        choices=[
            "serve",
            "step",
            "backtest",
            "sample",
            "schema",
            "check-kalshi",
            "new-variant",
            "record",
        ],
        nargs="?",
        default="serve",
    )
    parser.add_argument(
        "--enable-forward",
        action="store_true",
        help="Allow explicitly confirmed paid future captures from the local dashboard",
    )
    parser.add_argument(
        "--settle-interval",
        type=int,
        default=0,
        help="Seconds between read-only checks for completed forward dates (0 = manual)",
    )
    parser.add_argument("--mode", choices=["sample", "kalshi", "polymarket_us"], default="sample")
    parser.add_argument("--backend", choices=["offline", "openai", "intrinsic"], default="offline")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--interval", type=int, default=0, help="Seconds between polling cycles; zero is manual"
    )
    parser.add_argument(
        "--batch", type=int, default=3, choices=range(1, 11), help="Max research jobs per cycle"
    )
    parser.add_argument("--archive", type=Path, help="Custom replay dataset JSON")
    parser.add_argument(
        "--evidence", type=Path, help="Independent event signals in JSONL for a live desk"
    )
    parser.add_argument("--data-dir", type=Path, default=Path(".local"))
    parser.add_argument(
        "--dataset-dir",
        type=Path,
        help="Shared local historical library (defaults to <data-dir>/datasets)",
    )
    parser.add_argument("--name", default="Experiment")
    parser.add_argument("--variant", default="production")
    parser.add_argument(
        "--compare", help="Optional second version for the same paid forward capture"
    )
    parser.add_argument(
        "--date", type=date.fromisoformat, help="Target day in NYC, defaults to tomorrow"
    )
    parser.add_argument(
        "--stage", choices=PROMPT_NAMES, help="Single prompt to copy when creating a version"
    )
    parser.add_argument("--forecast-set", help="Replay an existing forecast set by ID")
    parser.add_argument("--estimator", choices=["mean", "shrink"])
    parser.add_argument("--min-edge", type=float)
    parser.add_argument(
        "--cutoff",
        type=int,
        help="Last permitted decision timestamp (Unix seconds), scoring can use later labels",
    )
    args = parser.parse_args()
    if args.action == "sample":
        print(sample().model_dump_json(indent=2))
        return
    if args.action == "schema":
        print(json.dumps(Dataset.model_json_schema(), indent=2))
        return
    if args.settle_interval and (args.action != "serve" or args.settle_interval < 300):
        parser.error("--settle-interval requires serve and at least 300 seconds")
    if args.interval and args.interval < 10:
        parser.error("set an interval of at least 10 seconds")
    if args.min_edge is not None and not 0 <= args.min_edge <= 1:
        parser.error("min-edge must be between 0 and 1")
    os.umask(0o077)
    if args.action == "new-variant":
        print(create_variant(args.variant, args.stage))
        return
    if args.action == "check-kalshi":
        from .kalshi_auth import check_access

        load_dotenv(".env", interpolate=False)
        print(json.dumps(check_access()))
        return
    if args.action == "record":
        from openai import APIError

        if args.archive is None or args.archive.suffix.lower() != ".json":
            parser.error(
                "record needs an unused --archive path ending in .json, under .local/ or data/"
            )
        project = Path(__file__).resolve().parents[1]
        target = args.archive.resolve()
        if target.is_relative_to(project) and not any(
            target.is_relative_to(project / folder) for folder in (".local", "data")
        ):
            parser.error("save captures inside ignored .local/ or data/ directories")
        if args.mode != "kalshi" or args.backend == "openai":
            parser.error("record needs --mode kalshi, using intrinsic forecasts only")
        variants = [load_variant(args.variant)]
        if args.compare and args.compare != args.variant:
            variants.append(load_variant(args.compare))
        day = args.date or (datetime.now(NY).date() + timedelta(days=1))
        load_dotenv(".env", interpolate=False)
        if not os.environ.get("OPENAI_API_KEY"):
            parser.error("Set OPENAI_API_KEY first")
        try:
            with forward_client() as client:
                print(json.dumps(record(args.archive, day, variants, client), indent=2))
        except APIError as exc:
            parser.error(f"Forecast request failed ({type(exc).__name__})")
        return
    if args.action == "backtest" and args.backend == "openai":
        parser.error("Replay never invokes current models. Use an offline archive.")
    if args.backend == "openai":
        if args.mode != "polymarket_us":
            parser.error("OpenAI requires --mode polymarket_us")
        load_dotenv(".env", interpolate=False)
        if not os.environ.get("OPENAI_API_KEY"):
            parser.error("Set OPENAI_API_KEY in your private .env first")
    if args.enable_forward:
        if args.action != "serve" or args.mode == "polymarket_us":
            parser.error("--enable-forward is for sample or Kalshi servers only")
        load_dotenv(".env", interpolate=False)
        if not os.environ.get("OPENAI_API_KEY"):
            parser.error("Set OPENAI_API_KEY before enabling paid captures")
    desk = Desk(
        args.data_dir,
        args.mode,
        args.backend,
        args.archive,
        args.evidence,
        args.batch,
        forward_client=forward_client if args.enable_forward else None,
        dataset_dir=args.dataset_dir,
    )
    try:
        if args.action == "serve":
            import uvicorn

            from .web import create_app

            uvicorn.run(
                create_app(desk, args.interval, args.settle_interval),
                host="127.0.0.1",
                port=args.port,
                proxy_headers=False,
            )
        elif args.action == "step":
            desk.step()
            state = desk.state()
            print(
                json.dumps(
                    dict(
                        portfolio=state["portfolio"],
                        queue=len(state["queue"]),
                        error=state["last_error"],
                    )
                )
            )
            if state["last_error"]:
                raise SystemExit(1)
        else:
            desk.experiment(
                args.name,
                args.min_edge,
                args.estimator,
                args.cutoff,
                args.variant,
                args.forecast_set,
            )
            print(
                json.dumps(
                    {
                        k: v
                        for k, v in desk.s.runs()[0].items()
                        if k not in ("decisions", "curve", "orders", "snapshot")
                    },
                    indent=2,
                )
            )
    finally:
        desk.close()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, FileExistsError, RuntimeError) as exc:
        raise SystemExit(str(exc)) from None
