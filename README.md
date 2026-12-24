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

## Experiment dashboard

Open **Backtests** to select an archive, an optional run name and the challenger strategies. Production runs once per batch with its saved settings. If you supply a manual edge or estimator, it applies only to the challengers. The decision cutoff applies to everyone. Leave the name blank to generate one. Expand the strategy inspector to see the resolved fields and the Markdown file used by each stage.

Each replay has an isolated paper ledger. Up to three replay jobs run concurrently. Progress follows the processing stage and fraction of archive timestamps consumed. A difficult timestamp may take longer than others. Job and report history stays in the desk's SQLite database. A restart marks unfinished jobs as interrupted and never silently reissues model calls.

**Forward tests** shows prospects separately from replays. A new study starts immediately for a future New York calendar date with eligible NYC high markets. Choose one to five challengers alongside production. A server opt-in and a per-study confirmation are both required for paid calls. Each strategy can use up to four requests, with identical stages shared within the study. Only the independently authored weather question and model outputs reach OpenAI. No real exchange orders are supported.

```sh
uv run python -m eventlab serve --enable-forward --settle-interval 3600 --data-dir .local/lab --port 8770
```

The optional settlement interval is in seconds, with a minimum of 300. While this server is running it checks studies whose target day has ended in New York. Omit it for manual checks. A check reads public results only. It scores frozen orders and decisions even after a code or prompt change. Earlier reports remain in the database. A new in-app study is also available in the Backtests archive selector on that same desk. Closing the server stops background checks. No system scheduler is installed.

Forward testing limits hindsight by recording inputs and decisions before the outcome. A model's own knowledge, a poor proxy for a venue rule, selection effects, correlated outcomes or tuning on earlier studies can still bias performance estimates. Six bands for one temperature observation represent one underlying event.

### Strategy configuration

Every strategy directory has one `config.json`. The production configuration is complete. A variant supplies a partial object. Objects merge recursively, new keys survive at any level, and each array or scalar replaces its previous value. Required execution fields still have type and range checks. Extension fields are visible and versioned. They affect behavior only when a component reads them.

For example, a variant can replace just the final prompt and add its own research tag.

```json
{
  "prompts": { "probability": "prompts/alternative.md" },
  "experiment": { "tag": "seasonal-prior" }
}
```

References resolve relative to the `config.json` that declares them. Here, create `prompts/alternative.md` inside the variant directory. Every other prompt comes from production. Unreferenced Markdown files do not override anything. Absolute paths, parent traversal and symbolic links are rejected. Existing pre-migration study snapshots keep their original fingerprints.

### What belongs in Git

| Track | Keep local |
| --- | --- |
| Source, tests, intentional synthetic fixtures, README | Credentials, private keys, account exports and local environment files |
| Strategy configs and referenced prompts with no secrets | Inputs and personal research in `data/`, `private/` or `.local/` |
| `.env.example` with blank secrets, `pyproject.toml`, `uv.lock` | Databases, forecast recordings, logs, caches, build output and backups |

Ignore rules match path names. They cannot identify every secret inside arbitrary JSON, Markdown or CSV files, and do not remove files already tracked. Keep capture pairs together inside an ignored directory. Before pushing, check `git status --short`, `git diff --cached --stat` and `git ls-files -ci --exclude-standard`.


## Kalshi and intrinsic forecasts

