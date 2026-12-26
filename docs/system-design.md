# System Design — Alpha Agents

## Purpose

Alpha Agents automates the end-to-end investment process by decomposing it into specialized, independently testable agents. Each agent has a single responsibility, consumes typed inputs, and produces typed outputs, enabling full traceability of every investment decision.

The primary investment instruments are **stocks** and **Call Warrants** (Optionsscheine). The system identifies stocks in confirmed uptrends, then finds and scores corresponding Call Warrants to build a trend-following warrant portfolio.

## Components

```text
┌─────────────────────────────────────────────────────┐
│                    main.py (entry)                  │
└────────────────────────┬────────────────────────────┘
                         │
                         ▼
            ┌────────────────────────┐
            │  UniverseSpec (input)  │
            │  e.g. [DAX, MDAX]      │
            └────────────┬───────────┘
                         │
                         ▼
┌─────────────────────────────────────────────────────┐
│              orchestrator.Pipeline                  │
│   Chains agents sequentially; persists each         │
│   stage result to MongoDB Atlas for HITL review     │
└──┬──────┬───────┬────────┬───────┬──────┬───────────┘
   │      │       │        │       │      │       │       │
   ▼      ▼       ▼        ▼       ▼      ▼       ▼       ▼
Universe Res.  Screen. Monitor. Warrant Portfolio Risk  Execution
 Agent  Agent   Agent   Agent   Select.  Agent  Agent   Agent
   │      │       │        │       │       │      │       │
   └──────┴───────┴────────┴───────┴───────┴──────┴───────┘
                              │
               ┌──────────────┴───────────────┐
               ▼                              ▼
            Tools                          Models
  (yfinance, Wikipedia,            (market.py, signals.py,
   FinHub API)          warrants.py)
                              │
                              ▼
                       MongoDB Atlas
                  (intermediate results per
                   pipeline run + stage)
```

## Data flow

1. **Input**: An `UniverseSpec` — one or more index names (e.g. `["DAX", "MDAX", "SDAX"]`) — is passed to `Pipeline.run()`
2. **Universe Agent**: Resolves index names to a flat list of ticker symbols; stores the universe document in MongoDB Atlas
3. **Research Agent**: Fetches OHLCV candles for every ticker in the universe using the `symbol_yfinance` values already resolved upstream by the Universe stage (see ADR-007)
4. **Stock Selection Agent**: Scores every pre-filtered ticker with three metrics (Trend Quality TQ, short-window TQ-20, and TSI), evaluates configurable NEW/BREAK policies (including optional TQ and TSI thresholds), and selects the configured top-N candidates in descending TSI (default), TQ-60, or TQ-20 order; emits latest-bar `trend_signals` (NEW / HOLD / BREAK) for every scored ticker
5. **Monitoring Agent**: Reconciles the screening results with the current depot. For each open position, checks whether the underlying has a BREAK trend signal and whether the minimum holding period has elapsed; marks positions for SELL or KEEP. Derives `Free now` capacity and filters the entry candidate list to exclude already-held underlyings. Downstream stages operate only on `entry_candidates`, not the full screening shortlist. (See ADR-011.)
6. **Warrant Selection Agent**: When entry slots are available, searches candidates in screening order, backfilling when a higher-ranked underlying has no suitable warrant. It fetches available Call Warrants from the **FinHub API** using configurable maturity and strike-factor filters; scores each warrant using the optionsschein scoring model (spread 25%, leverage 25%, days-to-expiry 20%, delta 30%); `delta_peak` is automatically aligned with the midpoint of the active strike-factor band; returns the best warrant plus a top-3 shortlist per underlying. With no entry slots, ordinary entry searches are skipped while roll replacement searches continue independently.
7. **Portfolio Construction Agent**: Builds a current account snapshot from depot cash and
   fresh FinHub bid quotes, then sizes equal BUY notionals from opening cash plus expected net
   proceeds from all planned SELLs (including roll incumbents), reserving estimated BUY
   fees/slippage and dividing across available BUY slots after planned closes plus roll
   replacements. Unused slots/cash are not redistributed. Snapshot data acquisition lives in
   `app/portfolio_data.py`; pure valuation assembly lives in `app/portfolio_valuation.py`.
