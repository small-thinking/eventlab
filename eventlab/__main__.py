"""Run from repository root with uv run python -m eventlab."""

import argparse
import json
import os
from pathlib import Path

from dotenv import load_dotenv

from .dataset import Dataset, sample
from .service import Desk


def main():
    parser = argparse.ArgumentParser(description="EventLab · paper trading only")
    parser.add_argument(
        "action",
        choices=["serve", "step", "backtest", "sample", "schema"],
        nargs="?",
        default="serve",
    )
    parser.add_argument("--mode", choices=["sample", "kalshi", "polymarket_us"], default="sample")
    parser.add_argument("--backend", choices=["offline", "openai"], default="offline")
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
    parser.add_argument("--name", default="Experiment")
    parser.add_argument("--estimator", choices=["mean", "shrink"], default="mean")
    parser.add_argument("--min-edge", type=float, default=0.05)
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
    if args.interval and args.interval < 10:
        parser.error("set an interval of at least 10 seconds")
    if not 0 <= args.min_edge <= 1:
        parser.error("min-edge must be between 0 and 1")
    os.umask(0o077)
    if args.action == "backtest" and args.backend == "openai":
        parser.error("Replay never invokes current models. Use an offline archive.")
    if args.backend == "openai":
        if args.mode != "polymarket_us":
            parser.error("OpenAI requires --mode polymarket_us")
        load_dotenv(".env", interpolate=False)
        if not os.environ.get("OPENAI_API_KEY"):
            parser.error("Set OPENAI_API_KEY in your private .env first")
    desk = Desk(args.data_dir, args.mode, args.backend, args.archive, args.evidence, args.batch)
    try:
        if args.action == "serve":
            import uvicorn

            from .web import create_app

            uvicorn.run(
                create_app(desk, args.interval),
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
            desk.experiment(args.name, args.min_edge, args.estimator, args.cutoff)
            print(
                json.dumps(
                    {
                        k: v
                        for k, v in desk.s.runs()[0].items()
                        if k not in ("decisions", "curve", "orders")
                    },
                    indent=2,
                )
            )
    finally:
        desk.close()


if __name__ == "__main__":
    main()