For an optional [authenticated access check](https://docs.kalshi.com/getting_started/api_keys), keep the private PEM outside the repository in a folder with mode 700. Set the file and `.env` to mode 600. Put the key ID and the absolute path to that file in `KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY_PATH`. Use a read-only key if available. The only signed operation is one GET to the fixed Kalshi account limits endpoint. The program never requests exchange balances or signs trades. The dashboard shows simulated money only.

```sh
uv run python -m eventlab check-kalshi
```

### Capture a forward A/B pair

Set `OPENAI_API_KEY` in the private environment. The following **record** command makes paid model requests. It targets tomorrow in New York unless you pass `--date YYYY-MM-DD`. Only a future day with open markets is accepted. Use a new filename per capture.

```sh
uv run python -m eventlab record --mode kalshi --archive .local/trial.json --compare cautious
uv run python -m eventlab serve --mode kalshi --backend intrinsic --archive .local/trial.json --port 8770
```

Open [Backtests](http://127.0.0.1:8770/#backtests). The first version also drives the paper desk. Each comparison has independent cash and trades. **Check settlements** queries Kalshi for finalized results, appends them at the time first observed, and adds new scored reports for the captured versions. Existing reports stay frozen. You can also run the same command with `step` in place of `serve` when the server is stopped. Default operation is manual. Loading, replaying and scoring these recordings make no model requests.

The first intrinsic adapter covers **KXHIGHNY** only. A locally authored Central Park daily high question serves as a proxy for NYC. Sol receives only that question and its own earlier outputs. It uses no tools or live weather reports. Screening, background research, structured features and probability estimation use the models in the selected strategy. Identical requests within a pair share their result. The last stage produces a normal prior in °F. Local code integrates it over each whole-degree contract interval and applies deterministic price, depth and risk rules. All versions see the same fresh quotes collected after inference. The exchange determines the actual payout. This is an integration example with correlated positions on one event and no portfolio-level event cap. Do not infer trading performance from a single capture.

### Change one setting or prompt

```sh
uv run python -m eventlab new-variant --variant my_trial --stage probability
# Edit strategies/my_trial/prompts/probability.md
uv run python -m eventlab record --mode kalshi --archive .local/next.json --compare my_trial
```

Omit `--stage` to create just an empty `config.json`. The [production strategy](strategies/production) supplies all four prompt files and the complete model, reasoning, screening and policy defaults. Each variant overrides individual prompt files or nested JSON keys. [cautious](strategies/cautious) changes only the distribution prompt. [wider_edge](strategies/wider_edge) changes only the entry threshold. Secrets stay out of strategy files and run history. Git tracks the editable inputs. Each run stores the resolved content, its fingerprint, any effective policy overrides, code and data fingerprints, and the recording ID when applicable.

```sh
uv run python -m eventlab backtest --archive .local/trial.json --variant wider_edge --name "10% threshold" --data-dir .local/experiments
```

Keep the adjacent `.forecasts.json` with its archive. A different local policy or rule may reuse existing inference. A changed prompt, model or reasoning setting needs matching forward outputs. Older captures can still be scored with their original snapshots after production changes. Offline signal-only runs never exercise prompts. No current model is asked to reconstruct what it knew on a historical date. Configure a decision cutoff in UTC to freeze entries and see the portfolio then, alongside the eventual results of those same positions.


## Public markets

Run these separately from the sample. The desk binds only to loopback. A manual cycle reads one discovery page and processes up to the specified number of due jobs.

```sh
uv run python -m eventlab serve --mode polymarket_us --port 8766 --batch 2
uv run python -m eventlab serve --mode kalshi --port 8767 --batch 2
```

Use the venue only with appropriate permissions. [Kalshi's developer agreement](https://assets.kalshi.com/Kalshi-Developer-Agreement.pdf) covers member use for their own trading and restricts third-party sharing. Kalshi data stays local, and the hosted web research backend rejects that venue. The separate intrinsic adapter matches independent forecasts locally. Review [Polymarket US access](https://docs.polymarket.us/api-reference/authentication) and applicable permissions before sending public US market questions, settlement criteria or user-provided evidence to an external model.

- Add `--interval 60` for repeated polling. The default is manual. For a one-shot worker use `step` instead of `serve`. The server owns its desk exclusively, so stop it before using a separate command against the same desk.
- The [Kalshi reader](https://docs.kalshi.com/api-reference/market/get-markets) starts with the last seven days of new listings, excludes multivariate markets and follows overlapping creation windows with cursors. The [US reader](https://docs.polymarket.us/api-reference/markets/get-markets) pages through active markets with offset overlap and returns to the first page. Changing pagination may miss short-lived contracts. No guarantee of full venue coverage. A missing US event identifier falls back to the market slug.
- The public offline desk abstains without eligible evidence. To supply independent data, use `--evidence data/signals.jsonl` with one Evidence record per line, matching the event identifier in the queue JSON. The file is read each cycle. No API keys are used for discovery.
- To enable paid research, create a local `.env` from `.env.example` if missing, set permissions to 600, and enter the OpenAI key locally. Environment variables take precedence. Use `uv run python -m eventlab serve --mode polymarket_us --backend openai --batch 1 --port 8768`. Each qualifying research job can invoke screening, one web search request, extraction and probability estimation. Automatic polling can incur ongoing charges. No web results with unverified publication dates are accepted in historical replay.
- Never commit personal evidence, keys or live databases. Use the ignored `data/` and `.local/` directories. The web app has no remote-user authentication. Do not expose it to the network.

## Routing models on the optional web research desk

Set `OPENAI_MODEL` for the whole pipeline. Empty or missing overrides inherit it. Restart the server after editing the private `.env`. Each Decision lens shows which model stages ran. Rules can skip or delay work before calling a model.

| Override | Stage |
| --- | --- |
| `OPENAI_SCREENING_MODEL` | Skip, defer or research |
| `OPENAI_RESEARCH_MODEL` | Web search with citations |
| `OPENAI_FEATURE_MODEL` | Extract structured features |
| `OPENAI_PROBABILITY_MODEL` | Estimate YES probability |

All four default to `gpt-6.2-sol`. Intrinsic runs resolve their own stage models from versioned strategy files. Order sizing, price limits and paper execution stay deterministic. Historical replay ignores the online model configuration.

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

No network calls or present-day LLMs run during replay. The simulator advances chronologically, delivering only eligible revisions and market states at each decision. An optional global cutoff freezes every decision after the selected time. Later labels can still settle existing positions. This also lets you test an October decision against a November result. The NYC adapter records forward data. Other historical series require imported archives. Today's edited articles, revised statistics or a modern model's retrospective predictions can contaminate even a correctly timestamped file. Supply independently archived versions or forward-recorded signals. Comparing historical variants tests the offline path. Evaluate changes to live web research or prompts prospectively.

## How it works

- `markets.py` normalizes read-only listing, book and settlement requests. Each discovery page and its checkpoint commit together. `store.py` persists the queue, decisions, fills, labels and runs. A deferred task waits until its scheduled time. A skipped task stays terminal. A changed quote or replay evidence can wake an unfilled completed task. Failed live work has bounded retries. Restarting recovers interrupted tasks.
- `reasoning.py` defines screening, pluggable evidence sources and structured probability outputs. Low volume is skipped and events more than seven days away are deferred hourly. Other jobs are eligible for research. The OpenAI path uses Responses with structured outputs and a hosted web search. Inspect the JSON in Decision lens. Model output cannot submit exchange orders.
- `engine.py` is shared by live paper sessions and replay. It compares YES and NO probabilities against executable asks plus a flat illustrative $0.01 per share, sizes to displayed depth, cash and a $25 per-market budget and rejects quotes older than five minutes. It allows one immediate paper entry per ticker, held to binary settlement. This omits queue priority, venue-specific fees, cancellations, slippage beyond top-of-book, partial exits and portfolio correlation. Open positions are carried at cost. Only realized gains affect equity. The worker rechecks up to ten open positions each cycle.
- `dataset.py` validates archives. `replay.py` supplies the simulated clock and scores isolated runs. `service.py` coordinates the single-process worker and experiment store. `web.py` serves the frontend and the JSON endpoints. Use `POST /api/backtests/batch`, `GET /api/jobs`, `POST /api/forward` and `POST /api/forward/{id}/settle` for asynchronous experiments. The synchronous single-run endpoint is still available.

## Checks and delivery record

```sh
uv run pytest
uv run ruff check
uv run ruff format --check
```

The initial MVP was checked with offline integration tests, a real public Polymarket US listing and order book, and local Chrome dashboard interactions. Kalshi and OpenAI responses were mocked. No production credentials or funds were used. Subsequent validations are recorded below.

### Stage routing validation

Four stage-specific overrides and per-decision model tracking are implemented. A follow-up check passed 30 automated tests, lint and formatting. A public Kalshi listing and quote refresh succeeded. On a single Polymarket US question, GPT-6 Luna first skipped the ambiguous title alone. With public settlement criteria included, it completed all four stages and produced three distinct source URLs. The paper strategy abstained. This checks integration only. No authenticated exchange operations or real trades were attempted.

### Kalshi forward replay and strategy versions

Verified signed read-only access, a public NYC temperature capture, and a paired GPT-6.2 Sol run with one prompt override. Both versions produced paper entries. The real event was still unresolved during verification. Automated tests cover time isolation, settlement scoring, key handling, sparse inheritance and recording compatibility. Local Chrome checks covered recording selection, A/B probabilities, replay submission, settlement lookup and narrow screens. No real order was submitted.

### Experiment dashboard and config inheritance

Added explicit prompt references, extensible per-strategy JSON, parallel replay batches with progress, and separate forward studies with frozen decisions. Existing recordings were replayed locally. Controlled tests exercised concurrent replays, restart recovery, time and cost gates, read-only settlement checks and grading without re-inference. The dashboard's new study flow was exercised with simulated model responses and market data. No new live model or exchange order was needed for this validation.
