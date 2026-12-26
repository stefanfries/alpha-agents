# Agent Spec: Monitoring Agent

## Responsibility

Reconcile current depot holdings with screening signals and warrant health before new entries are selected. Determine which held positions should be kept, sold, or rolled, and which screening candidates are eligible for entry. This is the fourth pipeline stage.

## Input

`MonitoringInput` (defined in `app/agents/monitoring.py`):

```python
class MonitoringInput(BaseModel):
    candidates: list[Ticker]               # from SelectionResult.selected (top-N ranked)
    scores: dict[str, float]               # underlying_symbol → score
    trend_signals: dict[str, str | None]   # underlying_symbol → "NEW" | "HOLD" | "BREAK" | None
  last_break_age_bars: dict[str, int]    # underlying_symbol -> bars since most recent BREAK
    policy_results: dict[str, dict[str, bool]]  # underlying_symbol → indicator booleans
    break_policy_results: dict[str, dict[str, bool]]  # underlying_symbol → BREAK-event booleans
    enabled_break_rules: dict[str, bool]   # BREAK rule key → selected in screening config
    underlying_names: dict[str, str]       # underlying_symbol -> display name
    current_holdings: list[Position]       # depot warrant positions (isin + wkn in ticker); zero-qty skipped
    warrant_underlying_map: dict[str, str] # warrant_isin -> underlying_symbol
    held_since_map: dict[str, date]        # warrant_wkn -> held-since date
    warrant_snapshots: dict[str, WarrantSnapshot]  # held warrant health snapshots
    max_positions: int                     # from execution config override or PortfolioSettings
```

`app/monitoring_context.py` resolves monitoring overrides, assembles
`MonitoringInput`, and applies the account snapshot fields to the result; the
orchestrator supplies fetched stage data from:

- `SelectionResult` (stages.screening.result)
- `underlying_names` from screening universe (`all_tickers` fallback `selected`), then enriched for held rows
- Current depot snapshot via `_fetch_holdings()` and `app/depot_data.py` — **excludes zero-quantity positions**
- `warrant_underlying_map` via `_fetch_warrant_underlying_map()` and `app/warrant_underlyings.py`, using FinHub `/v1/instruments/{isin}`
- `held_since_map` via `_fetch_held_since()` and `app/depot_data.py`:
  - real depots: latest `finance.depot_snapshots.positions[].held_since_date`
  - virtual depots: latest `virtual_depot_snapshots.positions[].held_since_date`, with fallback to most recent BUY from `virtual_depot_transactions`
- `warrant_snapshots` from FinHub warrant detail via `_fetch_warrant_snapshots()` (captures bid/ask, `prev_close`, and `strike`/`maturity_date` for display and roll re-scoring, in addition to spread/leverage/delta/days-to-maturity). `prev_close` is read from `market_data` in the same `/v1/warrants/{isin}` response as bid/ask; no separate `/quotes` request is made. Each per-ISIN detail fetch uses the shared `retry_call()` helper (`app/tools/retry.py`); a warrant is skipped (all snapshot fields `None`) only if all retry attempts fail.
- `break_policy_results` forwarded from Screening for active BREAK reasons; `policy_results` supplies latest-bar booleans for older results without BREAK-event details
- `enabled_break_rules` from the execution's screening config (`TrendDetectionPolicyConfig.exit_enabled_rules()`), so only selected BREAK criteria are reported as degradation reasons
- `last_break_age_bars` forwarded from `SelectionResult.last_break_age_bars` (used for aged-out BREAK explanation text)
- `max_positions` resolved from execution `config_overrides.portfolio.max_positions`, or falls back to `settings.portfolio.max_positions`

## Output

```python
class MonitoringResult(BaseModel):
    positions_to_sell: list[PositionReview]  # SELL decisions
    positions_to_keep: list[PositionReview]  # HOLD decisions
    positions_to_roll: list[PositionReview]  # ROLL candidates (classification only)
    entry_candidates: list[Ticker]           # all eligible screening candidates (NOT capped to free_positions)
    free_positions: int                      # free slots; real depots also count open BUYs
    excluded_symbols: list[str]              # held or recently sold underlyings (blocked from entry)
    nav_eur: Decimal | None                  # total NAV from current cash + fresh warrant bids
    total_cash_eur: Decimal | None            # booked EUR cash
    available_cash_eur: Decimal | None        # current free EUR cash
    unavailable_cash_eur: Decimal | None      # total cash minus free cash
    valuation_errors: list[str]               # quote/cash issues displayed in the Monitoring UI
    # Metadata for warrant selection integration:
    reentry_blocked_symbols: set[str]        # recent virtual-depot SELL underlyings
```

