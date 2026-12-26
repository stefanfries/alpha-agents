# Orchestrator Spec — Pipeline State Machine

## Responsibility

`Pipeline` manages the full lifecycle of a pipeline run: stage sequencing, per-stage
result persistence to MongoDB Atlas, HITL checkpoint pausing, config override application,
and restart-from-stage logic. It is the sole entry point for starting and advancing runs.

## Stage sequence

```text
universe → research → screening → monitoring → warrant_selection → portfolio → risk → execution
```

## Startup recovery for running executions

On application startup, the lifespan bootstrapping logic scans MongoDB for executions
with `status="running"` where `stages.{current_stage}.status="running"` and re-schedules
`Pipeline.run_stage(execution_id, current_stage)` in background tasks.

This prevents stale "running" stages (for example `warrant_selection`) after process
restarts, deploys, or local dev server reloads.

Stage names are the canonical identifiers used in MongoDB documents, HTTP routes, and
log messages throughout the system.

---

## Execution model

Each stage is triggered by an explicit HTTP call — either from the web UI (user approves)
or from the orchestrator itself (auto-approve in non-HITL mode). The pipeline is **not**
a long-running async process; it executes one stage per HTTP request and persists its
result before returning. This makes the system resilient to process restarts (Azure
Container Apps scale-to-zero) between HITL reviews.

```text
POST /quant-systems/{qs_id}/executions          → create execution document, trigger stage "universe"
stage completes                    → persist result, set status "awaiting_review", return
POST …/stages/universe/approve                 → trigger stage "research"
...
POST …/stages/execution/approve    → mark run "complete"
```

In non-HITL mode, the orchestrator calls `_advance()` immediately after each stage
completes, without waiting for an HTTP approve.

---

## MongoDB run document

Each pipeline execution is stored as a single document in collection `executions`.

```json
{
  "execution_id":    "a3f9c1",
  "created_at":      "2026-05-09T08:00:00Z",
  "indices":         ["DAX", "MDAX"],
  "hitl_mode":       true,
  "config_overrides": {},
  "current_stage":   "monitoring",
  "status":          "awaiting_review",
  "stages": {
    "universe":          { "status": "approved",        "completed_at": "...", "result": { ... } },
    "research":          { "status": "approved",        "completed_at": "...", "result": { ... } },
    "screening":         { "status": "approved",        "completed_at": "...", "result": { ... } },
    "monitoring":        { "status": "awaiting_review", "completed_at": "...", "result": { ... } },
    "warrant_selection": { "status": "pending" },
    "portfolio":         { "status": "pending" },
    "risk":              { "status": "pending" },
    "execution":         { "status": "pending" }
  }
}
```

`execution_id` is a 6-character hex string derived from a UUID4. Stage `result` fields contain
the serialised Pydantic model (`.model_dump()`). Results are written atomically using
MongoDB `$set` on `stages.{stage_name}`.

### Stage statuses

| Status | Meaning |
| ------ | ------- |
| `pending` | Not yet run in this run |
| `running` | Currently executing |
| `awaiting_review` | Complete; waiting for user approval (HITL mode only) |
| `approved` | User approved (or auto-approved); result locked |
| `error` | Stage raised an exception; run is halted |

### Run statuses

| Status | Meaning |
| ------ | ------- |
| `running` | A stage is currently executing |
| `awaiting_review` | A stage completed and is waiting for user approval |
| `complete` | Execution stage was approved; run is finished |
| `error` | A stage failed; run is halted |

---

## Pipeline class interface

```python
class Pipeline:
    async def create_execution(
        self,
      qs_id: str,
        indices: list[str],
        capital_eur: float,
        hitl_mode: bool = True,
    ) -> str:
      """Create an execution document in MongoDB and trigger the first stage. Returns execution_id."""

  async def approve(
    self,
    execution_id: str,
        stage: str,
        selection_override: list[str] | None = None,
  ) -> None:
        """
    Mark stage as approved and trigger the next stage.
    selection_override: tickers or ISINs the user kept checked (screening / warrant stages).
    """

    async def restart(
        self,
        execution_id: str,
        from_stage: str,
        config_overrides: dict,
    ) -> None:
        """
        Reset all stages from from_stage onward to "pending", merge config_overrides
        into the run document, and trigger from_stage.
        """

    async def get_execution(self, execution_id: str) -> dict:
      """Return the full execution document from MongoDB."""
```

