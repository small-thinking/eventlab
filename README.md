# EventLab

A local prediction-market research desk. Discover binary markets, schedule research, inspect evidence and simulate positions. Compare decision policies on the same point-in-time data. Exchange access is read-only. No real orders, transfers or account balances are supported.

## Run the sample

Use Python 3.12 and [uv](https://docs.astral.sh/uv/) on macOS or Linux. From the repository root run

```sh
uv sync --locked
uv run python -m eventlab
```

Open [the desk](http://127.0.0.1:8765/) or [Backtests](http://127.0.0.1:8765/#backtests). The synthetic desk starts six hours into a fixed October 2026 example with $1,000 in simulated capital. Advance cycle processes pending work and moves the clock forward one hour. A new process resumes the same local state. Use a new `--data-dir` to start a fresh desk. No account, network access after setup or model key is required.

The default experiment pair uses the same dataset, costs and minimum edge. The baseline averages the available signals. Shrinkage moves that estimate halfway toward 50%. Try keeping the model constant and changing just the minimum net edge. A value of 0.05 means five cents per $1 binary contract. The dashboard displays the code fingerprint, dataset fingerprint, realized P&L, win rate, equity path, Brier scores and changes in filled trades. Smaller Brier scores mean lower mean squared probability error. Scores use resolved forecasts with both sides quoted. Repeated forecasts of one contract each count. Synthetic returns do not measure live performance.

## Public markets

Run these separately from the sample. The desk binds only to loopback. A manual cycle reads one discovery page and processes up to the specified number of due jobs.

```sh
uv run python -m eventlab serve --mode polymarket_us --port 8766 --batch 2
uv run python -m eventlab serve --mode kalshi --port 8767 --batch 2
```

Use the venue only with appropriate permissions. [Kalshi's developer agreement](https://assets.kalshi.com/Kalshi-Developer-Agreement.pdf) covers member use for their own trading and restricts third-party sharing. Kalshi data stays local, and the OpenAI backend rejects that venue. Review [Polymarket US access](https://docs.polymarket.us/api-reference/authentication) and applicable permissions before sending public US market questions, settlement criteria or user-provided evidence to an external model.

- Add `--interval 60` for repeated polling. The default is manual. For a one-shot worker use `step` instead of `serve`. The server owns its desk exclusively, so stop it before using a separate command against the same desk.
- The [Kalshi reader](https://docs.kalshi.com/api-reference/market/get-markets) starts with the last seven days of new listings, excludes multivariate markets and follows overlapping creation windows with cursors. The [US reader](https://docs.polymarket.us/api-reference/markets/get-markets) pages through active markets with offset overlap and returns to the first page. Changing pagination may miss short-lived contracts. No guarantee of full venue coverage. A missing US event identifier falls back to the market slug.
- The public offline desk abstains without eligible evidence. To supply independent data, use `--evidence data/signals.jsonl` with one Evidence record per line, matching the event identifier in the queue JSON. The file is read each cycle. No API keys are used for discovery.
- To enable paid research, create a local `.env` from `.env.example` if missing, set permissions to 600, and enter the OpenAI key locally. Environment variables take precedence. Use `uv run python -m eventlab serve --mode polymarket_us --backend openai --batch 1 --port 8768`. Each qualifying research job can invoke screening, one web search request, extraction and probability estimation. Automatic polling can incur ongoing charges. No web results with unverified publication dates are accepted in historical replay.
- Never commit personal evidence, keys or live databases. Use the ignored `data/` and `.local/` directories. The web app has no remote-user authentication. Do not expose it to the network.

## Routing models

Set `OPENAI_MODEL` for the whole pipeline. Empty or missing overrides inherit it. Restart the server after editing the private `.env`. Each Decision lens shows which model stages ran. Rules can skip or delay work before calling a model.

| Override | Stage |
| --- | --- |
| `OPENAI_SCREENING_MODEL` | Skip, defer or research |
| `OPENAI_RESEARCH_MODEL` | Web search with citations |
| `OPENAI_FEATURE_MODEL` | Extract structured features |
| `OPENAI_PROBABILITY_MODEL` | Estimate YES probability |

All four default to `gpt-6-luna`. Order sizing, price limits and paper execution stay deterministic. Historical replay ignores the online model configuration.

## Point-in-time experiments

The dashboard can load a custom replay archive via `--archive`. It defaults to synthetic inputs even when viewing a public desk. Existing run results remain in the same desk database. Sample, each venue and each backend have separate SQLite files.

```sh
mkdir -p data
uv run python -m eventlab sample > data/example.json
uv run python -m eventlab schema > data/schema.json
uv run python -m eventlab backtest --archive data/example.json --name A --min-edge 0.05 --cutoff 1790834400
uv run python -m eventlab backtest --archive data/example.json --name B --min-edge 0.05 --estimator shrink --cutoff 1790834400
uv run python -m eventlab serve --archive data/example.json
```

The cutoff above is October 1, 2026 at 06:00 UTC. All times are integer Unix seconds, all probabilities and prices are fractions. Each archive has a name and three arrays.

| Stream | Visibility and requirements |
| --- | --- |
| snapshots | A ticker's observed state at `as_of`, including the question, rules, then-known scheduled close, current volume, ask and executable depth on each side. Use null for missing quotes or depth. Include only what was observable then. |
| evidence | Event, source, URL, text, publication time, exact version availability time, and a precomputed independent probability signal. A revision replaces a URL only at its own availability time. The sample uses fictional sources. |
| settlements | Binary result and the time it actually became known. Labels are applied separately to positions and evaluation. |

No network calls or present-day LLMs run during replay. The simulator advances chronologically, delivering only eligible revisions and market states at each decision. An optional global cutoff freezes every decision after the selected time. Later labels can still settle existing positions. This also lets you test an October decision against a November result. No archive provider is bundled. Today's edited articles, revised statistics or a modern model's retrospective predictions can contaminate even a correctly timestamped file. Supply independently archived versions or forward-recorded signals. Comparing historical variants tests the offline path. Evaluate changes to live web research or prompts prospectively.

## How it works

- `markets.py` normalizes read-only listing, book and settlement requests. Each discovery page and its checkpoint commit together. `store.py` persists the queue, decisions, fills, labels and runs. A deferred task waits until its scheduled time. A skipped task stays terminal. A changed quote or replay evidence can wake an unfilled completed task. Failed live work has bounded retries. Restarting recovers interrupted tasks.
- `reasoning.py` defines screening, pluggable evidence sources and structured probability outputs. Low volume is skipped and events more than seven days away are deferred hourly. Other jobs are eligible for research. The OpenAI path uses Responses with structured outputs and a hosted web search. Inspect the JSON in Decision lens. Model output cannot submit exchange orders.
- `engine.py` is shared by live paper sessions and replay. It compares YES and NO probabilities against executable asks plus a flat illustrative $0.01 per share, sizes to displayed depth, cash and a $25 per-market budget and rejects quotes older than five minutes. It allows one immediate paper entry per ticker, held to binary settlement. This omits queue priority, venue-specific fees, cancellations, slippage beyond top-of-book, partial exits and portfolio correlation. Open positions are carried at cost. Only realized gains affect equity. The worker rechecks up to ten open positions each cycle.
- `dataset.py` validates archives. `replay.py` supplies the simulated clock and scores isolated runs. `service.py` coordinates the single-process worker and experiment store. `web.py` serves the frontend and the JSON endpoints `GET /api/state`, `POST /api/step` and `POST /api/backtests`.

## Checks and delivery record

```sh
uv run pytest
uv run ruff check
uv run ruff format --check
```

The initial MVP was checked with offline integration tests, a real public Polymarket US listing and order book, and local Chrome dashboard interactions. Kalshi and OpenAI responses were mocked. No production credentials or funds were used. Next validation is a single opt-in OpenAI cycle and a permitted Kalshi read. A forward archive and venue-specific execution models would improve later experiments.

### Stage routing validation

Four stage-specific overrides and per-decision model tracking are implemented. A follow-up check passed 30 automated tests, lint and formatting. A public Kalshi listing and quote refresh succeeded. On a single Polymarket US question, GPT-6 Luna first skipped the ambiguous title alone. With public settlement criteria included, it completed all four stages and produced three distinct source URLs. The paper strategy abstained. This checks integration only. No authenticated exchange operations or real trades were attempted.