For real depots, `available_cash_eur` uses the newest EUR `balance` for Girokonto and
Tagesgeld PLUS-Konto, and the newest EUR `available_cash_amount` for Verrechnungskonto,
which reflects same-day BUY/SELL proceeds and costs.
Girokonto and Tagesgeld PLUS-Konto are optional; when present, their balances must be valid.
Verrechnungskonto is required. An optional account with no balance record is treated as absent.
NAV adds total booked cash, including amounts unavailable for new orders, to held-position
value. Free cash remains the basis for BUY sizing. Virtual depots use the latest
`current_cash` snapshot for both values. Older Monitoring results do not contain total cash;
their saved NAV may exclude reserved cash and the UI prompts the user to restart Monitoring.

Finite negative EUR cash amounts are valid debit balances and reduce NAV; they do not
invalidate held-position quotes. With positive NAV, negative cash has a negative NAV
weight, and held positions can together exceed 100% of NAV. Position weights are not
displayed for zero or negative NAV. BUY sizing still requires sufficient available cash
plus expected net sale proceeds after costs.

`PositionReview` fields:

- Identifiers: `underlying_symbol`, `underlying_name`, `warrant_isin`, `warrant_wkn`
- Holding context: `quantity` (held units), `held_since` (date), `sell_reason` (`"exit_signal"` or `"warrant_degraded"`)
- Pricing context: `buy_price` (average buy price), `current_price` (snapshot bid), `pct_change_from_prev_close` (`((current_price - prev_close) / prev_close) * 100`, or `None` when `prev_close` is missing/non-positive), `performance_pct`
- Warrant metrics: `spread_pct`, `leverage`, `delta`, `days_to_maturity`, `strike`, `maturity_date` (all optional)
- Screening diagnostics: `screening_signal` (`"NEW"|"HOLD"|"BREAK"|None`) and `screening_signal_present` (bool)
- Trend status: `trend_status` (UI-ready status label), `trend_status_detail` (all selected, met BREAK reasons for the tooltip)
- Health assessment: `monitoring_score` (0-1 health score), `warrant_health_status`, `warrant_health_reason`, `decision_reason`
- Account summary: `nav_eur`, `available_cash_eur`, and per-holding valuation errors

### UI Performance Summary

The `Held positions` card shows the held value (`nav_eur - total_cash_eur`) prominently,
with its NAV share and two small signed EUR lines: `Previous day` and `Since buy`.
These changes are derived by the template across all KEEP, SELL, and ROLL positions;
they do not introduce new agent output fields or additional market-data requests.

- `Previous day`: sum `quantity * current_price * pct_change_from_prev_close / (100 + pct_change_from_prev_close)`.
- `Since buy`: sum `quantity * (current_price - buy_price)`.
- Changes and row performance use current bid prices, matching held value and NAV. An ask is not required; a missing bid leaves performance unavailable without a midpoint fallback.
- The daily comparison uses the provider's `market_data.prev_close`, not a separately fetched previous bid.
- Each change requires every holding's quantity, current price, and EUR quote currency, plus
  its respective previous-close percentage (greater than -100) or purchase price.
  Missing required data displays a dash rather than a partial total. Empty holdings show zero.
- Gains are green and losses red. These are price changes on current holdings, not realized
  account returns or changes in cash, and do not deduct transaction fees.

Monitoring results are saved snapshots, not live quotes. Existing results are not
recalculated when this pricing rule changes; rerun Monitoring to refresh them with
bid-based prices and performance.