`Pipeline` is instantiated once at application startup and held as a FastAPI dependency.

---

## Stage execution internals

When `_run_stage(execution_id, stage_name)` is called:

1. Set `stages.{stage_name}.status = "running"` and `run.status = "running"` in MongoDB.
2. Build the per-run config: merge global `settings` with `run.config_overrides`.
3. Instantiate the agent for this stage with the merged config.
4. Read the previous stage's result from `stages.{prev_stage}.result` in the run document.
   Deserialise from dict to the appropriate Pydantic input model.
5. Run the agent: `result = await agent.run(input_model)`.
6. Write `stages.{stage_name}.result = result.model_dump()` and
   `stages.{stage_name}.completed_at = now()` to MongoDB.
7. If HITL mode: set `stages.{stage_name}.status = "awaiting_review"`,
   `run.status = "awaiting_review"`, `run.current_stage = stage_name`. Return.
8. If non-HITL mode: set `stages.{stage_name}.status = "approved"`. Call `_advance(execution_id)`.

`_advance(execution_id)` finds the next `pending` stage in the sequence and calls
`_run_stage(execution_id, next_stage)`, or marks the execution `complete` if no stages remain.

---

## Screening stage internals

`_run_screening(run)` re-fetches stock OHLCV bars, which are not stored in the Research
result, and uses the retained Research benchmark bars to evaluate the configurable market
gate. It persists the `SecuritySelectionAgent` result, including gate status and reasons.
See [Screening](agents/screening.md#market-gate).

---

## Selection overrides (screening and warrant stages)

At the screening and warrant selection HITL checkpoints, the user can deselect tickers
or warrants via checkboxes before approving. The `approve` endpoint accepts a
`selection_override` list of identifiers (ticker symbols for screening; ISINs for warrants).

The orchestrator rewrites the stage result in MongoDB before advancing:

- **Screening**: replaces `result.selected` with the user's kept subset.
- **Warrant selection**: replaces `result.selected_warrants` with the user's kept subset
  and moves removed warrants' underlyings to `result.no_warrant_found`.

The modified result is what downstream stages read as their input.

---

## Warrant availability and ISIN overrides (ADRs)

Two stage runners integrate the global `warrant_availability` collection (see ADR-012):

- **`_run_universe`** — after resolving tickers, scans **only the ADR members**
  (`UniverseResult.adr_isins`) for an uncapped CALL warrant via
  `warrant_availability.scan(...)`, persisting results and surfacing progress. Regular
  stocks are not scanned.
- **`_run_warrant_selection`** — loads `warrant_availability.overrides_map()` and passes it
  to `WarrantSelectionAgent(isin_overrides=...)`. An override redirects warrant lookup to the
  override ISIN, derives the strike band from that underlying's live native-currency quote
  (falling back to bid/ask midprice when `/quotes` omits a last price, no FX), and sets each
  warrant's `chart_symbol`; the ADR remains the analyzed instrument. It also passes the
  configured `spread_max_pct` (hard spread cap, honored verbatim \u2014 no clamp) and
  `max_selected = monitoring.free_positions` so warrant selection fills only up to the number
  of free slots while backfilling from the full candidate pool.

---

## Monitoring stage internals

`_run_monitoring(run)` performs depot reconciliation between Screening and Warrant Selection:

1. Calls `_portfolio_max_positions(run)` — resolves the target position limit from execution `config_overrides.portfolio.max_positions`, or falls back to global `settings.portfolio.max_positions`.
2. Calls `_fetch_holdings(run)` — `app/depot_data.py` reads the latest depot snapshot for the linked QuantSystem, then uses `app/depot_positions.py` to normalize positions, **excluding zero-quantity or negative-quantity positions** (e.g. pending settlement or correction entries). Invalid numeric amounts fall back to zero with a warning.
3. If no holdings, returns all `SelectionResult.selected` tickers as entry candidates (full pass-through, not capped) when the market gate permits entries; otherwise returns no entry candidates. `free_positions = max_positions`.
4. Builds initial underlying names from screening universe (`SelectionResult.all_tickers` fallback `selected`): `{symbol -> name}`.
5. Calls `_fetch_warrant_underlying_map(run, holdings)` — delegates resolution and mapping persistence to `app/warrant_underlyings.py`, using FinHub `/v1/instruments/{isin}` only.
  The result maps `warrant_isin -> underlying_symbol`.
6. Normalizes mapped underlying symbols to screening symbols before monitoring decisions.
  Example: `ASML.AS` is normalized to `ASML` when `ASML` exists in `screening.trend_signals`.
7. Calls `_fetch_warrant_snapshots(warrant_isins)` — delegates fetching and parsing to `app/warrant_snapshots.py`, using `GET /v1/warrants/{isin}` and the shared `retry_call()` helper (3 attempts, exponential backoff). The snapshot reads bid, ask, and `market_data.prev_close` from this same response; `pct_change_from_prev_close` is calculated from the current bid and previous close, so no separate `/v1/quotes/{isin}` request is made. Monitoring uses the bid for current price and performance even when the ask is missing. Snapshots are omitted when detail fetching fails, returns no detail, or contains no usable metrics.
8. Resolves held-warrant underlying ISIN via FinHub `/instruments` through `app/warrant_underlyings.py` and prefers **universe names by ISIN** for monitoring display labels. Lookup exceptions are logged and leave the affected mapping or name unresolved.
9. Calls `_fetch_held_since(run)` — `app/depot_data.py` reads the latest snapshot and uses `app/depot_positions.py` to build `{wkn -> date}` from position field `held_since_date`.
  For virtual depots only, missing snapshot dates fall back to most recent BUY from `virtual_depot_transactions`.
  The same data-access module reads recent virtual-depot SELLs for the re-entry prevention window.
10. Instantiates `MonitoringAgent` with the merged `MonitoringSettings` (global defaults overridden by `config_overrides.monitoring`) and delegates to it. Its input includes Screening's `policy_results`, `break_policy_results`, and the enabled BREAK rules from the merged screening configuration.
11. `MonitoringAgent.run()` evaluates each held position with trend-first priority (active BREAK → immediate SELL; warrant-health checks only when trend is intact), then populates `trend_status`, `trend_status_detail`, `warrant_health_status`, `warrant_health_reason`, `decision_reason`, `screening_signal_present`, and `screening_signal`. BREAK explanations use saved event conditions where available, with a labeled latest-Screening fallback for older results.
12. Monitoring is classification-only: no replacement lookup in `_run_monitoring`; `positions_to_roll` contains roll candidates and metadata exports `roll_underlyings`. Confirmed replacements are paired with their incumbent SELL in Portfolio/Risk/Execution.
13. Calculates `free_positions = max(0, max_positions − len(current_holdings) + len(positions_to_sell))` (`Free now`). Positions whose underlying cannot be mapped are always kept (safe default).
14. When the market gate permits entries, `entry_candidates` = **all** screening candidates not in `excluded_symbols` (all held underlyings), in rank order — **not** capped to `free_positions`. When blocked, `entry_candidates` is empty. The cap is enforced later in warrant selection (`max_selected = free_positions`) so lower-ranked underlyings can backfill slots where no warrant is found. SELL and ROLL decisions are unaffected.

Warrant selection additionally discovers advisory momentum challengers: eligible
names within Screening's selected top-N pool that rank strictly better than the
weakest ranked KEEP/ROLL underlying, using Monitoring's universe-wide ranks and
the execution's configured TSI/TQ-20/TQ-60 metric. SELL holdings are excluded from
the benchmark. Missing valid incumbent ranks are logged and reported, not inferred
from absence in the entry shortlist or treated as worst ranks. The remaining ranked
holdings define the benchmark; no ranked holdings means no challenger discovery.

When `free_positions` is zero, only these challengers are searched from the entry
pool. Other entries are not marked as warrant failures. Positive-cap entry backfill
and independent roll searches remain unchanged. Challenger results are persisted
separately and do not enter Portfolio/Risk/Execution as additional buys. Running
progress reports separate entry/challenger and roll-search phases, including completed
failures and active underlying symbols. When the market gate blocks entries,
challenger discovery uses Screening's selected pool minus Monitoring's held and
re-entry exclusions, with ordinary entry capacity forced to zero. Advisory challenger
and roll searches remain available.

The `MonitoringResult` is stored as `stages.monitoring.result`. Downstream consumers:

- **`_run_warrant_selection`**: reads `monitoring.entry_candidates`.
- **`_run_portfolio`**: reads `monitoring.positions_to_keep` → builds `kept_warrant_isins` set → passes to `PortfolioConstructionAgent`, which excludes kept warrants from `close_positions`.

---

## Config override handling

Config overrides are stored in `run.config_overrides` (a flat dict) and applied at
stage execution time. When `restart()` is called with new overrides, they are merged
into the existing `config_overrides` using `dict | new_overrides` (later values win).

The per-run config is built as:

```python
merged = settings.model_copy(update=run["config_overrides"])
```

Overrides are scoped to the stage they were entered for (see web-ui.md), but the
implementation stores them all in one dict — key names must not collide across stages.

---

## Restart semantics

When `restart(execution_id, from_stage, config_overrides)` is called:

1. Merge `config_overrides` into `run.config_overrides` in MongoDB.
2. Set all stages from `from_stage` onward to `status = "pending"` and clear their
   `result` and `completed_at` fields.
3. Set `run.current_stage = from_stage`, `run.status = "running"`.
4. Call `_run_stage(execution_id, from_stage)`.

Stages before `from_stage` are untouched — their approved results remain as inputs.
For a real depot, restart from Monitoring after a Comdirect order change and successful
depot sync. Monitoring captures the latest recorded broker-sync run ID; restarting from
a later stage does not refresh that snapshot.

---

## Error handling

If `agent.run()` raises an exception:

- Log the full traceback.
- Write `stages.{stage_name}.status = "error"` and `stages.{stage_name}.error = str(exc)`
  to MongoDB.
- Set `run.status = "error"`.
- Do not advance the pipeline.

The web UI surfaces the error message on the stage review page. The user's only option
is to restart from the failed stage (or any earlier stage).

---

## FastAPI integration

The orchestrator is exposed via a FastAPI router under `/quant-systems/{qs_id}/executions`, mounted in the main
`app/main.py`. The router holds a single `Pipeline` instance as a module-level dependency.

```text
app/
  main.py          ← FastAPI app; mounts quant-systems/executions routers and /static
  routes/
    pipeline.py    ← execution router; calls Pipeline methods
  templates/       ← Jinja2 templates (see web-ui.md)
orchestrator.py    ← Pipeline class
```

The current `orchestrator.py` (a plain async function runner) is replaced by the
`Pipeline` class above. `main.py` becomes the FastAPI application entry point instead
of a CLI script.

---

## Autonomous mode

When `hitl_mode=False`, each completed stage is auto-approved and the next stage starts
immediately. All stage results are still persisted to MongoDB; after Execution, the run is
marked complete.

Execution currently generates and persists an `ExecutionPlan` only. It does not submit
orders to Comdirect, regardless of `execution_dry_run`. That setting controls dry-run
logging; setting it to false does not enable live trading. Any future broker submission
capability requires a separate implementation and explicit safety design.

---

## Bug fixes and corrections (2026-06-22)

### Monitoring free-capacity calculation (Issue: incorrect free positions reported)

Root causes:

1. No-holdings path computed `free_positions = min(candidates, max_positions)` instead of capacity
2. Holdings loader counted positions with quantity ≤ 0, inflating held count and reducing `Free now`
3. Max positions was hardcoded to global settings, ignoring execution-level config overrides

Fixes implemented:

- Added `_portfolio_max_positions(run)` resolver to honor execution `config_overrides.portfolio.max_positions`
- Modified `_fetch_holdings()` to skip all positions with quantity ≤ 0 (zero/negative quantities)
- Fixed no-holdings monitoring path to return `free_positions = max_positions` (full capacity)

Validation:

- 3 new integration tests: one for each bug fix
- Full test suite: 80 tests passing
- Example: With max_positions=20, no holdings, zero-qty depot entries → now correctly reports free_positions=20 (before: varied incorrectly)
