# EventLab

A local research desk for prediction markets. Discover contracts, compare strategies on the same historical data, and record forecasts before outcomes are known. All trades are simulated. Exchange access is read-only.

![EventLab architecture showing the live desk, historical replays and forward tests feeding local paper ledgers, SQLite and the dashboard](docs/images/architecture.png)

## Run locally

Use Python 3.12, [uv](https://docs.astral.sh/uv/) and [Git LFS](https://git-lfs.com/) on macOS or Linux. From the repository root run

```sh
git lfs pull
uv sync --locked
uv run python -m eventlab
```

Open [Backtests](http://127.0.0.1:8765/#backtests). Choose **production**, **wider_edge** and **Offline baseline**, then click **Start backtest**. The included 20 synthetic markets require no API key.

## Use real observations

- **Backtest** collects Kalshi NYC high-temperature history, reuses cached days and compares two strategies on frozen quotes. The baseline uses earlier prices. Replay makes no model calls.
- **Forward test** records model forecasts before settlement. It requires explicit opt-in and may incur API charges.

Keep `.env`, keys, generated data and ledgers local. See the [guide](docs/guide.md) for configuration, assumptions and checks. Edit the [production baseline](strategies/production/config.json) or add a [strategy override](strategies/wider_edge/config.json).