See [Web UI Spec](../web-ui.md#44-monitoring--stagesmonitoring) for presentation details.

### Advisory Screening Ranks

The review page adds `TSI rank`, `TQ-60 rank`, or `TQ-20 rank` immediately after the
underlying name in SELL, ROLL, KEEP, and ENTRY tables, following the execution's
screening ranking setting. One descending ranking pool covers every successfully
evaluated screening stock, not just entry-eligible or selected stocks. Equal metric
values share a rank (1, 2, 2, 4); hovering anywhere in the rank cell or focusing it
with the keyboard reveals a Bootstrap tooltip with the metric value to three decimals. Skipped stocks,
missing/non-finite values, and holdings absent from screening show a dash.

The route derives these ranks from the saved screening result; the agent contract and
decisions are unchanged. SELL, ROLL, and KEEP tables display ascending numeric ranks
(strongest first), with unranked rows last and stable ordering for ties. ENTRY retains
screening's strongest-first order. Only the rendering context is sorted; stored results
remain unchanged. This supports manual incumbent-versus-challenger comparison
but does not implement automatic momentum replacement or imply a significant score gap.

All four tables share one fixed column layout and rank-cell padding, keeping ENTRY
ranks aligned with held-position ranks and separated from Warrant WKN. Narrow screens
use horizontal scrolling rather than compressing the columns.

## Tools used

None directly.

## Behaviour

### For each held position

The market gate from Screening blocks new underlying entry candidates when closed.
It does not change held-position SELL, KEEP, or ROLL decisions; roll replacement
buys remain allowed. The gate status and blocking reasons are shown on the review page.

- Resolve underlying symbol from `warrant_underlying_map[warrant_isin]`. If not found (no mapping available), mark as KEEP with `underlying_symbol=""` (safe default).
- Resolve underlying display name from `underlying_names[underlying_symbol]` when available. Name precedence is enforced by orchestrator: universe name via underlying ISIN.
- Check holding period: `holding_days = (today - held_since_map[wkn]).days`. If `held_since` is unknown, `holding_days` defaults to 9999 (never blocks an exit).
- Check exit signal from screening:
  - `BREAK` = active break signal → **immediate SELL** (no confirmation required)
  - `None` with `last_break_age_bars[symbol]` present = BREAK aged out of the active-display window (>4 bars old), but the screening state machine has already settled to `OUT` — treated as an exit signal → **SELL** (same reason as active BREAK)
  - `None` with no `last_break_age_bars` entry = no break on record for this symbol → no sell
  - Missing key in `trend_signals` = no signal available for mapped underlying symbol → no sell
- Evaluate warrant health via `_check_warrant_health()` using available snapshot metrics (`spread_pct`, `leverage`, `days_to_maturity`, `delta`).
- Compute health score via `_monitoring_score()`: weighted 4-component normalization (spread, leverage, maturity, delta)
- **Resolve action via `_decide_action()` with trend-first priority**:
  
  **Step 1: Exit signal (trend)**
  - `trend_signal == BREAK`, or `trend_signal is None` with a known `last_break_age_bars` (aged-out BREAK) => **SELL** with reason `"trend break"` (immediate; no confirmation needed)
  
  **Step 2: Warrant health check (only if trend is intact)**
  - Degraded warrant + grace met (`is_degraded AND holding_days >= min_holding_days`) => **ROLL**
  - Otherwise => **KEEP**

Break reasons for `trend_status` are derived from the indicator booleans at the BREAK event via `_break_reasons()`, restricted to the BREAK criteria selected in the screening config (`enabled_break_rules`), using a fixed priority order (Price below EMA50 > SuperTrend bearish > EMA20 falling > ADX falling > ADX below threshold > TSI falling > TSI below threshold). Older results without event details use selected, met conditions from the latest saved Screening evaluation; for a previous-bar BREAK, the tooltip identifies these as latest screening conditions rather than historical event details. Saved Monitoring rows with a bare `trend degraded` status are enriched on page load from the saved Screening result, without rerunning stages or changing decisions. If neither source provides matching conditions, the tooltip explicitly reports unavailable reasons. Here, EMA20 falling means `EMA20[t-2] > EMA20[t-1] > EMA20[t]`.

**Active BREAK** fires when `trend_signal == "BREAK"` (the signal is exposed for up to 5 bars including the event bar). No cross-run confirmation is required; the position is sold in the same run the BREAK condition is observed. **Aged-out BREAK** (`trend_signal is None` with a known `last_break_age_bars`) is sold on the same basis — the underlying's trend already broke, it is simply outside screening's UI-visible BREAK window, so ROLL would otherwise extend exposure to a position whose trend support has already gone.

### Responsibility boundary

Monitoring is classification-only:

- It determines `SELL` / `KEEP` / `ROLL` candidate status from trend + warrant health.
- It does **not** select replacement warrants.
- Replacement selection happens in the `warrant_selection` stage.

### Entry candidate selection

Monitoring preserves the full eligible candidate pool for Warrant Selection to support
backfill. If `free_positions` is zero, Warrant Selection skips ordinary entry searches
without marking those candidates as warrant failures; roll replacement searches remain
independent.

- **Max positions resolution**: `max_positions` is first resolved from execution `config_overrides.portfolio.max_positions` (if set); otherwise defaults to global `settings.portfolio.max_positions`. This allows per-execution tuning.
- `free_positions = max(0, max_positions − len(current_holdings) + len(positions_to_sell))`
  - This formula applies to virtual depots; real depots do not count planned SELLs as free slots.
  - Note: Holdings with quantity ≤ 0 are excluded from the count by `_fetch_holdings()`
- Virtual-depot confirmed SELL positions free slots within the same run. ROLL positions do not.
- For real depots, distinct open BUY warrant ISINs consume slots, except where that warrant
  is already held. Split orders for one warrant occupy one slot. An active order blocks
  entry for its underlying; an order that cannot be verified as a warrant with a resolved
  underlying blocks all new BUY proposals.
- `excluded_symbols` = all held underlying symbols (kept + selling).
- `entry_candidates` = `[t for t in candidates if t.symbol not in excluded_symbols]` — **not** capped to `free_positions`. The full eligible pool (screening rank order) is passed downstream so warrant selection can fill up to `free_positions` slots and let lower-ranked underlyings backfill slots where no warrant exists. The `free_positions` count is carried as metadata and enforced in the warrant selection stage (`max_selected`).

### Real-depot order sync

Monitoring reads the latest account attempt and active-order snapshot for every discovered
depot from the MongoDB primary. Active BUY orders block conflicting entries and count
toward occupied position slots.
A `partial` account attempt caused by incomplete fills can still establish an active order
book; fill history remains unavailable. No older successful attempt is substituted for a
missing, failed, interrupted or ambiguous latest attempt. This integration does not analyze
fills or submit orders.

The sync run ID captured during Monitoring is a broker-sync ID, not the pipeline execution
ID. Portfolio compares it with the latest recorded sync; Risk and Execution recheck that
sync against the Portfolio snapshot. If the sync is unavailable or a newer sync is recorded
after Monitoring, new BUY proposals are blocked until Monitoring is restarted.

After changing orders in Comdirect, ensure the depot sync completes successfully, then
restart from Monitoring. This refreshes the broker-sync snapshot and reruns Monitoring and
all later stages; earlier stages are left unchanged. Restarting a later stage does not
refresh Monitoring's snapshot. No manual sync confirmation or automatic snapshot-age limit
is used, so the operator remains responsible for ensuring the Comdirect sync completed
successfully. Balances, positions, and order books are not atomic.

### Asymmetric entry / exit logic

| Dimension | Entry | Exit |
| --------- | ----- | ---- |
| Criterion | ALL policies must pass (enforced in Screening) | ANY BREAK policy fires |
| Grace period | n/a | Used only as ROLL grace (not SELL grace) |
| Same-run re-entry | Excluded for any sold underlying | — |

### Three-state decision matrix (trend-first priority)

#### Step 1: Exit signal (trend)

| Trend Signal | Action | Reason |
| --- | --- | --- |
| `BREAK` | **SELL** | "trend break" |
| `None` with known `last_break_age_bars` (aged-out BREAK) | **SELL** | "trend break" |
| `HOLD` / `NEW` | → Step 2 | Continue to warrant health check |
| `None` with no `last_break_age_bars` entry, or key missing | → Step 2 (KEEP) | "no signal" |

#### Step 2: Warrant health (only if trend is intact)

| Warrant Degraded | Grace Met (holding_days ≥ min_holding_days) | Action | Reason |
| --- | --- | --- | --- |
| ✓ | ✓ | **ROLL** | `"<health_detail>"` (e.g., "leverage too low: 2.45") |
| ✓ | ✗ | **KEEP** | "degraded but within grace period" |
| ✗ | any | **KEEP** | "warrant healthy, trend intact" |

### Trend reason semantics (KEEP rows)

Reason precedence for KEEP rows:

1. If `_decide_action()` returns a reason, use it.
2. If warrant is degraded but still within grace period, use `"degraded but within grace period"`.
3. If trend signal key is present, use `"warrant healthy, trend intact"`.
4. Otherwise use `"no signal"`.

### Signal state diagnostics

Monitoring exposes two underlying screening diagnostics for each reviewed position:

- `screening_signal_present`: whether the mapped underlying symbol exists in `SelectionResult.trend_signals`
- `screening_signal`: resolved signal value for that symbol (or `None`)

The stage UI derives two user-facing columns from those diagnostics and monitoring checks:

- `Trend status`: `trend intact`, `trend degraded: <reason>`, `trend degraded: <reason> (+N)`, `no signal, last BREAK X bars ago`, or `no screening signal`
  - Reason priority: Price below EMA50 → SuperTrend bearish → EMA20 falling (`EMA20[t-2] > EMA20[t-1] > EMA20[t]`) → ADX falling → ADX below threshold → TSI below threshold
- `Warrant health`: `healthy`, `degraded` (with detail), or `unknown`
- `Decision rationale`: non-redundant action context (duplicate degradation text is shown only once under warrant health)

## Configuration (`MonitoringSettings`)

Warrant health thresholds can be adjusted directly in the monitoring stage UI ("Warrant health thresholds" panel above the action bar) without editing `.env`. UI-selected values are persisted to `config_overrides.monitoring.warrant_health` in the execution document and take precedence over the `.env` defaults for that execution.

| Key | Default | Notes |
| --- | ------- | ----- |
| `min_holding_days` | `5` | Grace period before degraded warrants are eligible for ROLL; prevents roll churn on temporary fluctuations |
| `re_entry_prevention_days` | `10` | Virtual-depot SELLs block the same underlying for this many days; real-depot history is not available |
| `warrant_health.enabled` | `True` | Master switch for warrant health checks |
| `warrant_health.spread_max_pct` | `2.5` | Bid-ask spread threshold for degradation (tighter than entry screening) |
| `warrant_health.leverage_min` | `3.0` | Minimum acceptable leverage |
| `warrant_health.leverage_max` | `8.0` | Maximum acceptable leverage |
| `warrant_health.min_days_to_maturity` | `60` | Minimum days until expiry |
| `warrant_health.delta_min` | `0.3` | Minimum acceptable delta (directional sensitivity) |
| `warrant_health.delta_max` | `0.7` | Maximum acceptable delta |

`MonitoringSettings` also includes `warrant_health` thresholds:

- `enabled` (default `True`)
- `spread_max_pct` (`2.5`)
- `leverage_min` (`3.0`), `leverage_max` (`8.0`)
- `min_days_to_maturity` (`60`)
- `delta_min` (`0.3`), `delta_max` (`0.7`)

Set via `.env` with `MONITORING__` prefix, e.g. `MONITORING__MIN_HOLDING_DAYS=7`, or via the stage UI for per-execution overrides.

### Threshold tuning guide

Use holding thresholds to control roll-candidate cadence independently from entry scoring.

| Variable | Lower value tends to | Higher value tends to |
| --- | --- | --- |
| `MONITORING__MIN_HOLDING_DAYS` | Roll sooner | Roll later (less churn) |
| `MONITORING__WARRANT_HEALTH__SPREAD_MAX_PCT` | Trigger more rolls/sells on spread | Tolerate wider spreads |
| `MONITORING__WARRANT_HEALTH__LEVERAGE_MIN` | Tolerate lower leverage | Trigger earlier on decayed leverage |
| `MONITORING__WARRANT_HEALTH__LEVERAGE_MAX` | Tolerate high leverage | Trigger earlier on over-levered instruments |
| `MONITORING__WARRANT_HEALTH__MIN_DAYS_TO_MATURITY` | Keep shorter-dated warrants longer | Roll earlier to extend maturity |
| `MONITORING__WARRANT_HEALTH__DELTA_MIN` | Tolerate lower directional sensitivity | Trigger earlier on low-delta drift |
| `MONITORING__WARRANT_HEALTH__DELTA_MAX` | Tolerate higher directional sensitivity | Trigger earlier on high-delta drift |

Trend-following baseline profile:

- `MONITORING__MIN_HOLDING_DAYS=7`
- `MONITORING__WARRANT_HEALTH__SPREAD_MAX_PCT=2.5`
- `MONITORING__WARRANT_HEALTH__LEVERAGE_MIN=2.8`
- `MONITORING__WARRANT_HEALTH__LEVERAGE_MAX=8.5`
- `MONITORING__WARRANT_HEALTH__MIN_DAYS_TO_MATURITY=90`
- `MONITORING__WARRANT_HEALTH__DELTA_MIN=0.25`
- `MONITORING__WARRANT_HEALTH__DELTA_MAX=0.80`

This profile is tuned to reduce premature roll churn in persistent trends while still protecting against severe warrant quality drift.

Example:

```dotenv
MONITORING__MIN_HOLDING_DAYS=7
MONITORING__WARRANT_HEALTH__SPREAD_MAX_PCT=2.5
MONITORING__WARRANT_HEALTH__LEVERAGE_MIN=2.8
MONITORING__WARRANT_HEALTH__LEVERAGE_MAX=8.5
MONITORING__WARRANT_HEALTH__MIN_DAYS_TO_MATURITY=90
MONITORING__WARRANT_HEALTH__DELTA_MIN=0.25
MONITORING__WARRANT_HEALTH__DELTA_MAX=0.80
```

### Monitoring KPIs (recommended)

Track these KPIs per approved monitoring run to evaluate parameter fit for trend following:

| KPI | Formula | Why it matters |
| --- | --- | --- |
| `roll_rate` | `len(positions_to_roll) / current_holdings_count` | Detects replacement churn while trend remains intact |
| `sell_rate` | `len(positions_to_sell) / current_holdings_count` | Captures hard exits and trend-break intensity |
| `avg_holding_days_roll` | Mean holding days for rolled positions | Indicates whether rolls happen too early |
| `avg_holding_days_sell` | Mean holding days for sold positions | Distinguishes normal exits from premature exits |

Guardrail suggestions for the baseline profile:

- `roll_rate > 0.20` for 3 consecutive runs -> churn likely too high

### Tuning runbook (one knob at a time)

- Freeze parameters for at least 3-4 weeks (or a statistically meaningful number of runs).
- Review KPIs weekly and compare against guardrails.
- If churn is too high, first increase `MONITORING__WARRANT_HEALTH__DELTA_MAX` by `+0.05` (cap at `0.90`).
- If churn remains elevated after the prior step, increase `MONITORING__MIN_HOLDING_DAYS` by `+2`.
- If risk is too high (positions held too long in degraded state), decrease `MONITORING__WARRANT_HEALTH__DELTA_MAX` by `-0.05`.
- If degraded warrants are held too close to expiry, increase `MONITORING__WARRANT_HEALTH__MIN_DAYS_TO_MATURITY` by `+15`.
- After each single change, run at least 2 weeks before further adjustments.
- Record each change with timestamp, rationale, and expected KPI impact.

## ROLL workflow and manual approval

- Monitoring emits `positions_to_roll` when action resolves to ROLL candidate.
- Stage page shows trend status and warrant health separately for each row.
- In HITL mode, no replacement trade is executed before human approval.
- Replacement warrant discovery and final roll selection happen downstream in `warrant_selection`.

## Bug fixes (2026-06-22)

**Issue:** Monitoring reported incorrect free slot counts and incorrectly counted zero-quantity positions as active holdings.

**Root causes:**

1. No-holdings path computed `free_positions = min(candidates, max_positions)` instead of `max_positions`
2. Holdings loader included positions with quantity ≤ 0, inflating the held count
3. Portfolio max positions was hardcoded to global settings, ignoring execution config overrides

**Resolution:**

- `_portfolio_max_positions()` resolver in orchestrator honors execution-level `config_overrides.portfolio.max_positions`
- Holdings fetch skips all zero-quantity or negative-quantity positions
- No-holdings case now correctly returns `free_positions = max_positions`
- All 3 fixes validated by new integration tests

## Known limitations / TODO

- **Re-entry prevention from history**: virtual-depot SELL transactions are queried and
  recently sold underlyings are excluded for `re_entry_prevention_days`; real-depot
  transaction history is not available through the current data path.
- **Real depot held-since quality**: real depots use `held_since_date` from `finance.depot_snapshots`; if upstream snapshots provide `null`, held-since remains unavailable.
- **Roll approval controls**: ROLL recommendations are approved at stage level (no per-row accept/reject yet).