8. **Risk Agent**: Blocks risk-increasing orders when NAV/quotes are incomplete; enforces a
   per-warrant cap of `3 × NAV / max_positions` and an 80%-of-NAV sector cap using
   underlying ISINs. Existing over-limit holdings are reported, not automatically sold.
9. **Trade Execution Agent**: Produces explicit EUR-notional BUY orders and unit-quantity SELL
   orders, listing all SELLs before all BUYs. Execution remains manual/dry-run.

Each stage result is persisted to MongoDB Atlas before the **human-in-the-loop (HITL) checkpoint**. The user reviews the output and either approves (continuing to the next stage) or rejects (returning to the previous stage with adjusted parameters).

On app startup, executions that were persisted in `running` state are automatically resumed from their `current_stage` to avoid stale in-flight stages after restarts.

## Human-in-the-loop (HITL) checkpoints

```text
Universe → [✓ review] → Research → [✓ review] → Stock Selection → [✓ review]
        → Monitoring → [✓ review] → Warrant Selection → [✓ review]
        → Portfolio → [✓ review] → Risk → [✓ review] → Execution
```

At each `[✓ review]` point:

- The stage output is written to MongoDB Atlas collection `executions` under the current `execution_id` and `stage` name
- The **web UI** (FastAPI + Jinja2 + HTMX, see ADR-008) renders a stage-summary page with charts
- The user responds: **continue** → advance to next stage; **restart** → return to a named stage (optionally with new config parameters)

The pipeline is designed for **autonomous operation** in production (all checkpoints auto-approved), but HITL mode is the default during development.

## Technology choices

| Concern | Choice | Reason |
| ------- | ------ | ------ |
| Language | Python 3.13 | Latest stable; matches project convention |
| Validation | Pydantic V2 | Fast, type-safe data models for all inter-agent contracts |
| Config | pydantic-settings | Loads secrets from `.env`; never hardcoded |
| HTTP | httpx (async) | Used for FinHub API calls |
| Transient-error retries | tenacity | Shared policy in `app/tools/retry.py` (3 attempts, exponential backoff ~2 s then ~4 s); wraps all external-API calls (FinHub, yfinance) |
| Instrument master | MongoDB Atlas `instrument_master` | ISIN/WKN/notation-ID ↔ yfinance symbol bridge (see ADR-007) |
| OHLCV data (stocks) | yfinance | Symbol-based via `symbol_yfinance`; up to 4 years for chart warmup |
| Technical indicators | TA-Lib (numpy) | EMA, SMA, ADX, PLUS_DI, MINUS_DI, ATR; used for screening charts and SuperTrend |
| OHLCV data (warrants) | FinHub API `/history` | yfinance does not carry warrant price history; venue selected via `id_notation` |
| Index membership | FastAPI `/v1/indices/{index_name}` → Wikipedia fallback | See ADR-004 |
| Instrument master / identifiers | FinHub API `/v1/instruments/{identifier}` | WKN, ISIN, CUSIP, FIGI, `symbol_yfinance`, `name_openfigi`; OpenFIGI-enriched (see ADR-007) |
| Warrant search | FinHub API `/v1/warrants` | Finder by underlying WKN/ISIN with type, maturity, and strike-factor filters |
| Warrant detail | FinHub API `/v1/warrants/{identifier}` | Full reference data, market data, and analytics (Greeks) |
| Current holdings | MongoDB Atlas `finance` DB | Read-only; synced from Comdirect by `comdirect_api` sibling project (`finance.depot_snapshots`, `finance.account_balances`) |
| Persistence | MongoDB Atlas `alpha_agents` DB | `quant_systems`, `executions`, `virtual_depots`, `virtual_depot_snapshots`, `warrant_availability` (see ADR-010, ADR-012) |
| Order placement | Manual (Comdirect web/app) | Comdirect requires 2FA — autonomous submission not supported |
| Package manager | uv | Project-wide convention |
| Testing | pytest + pytest-asyncio | Async-first test runner; external services are mocked ([test isolation](../README.md#test-isolation)) |
| Linting | ruff | Fast, zero-config linter + formatter |

## User interface

The pipeline exposes a **web UI** built with FastAPI + Jinja2 + HTMX (see [ADR-008](decisions/ADR-008-web-ui.md)). The user reviews each stage's output in a browser, then clicks to approve or restart. Screening and warrant-selection stages load interactive **Lightweight Charts v4** candlestick charts on demand. Their chart payloads include per-candle EMA 20/50, SMA 200, SuperTrend, ADX, +DI/−DI, TSI, TQ-60/TQ-20, and trend-policy states computed server-side. Hovering a candle shows that snapshot and marks policy states that changed since the prior candle. These snapshots are transient chart data; persisted screening results continue to expose latest-bar per-ticker summaries. The screening chart also has a synchronized ADX sub-pane. The market-regime header in Screening is clickable and loads the benchmark index chart; this index view hides NEW/BREAK markers and can show trailing TQ regression overlays (20/60 bars only). The warrant selection stage shows a split-panel layout: a main table ordered by screening rank, a top-3 warrant detail panel (shown on row click), and an underlying stock chart with strike and maturity markers plus NEW/BREAK markers.

The HTTP route boundary separates request handling in `app/routes/pipeline.py` from chart fragments in `app/routes/charts.py`; chart-series calculations live in `app/chart_data.py`. Stage-page view context is assembled in `app/routes/stage_context.py`. Restart-form normalization for screening, warrants, monitoring, and risk lives in `app/routes/pipeline_forms.py`; shared market-gate and max-position policies live in `app/pipeline_policies.py`. Universe and Research stage workflows live in `app/research_workflow.py`; Screening lives in `app/screening_workflow.py`; Monitoring lives in `app/monitoring_workflow.py`; Warrant Selection lives in `app/warrant_selection_workflow.py`; Portfolio lives in `app/portfolio_workflow.py`; Risk lives in `app/risk_workflow.py`; Execution lives in `app/execution_workflow.py`. Execution creation, stage result persistence, HITL/automatic progression, approval/restart persistence, and background scheduling live in `app/pipeline_lifecycle.py`. The chart router is mounted under the existing pipeline URL prefix, preserving the public paths.

Monitoring presents a shared screening-universe rank after the underlying name in
SELL, ROLL, KEEP, and ENTRY tables, using the execution's selected TSI/TQ-60/TQ-20
metric. Held tables display strongest first (ascending rank number), with unranked
positions last; ENTRY retains screening order. Hover/focus tooltips expose the metric
value. The route derives and sorts this presentation from stored screening results
without changing agent outputs, persisted position order, or replacement decisions.
See [Web UI Spec](web-ui.md#44-monitoring--stagesmonitoring).

For a concise list of recent functional/documentation changes, see the **Session updates (2026-08-02)** section in [README.md](../README.md).

## Deployment

Deployed as a FastAPI web application to Azure Container Apps (consistent with sibling projects). Can also be hosted on AWS (App Runner, ECS) or GCP (Cloud Run) — all three support containerised Python services.

## Key constraints

- **No shared mutable state**: Agents communicate only via immutable Pydantic models
- **Secrets via `.env`**: No credentials in code or git history
- **Auditability**: Every agent logs its input and output; all intermediate results are persisted to MongoDB Atlas
- **No broker submission path**: Execution generates an order plan only; `execution_dry_run` controls logging
- **One warrant per underlying**: The portfolio holds at most one Call Warrant per selected stock
