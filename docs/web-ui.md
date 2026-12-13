# Web UI Spec — HITL Review Interface

## Purpose

The web UI is the human-in-the-loop (HITL) interface for the Alpha Agents investment pipeline. It covers two areas:

1. **Quant System management** — create, configure, edit, and delete named investment strategies, each associated with a depot.
2. **Execution management** — start a pipeline run for a Quant System, inspect each stage's output, and decide to approve (advance) or restart from any earlier stage.

It is implemented as FastAPI + Jinja2 + HTMX + Bootstrap 5 (see ADR-008, ADR-010).

---

## Application layout

Every page shares a base template with:

- **Top navbar**: app name, link to Quant Systems list, current execution ID (if on an execution page), **FinHub API status dot** (see below), light/dark theme toggle
- **Left sidebar** (execution pages): pipeline progress indicator showing all 8 stages with status badges (pending / running / awaiting review / approved / error). Clicking a completed stage navigates to its review page.
- **Main content area**: page-specific content

### Locale Formatting

Currency and percentage displays use the shared locale-aware formatters. Configure
`CURRENCY_LOCALE` in `.env` (default `de_DE`; for example `en_US` for US separators and currency
placement). Jinja templates use the `eur`, `usd`, and `pct` filters; browser-side capital inputs
use the same locale for display and parsing.

### Template Organization

Use a two-level partial strategy to keep templates understandable as the UI grows:

- **Global partials**: `app/templates/partials/`
  - Place fragments reused across multiple features/pages (for example: action bar, shared chart panel, stage sidebar progress).
- **Feature-local partials**: `app/templates/<feature>/partials/`
  - Place fragments used only inside one feature area.
  - Current examples:
    - `app/templates/stages/partials/` for stage-only fragments (such as HTMX-polled stage body fragments)
    - `app/templates/quant_systems/partials/` for quant-system form fragments

Rules of thumb:

1. Start local: create a partial in the feature folder first.
2. Promote to global only when the same fragment is used by 2+ feature areas.
3. Keep include paths explicit (for example `partials/...` vs `stages/partials/...`) to make ownership obvious during reviews.

---

## Quant System management

### QS List — `GET /quant-systems`

Lists all Quant Systems in reverse creation order with name, depot, indices, capital, and status badge.

### New QS — `GET /quant-systems/new` / `POST /quant-systems`

Wizard form with the following fields (in order):

| Field | Type | Notes |
| ----- | ---- | ----- |
| Name | Text | User-defined strategy name |
| Indices | Multi-checkbox | Canonical values (for storage/pipeline) with backend-provided display labels (for UI), e.g. `NASDAQ100` shown as `Nasdaq 100` |
| Depot | Select | Real Comdirect depots (from `finance.depot_snapshots`) or virtual paper-trading depots |
| Capital (EUR) | Number | `min=10000`, `step=1`; **auto-populated** when a real depot is selected (see below) |

Index labels are centralized in the backend route (`app/routes/quant_systems.py`) via a single value->label mapping and reused by New/Edit/List views.

**Depot capital auto-calculation**: selecting a real depot triggers `GET /quant-systems/depot-capital/{depot_id}` via JavaScript `fetch()`. The endpoint returns `{"capital_eur": <total>}` where total = sum of position `current_value` fields from the latest `finance.depot_snapshots` plus the newest EUR balance for Verrechnungskonto and, when present, Girokonto and Tagesgeld PLUS-Konto (joined by `account_name` and selected by `account_type`). Verrechnungskonto is required; optional accounts without balance records are treated as absent, but their recorded balances must be valid. Unchanged account balances may have older timestamps. The result is populated into the capital input with a "(auto-calculated from depot)" hint; the value remains editable.

A virtual depot can be created inline via HTMX without leaving the form.

### Edit QS — `GET /quant-systems/{qs_id}/edit` / `POST /quant-systems/{qs_id}`

Same fields as the New form plus a **Status** select (`draft`, `active`, `paused`, `archived`). The depot capital auto-fetch also applies here when changing the depot selection.

### Delete QS — `POST /quant-systems/{qs_id}/delete`

Confirmation dialog via `onsubmit`. Redirects to the list on success.

---

## Pages

### 1. Execution List — `GET /quant-systems/{qs_id}/executions`

Lists executions for one Quant System in reverse chronological order.

**Content:**

| Column | Description |
| ------ | ----------- |
| Execution ID | Short UUID, links to `GET /quant-systems/{qs_id}/executions/{execution_id}` |
| Started | Timestamp |
| Indices | e.g. `DAX, MDAX` |
| Status | `running` / `awaiting review` / `complete` / `error` |
| Current stage | Name of the stage currently awaiting review or running |

**Actions:**

- **New execution** button → starts a pipeline execution for the current Quant System

---

### 2. New Execution — `POST /quant-systems/{qs_id}/executions`

Starts a new execution using the selected Quant System snapshot (`indices`, `capital_eur`, `config_overrides`). On success, redirects to `GET /quant-systems/{qs_id}/executions/{execution_id}`.

**Fields:**

| Field | Type | Default | Description |
| ----- | ---- | ------- | ----------- |
| HITL mode | Toggle | On | If off, approvals are skipped and stages auto-advance |

---

### 3. Execution Detail — `GET /quant-systems/{qs_id}/executions/{execution_id}`

Redirects to the review page for the current stage (`GET /quant-systems/{qs_id}/executions/{execution_id}/stages/{current_stage}`).

---

### 4. Stage Review Pages — `GET /quant-systems/{qs_id}/executions/{execution_id}/stages/{stage_name}`

One page per pipeline stage. Each page follows the same structure:

1. **Stage header**: stage name, status badge, timestamp
2. **Summary panel**: stage-specific data table or key metrics (rendered server-side)
3. **Chart panel**: Lightweight Charts v4 fragments, loaded on demand via `fetch()` / HTMX swaps
4. **Action bar**: Approve button + Restart dropdown (always at the bottom)

Stage-specific content is described below.

---

#### 4.1 Universe — `/stages/universe`

**Summary table**: one row per resolved index.

| Column | Description |
| ------ | ----------- |
| Index | e.g. `DAX` |
| Tickers resolved | Count |
| Tickers (sample) | First 5 symbols |
| Resolution source | `FastAPI` or `Wikipedia fallback` |
| Failures | Count of symbols that could not be resolved |

No charts.

**ADR warrant availability** (see ADR-012): for members flagged as ADRs, an **ADR Warrants** badge shows whether comdirect carries an uncapped CALL warrant — `available` (green) / `none` (yellow) / `override ✓` (a manual ISIN override is active). Non-ADR rows show `—`. The scan runs incrementally after universe resolution (only ADR ISINs that are unknown or > 30 days old), with progress shown on the page. Rows with `none` expose an inline input to set an **override underlying ISIN** (e.g. the EUR-listed stock for a USD ADR) used for warrant lookup only; overrides persist globally by ISIN.

**User actions at approve:** optionally set or clear ADR ISIN overrides (persisted globally; see ADR-012).

---

#### 4.2 Research — `/stages/research`

**Summary table**: one row per ticker.

| Column | Description |
| ------ | ----------- |
| Ticker | Symbol |
| Bars fetched | Number of OHLCV bars |
| Date range | First → last bar date |
| Status | `ok` / `partial` / `missing` |

Tickers with `missing` data are highlighted. No charts (universe is too large to chart per-ticker at this stage).

**User actions at approve:** none.

---

#### 4.3 Stock Selection (Screening) — `/stages/screening`

**Summary**: `{N} stocks selected from {universe_size} universe` with scoring details.

**All-stocks table**: every ticker that passed the pre-filter is shown, initially sorted by the configured ranking metric (TSI by default). Selected tickers are highlighted; their `#` rank follows the configured selection order. Click a metric header to sort by another displayed value. Columns:

| Column | Description |
| ------ | ----------- |
| `#` | Rank among selected tickers in configured metric order (`—` for non-selected) |
| Symbol | yfinance symbol |
| Name | Company name |
| ISIN | Identifier |
| TQ | Primary Trend Quality score (60-bar R² × slope / ATR) |
| TQ-20 | Short-window Trend Quality (20-bar) |
| TSI | True Strength Index value |
| ST / E20 / ADX / TSI↑ / E50 | Per-policy pass/fail badges (green ✓ / red ✗); TSI↑ indicates a positive five-bar TSI slope |
| Signal | Recent trend-state signal from the screening state machine: **NEW** (green, fresh signal with 5-bar stickiness) / **HOLD** (yellow, still in trend) / **BREAK** (red, active exit event shown for up to 5 bars including the event bar) / — |
| 1W / 2W / 4W | Rank change vs those historical bar lookbacks, using the configured ranking metric (▲/▼/▶/—) |

Clicking a ticker row calls `GET /quant-systems/{qs_id}/executions/{execution_id}/charts/screening/{ticker}` via `fetch()` and swaps the chart panel inline.

**Display filters** (above the table):

- **All**, **NEW**, **HOLD**, **BREAK**, and **—** (no signal) are checked initially. **Selected Entry Candidates** is unchecked initially.
- Checked signal filters show rows with the corresponding signal. Checking **Selected Entry Candidates** additionally shows every row in the screening shortlist (`SelectionResult.selected`), even if its signal filter is unchecked. Rows matching any checked filter remain visible.
- Checking **All** shows every row and checks all signal filters; it does not change **Selected Entry Candidates**. Unchecking any signal filter or **Selected Entry Candidates** automatically unchecks **All**. Unchecking **All** leaves the individual filters unchanged, so uncheck the unwanted signal filters to see only selected candidates.
- These filters affect only the table display, not the shortlist or later pipeline stages. Monitoring can further exclude shortlisted candidates, for example when they are already held.

**Stock chart** (loaded on demand, powered by Lightweight Charts v4):

- Candlestick chart with up to 4 years of OHLCV data
- **Time range selector**: 3M / 6M / 1Y (default) / 3Y
- **Overlay indicators** (toggle buttons): EMA 20 (blue, default on), EMA 50 (orange), SMA 200 (purple), SuperTrend (green/red segments)
- **ADX sub-pane** (toggle, default on, synchronized scroll/zoom): ADX line (gold), +DI (green), −DI (red), threshold line at `min_adx` (default 20, dashed, lineWidth=2)
- **Chart preferences**:
  - Time range, overlay indicators, and ADX selections update immediately and stay selected when switching between stocks or the market-regime index on the current page.
  - Controls and pane layout use the saved settings before chart creation; indicator series start with their saved visibility, avoiding a flash of default settings.
  - Preferences are kept in page memory only, not in the execution's policy configuration or browser storage. Reloading or leaving the page restores the initial defaults: 1Y, EMA20 on, other stock overlays off, and ADX on. Warrant charts are unaffected.
- **Policy signal markers** on the price chart: green ▲ NEW when the NEW group first passes after failing; red ▼ BREAK when the active BREAK group passes while the ticker is in trend. BREAK does not require a new false-to-true edge and can therefore occur on the bar immediately after NEW. Markers are computed server-side over the full 1460-bar history, respecting the current `config_overrides.screening` policy configuration.
- **Indicator hover readout**: hovering a candle shows EMA20/EMA50/SMA200, SuperTrend, ADX, +DI/−DI, TSI rising/falling and strict comparisons against the configured entry and break thresholds, TQ-60/TQ-20 values, and trend-policy states. TSI threshold comparisons are shown even when their rules are disabled; they are not overall NEW/BREAK signals. States that differ from the previous candle are marked `changed`.
- **Market regime line is clickable**: clicking it loads the corresponding index candle chart in the same right-side panel.
- **Index chart behavior (regime click path)**:
  - NEW/BREAK markers are hidden.
  - TQ regression overlays are available and limited to trailing windows only:
    - `TQ-20 LR` = linear regression over the last 20 bars
    - `TQ-60 LR` = linear regression over the last 60 bars
  - These LR overlays are shown only for index charts, not for normal per-ticker charts.
- The Screening market-regime alert shows **Bullish breadth**, the equal-weight average of the universe percentages with SuperTrend Long and EMA20 > EMA50. Its expandable details show those two components and ADX > 20 separately; ADX is direction-neutral and is not included in the bullish breadth score.
- The separate **Market gate** alert shows 🟢 open, 🔴 blocked, or ⚪ disabled on a matching green, red, or grey background, plus the benchmark name, latest benchmark bar date, and any blocking reasons. The latest bar can be intraday and is not refreshed in later stages.
- All indicators computed server-side with TA-Lib

**Screening policies panel** (above action bar):

- **Selection**: rank NEW-rule candidates by TSI (default), TQ-60, or TQ-20, and set a positive Top N limit (default 20). Both values are persisted to `config_overrides.screening` for the current run.
- **Market gate**: independently enable blocking on bearish benchmark SuperTrend (on by default) and red market regime (off by default). Missing data for an enabled condition blocks entries. The settings apply when Screening is re-run; see [Market gate](agents/screening.md#market-gate).
- Two framed rule groups shown side-by-side:
  - **NEW** (entry detection): SuperTrend bullish, EMA20 rising, ADX > `min_adx`, ADX rising, optional TSI rising (positive slope over the latest five valid bars), Price > EMA50, optional TQ-60 > threshold, optional TQ-20 > threshold, plus `Minimum of selected` (k-of-n threshold; empty = all selected)
  - **BREAK** (exit detection): SuperTrend bearish, EMA20 falling (`EMA20[t-2] > EMA20[t-1] > EMA20[t]`), ADX < `min_adx`, ADX falling, optional TSI falling (NOT TSI rising), Price < EMA50, plus `Minimum of selected` (k-of-n threshold; empty = all selected)
- **Apply & Re-run** button — re-runs screening with updated policy config without creating a new run. Uses the shared `partials/apply_rerun_btn.html` partial. Default variant is `primary`; optional variants are `outline-primary`, `secondary`, and `outline-secondary`.
- Policy state is persisted to `config_overrides.screening` in the run document

**User actions at approve:** the selection advances to monitoring.

---

#### 4.4 Monitoring — `/stages/monitoring`

The market-gate alert repeats the status and blocking reasons. A blocked gate removes
new entry candidates but does not change SELL, KEEP, or ROLL classifications.

**Summary cards** include `Max. positions`, `Current positions`, `Sell`, `Roll`, `Keep`, `Free now`, and `Entry candidates` on the left, with `Total NAV`, `Held positions`, and `Free cash` aligned right. The three monetary cards show each amount's share of Total NAV. Held positions value is Total NAV minus available cash. Held warrant quantities are shown as whole units with dot thousands separators.

Negative `Free cash` is a valid debit balance and reduces Total NAV. Its amount and
displayed NAV percentage are red, retaining their minus signs; the card border and
`of NAV` label keep their existing styling. Percentage color follows the unrounded
cash balance, so a small negative share remains red even when displayed as `-0,0%`.
Zero and positive amounts keep their normal color, and unavailable values remain
unchanged. NAV shares and position weights require positive NAV; with negative cash,
held positions can together exceed 100% of NAV.

The `Held positions` card includes two small lines, `Previous close` and `Since buy`, showing each aggregate absolute change with its EUR symbol alongside its relative percentage, summed across keep, sell, and roll holdings. A filled circular diagonal arrow, spaced slightly from both values, sits between the amount and percentage: up-right green for gains and down-right red for losses. Both values use quantity-weighted current bid prices, matching the position performance columns and bid-valued NAV; no ask is required. The daily change recovers the provider's previous close from the saved percentage change, not a separate previous bid; its percentage is measured against aggregate previous-close value. The since-buy change subtracts the average purchase price; its percentage is measured against aggregate purchase cost. A change shows an unavailable value if any holding lacks its required price, quantity, or EUR quote currency; an empty depot shows zero.

The held value remains the card's primary amount; its label and NAV share occupy one
muted line, followed by the two small change lines. There are no separate performance cards.
The template derives the changes from the stored position snapshots without additional
API requests or persisted summary fields:

- `Previous close`: absolute change is the sum of `quantity * current_price * pct_change_from_prev_close / (100 + pct_change_from_prev_close)`; percentage is that sum divided by aggregate previous-close value. Requires a previous-close percentage greater than -100 for every holding.
- `Since buy`: absolute change is the sum of `quantity * (current_price - buy_price)`; percentage is that sum divided by aggregate purchase cost. Requires a purchase price for every holding.

These amounts represent price changes on currently held units, not realized account
returns; they exclude cash movements and transaction fees.

If NAV is incomplete, an alert lists the affected held-warrant quote or cash valuation errors.

**Summary intent:**

- `Free now` reflects current run capacity (`max_positions − current_holdings + confirmed_sells`)
- Confirmed SELL positions are already included in `Free now`; there is no separate projected capacity card

**Unresolved mapping warning:**

- If held warrants cannot be mapped to an underlying, a warning block is shown with unresolved WKNs.
- Those rows are kept as a safe default and BREAK evaluation is skipped.

**Section layout:**

1. **Exit signals** table (`positions_to_sell`): SELL rows with rationale.
2. **Roll recommendations** table (`positions_to_roll`): ROLL candidate rows from monitoring classification.
3. **Incumbent positions (keep)** table (`positions_to_keep`): HOLD rows with rationale.
4. **Entry candidates** table: all eligible new-entry candidates in screening rank order (not capped to `free_positions`; the slot cap is applied downstream in warrant selection with backfill).

All four tables include a rank column immediately after `Underlying name`. Its heading
uses the execution's screening `Rank candidates by` setting: `TSI rank`, `TQ-60 rank`,
or `TQ-20 rank` (falling back to the configured screening default when no override exists).
Ranks compare all successfully evaluated screening stocks, including those that fail
entry policies or fall outside the selected shortlist. Higher metric values rank first;
equal values share a rank, with subsequent ranks skipped (1, 2, 2, 4).
Skipped stocks with placeholder scores, missing/non-finite metric values, and holdings
outside the screened universe show a dash. Hovering anywhere in a rank cell or focusing
it with the keyboard reveals a Bootstrap tooltip with the metric name and value to
three decimals. Tooltips render outside the scroll area to avoid clipping.
Ranks are derived from this execution's stored screening snapshot, not fetched again or
persisted in monitoring output. They are advisory and do not change SELL/ROLL/KEEP,
entry eligibility or replacement decisions. SELL, ROLL, and KEEP rows are displayed in
ascending numeric rank order (1 = strongest), with unranked holdings last and ties
retaining their original relative order. ENTRY candidates preserve screening's
strongest-first order. Sorting is presentation-only and does not mutate stored stage
results. Unlike screening's shortlist numbering, these ranks use one shared
universe-wide pool.

The four tables share one fixed column layout so rank headers and values align
strictly across sections, including ENTRY. Rank headers and cells have extra right
padding to separate them from Warrant WKN. Tables keep a minimum readable width and
scroll horizontally within the existing review area on narrow screens.
The `Invested Weight` and `Portfolio Weight` headers wrap over two lines to preserve
the existing weight-column widths.

| Column | Description |
| ------ | ----------- |
| Symbol | Underlying symbol |
| Underlying name | Canonical display name (prefer universe-by-ISIN; fallback cache name) |
| `<metric> rank` | Shared screening-universe rank (1 = strongest); tooltip shows the underlying metric value |
| Warrant WKN | Held warrant |
| Qty | Held warrant units from the depot snapshot |
| Held since | Held-since date from latest depot snapshot position; for virtual depots, fallback to recent BUY transaction when snapshot value is missing |
| Invested Weight | Current bid-valued position amount (`quantity × bid`) as a percentage of held investments, excluding cash; unavailable when bid, EUR quote, or invested value is missing |
| Portfolio Weight | Current bid-valued position amount (`quantity × bid`) as a percentage of Total NAV, including cash; unavailable when bid, EUR quote, or NAV is missing |
| Buy (EUR) | Average buy price of the current position |
| Current (EUR) | Current warrant bid price from the snapshot |
| Change vs. Previous Close (%) | Warrant's percentage change since previous close, calculated from the current bid and `market_data.prev_close` in the `/v1/warrants/{isin}` snapshot; green if positive, red if negative |
| Perf % | Position performance percentage (`(current - buy) / buy * 100`), green if positive else red |
| Action | `SELL` (red), `ROLL` (blue), or `HOLD` (green) |
| Details | Snapshot metrics: spread, leverage, delta, days to maturity, monitoring score |
| Reason | Human-readable decision reason string |
| Trend status | User-facing trend state: `trend intact`, `trend degraded: <reason>`, `trend degraded: <reason> (+N)`, `no signal, last BREAK X bars ago`, or `no screening signal` |
| Warrant health | Health status derived from monitoring checks: `healthy`, `degraded` (+ detail), or `unknown` |

Hovering a degraded Trend status badge lists all selected BREAK conditions that
were met, including TSI falling. When saved BREAK-event details are available,
the reasons refer to the BREAK candle, not the latest candle. Older results use
matching conditions from the latest saved Screening evaluation and identify that
source for previous-bar BREAKs. A page refresh also enriches older, bare
`trend degraded` rows from saved Screening data without rerunning stages or
changing decisions. If no matching conditions are available, the tooltip says
`BREAK reasons unavailable`.

Entry-candidate columns:

| Column | Description |
| ------ | ----------- |
| Symbol | Underlying ticker |
| Underlying name | Name from screening universe |
| `<metric> rank` | Same universe-wide rank and metric tooltip as the held-position tables |

**User actions at approve:**

- Monitoring decisions are accepted at stage level in HITL mode.
- Entry candidates and roll intents then advance to warrant selection.

**Warrant health thresholds panel** (above action bar):

- Six numeric inputs pre-populated from persisted `config_overrides.monitoring.warrant_health` (falling back to `.env` / `MonitoringSettings` defaults):
  - Max spread % (default 2.5)
  - Leverage min / max (defaults 3.0 / 8.0)
  - Delta min / max (defaults 0.3 / 0.7)
  - Min days to maturity (default 60)
- **Apply & Re-run** button — persists values to `config_overrides.monitoring.warrant_health` and restarts the monitoring stage. Values survive page refreshes and carry over to subsequent executions.
- The button uses the shared `partials/apply_rerun_btn.html` partial (same component as the Screening stage). Default variant is `primary`; optional variants are `outline-primary`, `secondary`, and `outline-secondary`.

---

#### 4.5 Warrant Selection — `/stages/warrant_selection`

**Summary**: `{N} new entries · {Y} rolls · {Z} kept (replacement worse) · {K} skipped. Click a row to see top-3 alternatives.` Skipped underlyings are listed as `SYMBOL - underlying name - reason` (e.g. `ROP - Roper Technologies - all candidates above configured spread cap`).

While the stage is running, separate entry/challenger and roll-search progress phases
show completed lookups, total lookups, and active underlying symbols. Failed lookups
also count as completed. With zero free slots, eligible momentum challengers can still
be searched for advisory comparison, while roll searches continue independently.
A blocked market gate suppresses ordinary entries but not advisory challenger or roll
searches. The review page warns when entries are blocked. Restarting from Warrant
Selection clears previous progress.

The review summary shows qualifying advisory challengers and the weakest ranked
KEEP/ROLL benchmark, using the execution's configured TSI/TQ-20/TQ-60 Monitoring
ranking. Missing valid incumbent ranks produce a warning; missing Screening entry
shortlist membership alone is not a missing Monitoring rank. The shortlist stays
within the current screened top-N eligible entry pool. Neither minimum metric deltas
nor momentum replacements are enabled.

Additional suitable warrants appear as `CHALLENGER` rows in the main entry table,
with the same top-3 detail interaction. Warrants already selected as ordinary entries
appear only once, as `ENTRY`. The `#` column remains the Screening shortlist row
number; it is not the Monitoring rank used for challenger eligibility. Advisory rows
do not create extra portfolio buys.

**Split-panel layout:**

Left side (55% width), **two stacked tables** sharing an identical column set and
fixed column widths (`<colgroup>` + `table-layout:fixed` for strict visual alignment
between the two tables):

**Rolls table** (rendered first, only when roll candidates exist):

| Column | Description |
| ------ | ----------- |
| `#` | Always `—` (roll candidates aren't part of the screening rank order) |
| Type | `ROLL` (incumbent, muted, not clickable), `NEW` (replacement, clickable), or `SELL` (no suitable replacement, clickable) |
| Underlying | Symbol + company name when available, including SELL rows |
| Analyzed | Number of warrant details fetched and scored (blank on the `ROLL` row) |
| WKN / ISIN | Warrant identifiers |
| Strike / Maturity | Populated for both incumbent and replacement, enabling direct before→after comparison |
| Spread / Lev / Delta / Score | Same metrics as the Entries table |

Each roll candidate renders as two stacked rows: `ROLL` (incumbent) directly above `NEW`
(replacement), with a green `▲ {delta}` score badge on the `NEW` row when a replacement
was selected. `SELL` candidates (no replacement cleared `roll_min_improvement`, default
`0.10`) render as a single row followed by a muted italic explanation row.

Only the `NEW` and `SELL` rows are clickable — they use the identical
`loadWarrantDetailPanel()` mechanism as Entries rows, so clicking shows the top-3
alternatives analyzed for that underlying in the right-hand panel (for `SELL` rows this
makes visible that every searched alternative scored worse than the incumbent). The
`ROLL` (incumbent) row is informational only.

**Entries table** (rendered below Rolls): one row per underlying, ordered by screening
rank using the configured metric (TSI, TQ-60, or TQ-20), best first. Rank numbers match
the Screening table and retain gaps when monitoring excludes an underlying or no
suitable warrant is found. Rank 1 precedes rank 2 (descending screening metric,
ascending rank number). Warrant scores do not reorder underlyings; the downstream
portfolio and execution stages preserve the entry order for BUY priority.

| Column | Description |
| ------ | ----------- |
| `#` | Screening rank |
| Type | `ENTRY` |
| Underlying | Symbol + company name |
| Analyzed | Number of warrant details fetched and scored |
| WKN | Best warrant WKN |
| ISIN | Best warrant ISIN |
| Strike | Strike price |
| Maturity | Maturity date |
| Spread | Bid-ask spread % |
| Lev | Leverage ratio |
| Delta | Option delta |
| Score | Composite score in [0, 1] |

Right side — two vertically stacked panels:

**Top-3 detail panel** (top-right, ~42% height):

- Shown when a row in the main table is clicked
- Displays a header: `{N} warrants analyzed — top {M} shown`
- Table with the top-3 warrants by score: WKN, ISIN, Strike, Maturity, Spread, Lev, Delta, Score
- Clicking a row in this panel loads both the underlying and selected warrant charts independently

**Charts** (bottom-right, remaining height): the chart area is split equally into
underlying (left) and selected warrant (right), with independent ranges. On narrow
screens the table/detail layout and the two charts stack vertically.

**Underlying stock chart**:

- Candlestick chart powered by Lightweight Charts v4
- EMA 20/50, SMA 200, SuperTrend
- NEW/BREAK policy signal markers on price candles (computed server-side from active screening policy config)
- Hovering a candle shows its EMA20/EMA50/SMA200, SuperTrend, ADX, +DI/−DI, TSI, TQ-60/TQ-20 values and trend-policy states. States that differ from the previous candle are marked `changed`.
- **Orange dashed horizontal line** at the selected warrant's strike price (labelled "Strike")
- **Orange arrow marker** at the maturity date (labelled "Expiry")
- Time range selector: 3M / 6M / 1Y (default) / 3Y
- Loaded via `GET /quant-systems/{qs_id}/executions/{execution_id}/charts/warrant_selection/{ticker}?strike={n}&maturity={date}&chart_symbol={sym}`. For ISIN-override underlyings (ADRs), `chart_symbol` plots the override underlying in its native currency so candles and the strike line share one currency (no FX); the strike filter itself is anchored to the override quote's last/current price or, if absent, the bid/ask midprice. Otherwise the underlying symbol is charted.

**Selected warrant chart**:

- Traded-price candlesticks from FinHub, without underlying trend indicators.
- Independent range selector: **3M** (default, three calendar months, daily),
  **4W** (28 calendar days, daily), **2W** (14 calendar days, hourly).
- Requests `GET /v1/history/{identifier}` using the warrant ISIN (WKN fallback),
  `id_notation=preferred_id_notation_life_trading`, explicit `start`/`end`, and
  `interval=day` or `hour`. The selected period is retained when switching warrants.
- Shows the returned WKN, currency, and trading venue. Timezone-free hourly
  timestamps are interpreted as Europe/Berlin; intraday chart times display in UTC.
- WKN, currency, traded-price source, venue, and candle interval share a single header
  line; long titles truncate with the full text available on hover.
- Candle hover shows the date (and UTC time for hourly candles) plus open, high, low,
  and close prices. The tooltip flips at chart edges and stays inside the chart,
  matching the underlying chart's indicator tooltip positioning.
- Shows available history without filling missing candles. Empty/error states retain
  period controls and do not block the underlying chart. Obsolete requests are canceled.
- Loaded independently via
  `GET /quant-systems/{qs_id}/executions/{execution_id}/charts/warrant_price/{identifier}?range={3M|4W|2W}`.

Below the split panel — **maturity, strike, and filter controls**:

- Min maturity (months), Max maturity (months), and a read-only Target maturity field
- Strike min factor, Strike max factor, and a read-only Target strike factor field
- **Filter** section: `Max spread %` (hard spread cap) and `Min score`, side by side
- Default filter window: **9–15 months**
- Default primary strike window: **0.90–1.05 × current price**
- Default max spread: **2.0%**; default min score: **0.0**
- Target maturity shown in UI equals midpoint `(min + max) / 2` and matches the days-to-expiry scoring target used during selection
- Target strike factor shown in UI equals midpoint `(min_factor + max_factor) / 2`
- Clicking **Apply & Re-run** restarts from warrant selection with the updated maturity window
- The button uses the same shared `partials/apply_rerun_btn.html` component as Screening and Monitoring (default `primary` variant)

**User actions at approve:** selected warrants advance to portfolio construction; confirmed roll replacements (`roll_selected`) advance as paired incumbent SELL/replacement BUY trades, while retained roll rows remain protected from closure.

---

#### 4.6 Portfolio Construction — `/stages/portfolio`

**Summary** shows current NAV, free cash, expected net SELL proceeds, cost reserve, and the standard BUY budget. Action rows are proposed at this stage and may be rejected by Risk.

**Action tables** span the content width and appear in execution order:

1. **SELL plan**: trend-break `SELL` rows first, other planned closes next, then `ROLL/SELL` incumbents. Each row shows its action reason, held units, current bid, current NAV weight, and gross proceeds estimate; `Qty to sell` precedes `Gross proceeds`. SELL reasons combine Monitoring trend and warrant-health information, with roll context where relevant. The summary's expected net SELL proceeds incorporates estimated fees and slippage.
2. **BUY plan**: `ROLL/BUY` replacement rows first, then new-entry `BUY` rows. Rows show target weight, current ask, estimated whole-unit quantity, estimated purchase cost, and a final reason from Warrant Selection. `Qty to buy (est.)` precedes `Est. purchase cost`, followed by the BUY rationale; the BUY budget remains in the summary above the table. Entry and roll rows share `Held since`, which reads `Next business day (planned)`; this is not a confirmed execution or fill date. Actual fills may differ.
3. **KEEP**: all current holdings not scheduled to close or roll, with held units, current bid, market value, current NAV weight, and a Monitoring reason such as `Trend intact; warrant healthy`.

Roll SELL and BUY rows share the underlying symbol and are treated as an atomic pair by Risk. Badges distinguish `SELL` / `ROLL/SELL` (red), `ROLL/BUY` / `BUY` (green), and `KEEP` (gray). All three tables share the same first six column headings and widths through `Weight`, then use action-specific columns.

**Portfolio weight chart** (rendered on page load, not on-demand):

- Donut chart: each new position as a segment, labelled by underlying ticker
- "Existing" and "Close" shown as summary segments for context

**User actions at approve:** none (no position-level overrides at this stage — use the warrant stage to remove positions).

---

#### 4.7 Risk — `/stages/risk`

**Summary**: Approved and rejected planned BUY notionals, plus warnings for existing
positions or sector exposures that exceed their limits.

**Position review table**:

| Column | Description |
| ------ | ----------- |
| Underlying | Underlying symbol |
| Name | Underlying display name |
| Warrant WKN | WKN of the planned warrant |
| Action | `BUY` or `ROLL BUY` |
| Status | Approved or rejected |
| Notional | Planned EUR BUY amount |
| Note | `risk_notes` value from `RiskAssessment` |

The right side shows a projected sector-allocation donut and position-weight bars with the
per-position limit marked. Both include cash and reflect approved trades, planned closes,
and roll outcomes; rejected BUYs are excluded. Existing holdings or sector exposures above
configured limits remain visible as warnings. The donut uses independently interactive SVG
sector segments. Hovering or keyboard-focusing a sector legend row or segment opens one
tooltip listing the underlying names, symbols, and warrant WKNs in that sector. On the
donut, the tooltip follows the mouse pointer and flips near viewport edges; keyboard focus
anchors it beside the chart. Escape, scrolling, or resizing dismisses segment tooltips.
Legend tooltips remain anchored to their rows. Position bars show the underlying symbol
and name plus the warrant WKN.

The Risk form edits the position-cap multiple and sector cap (% NAV). **Apply & Re-run**
persists values in `config_overrides.risk` for this execution and reruns Risk. Rejected orders
cannot be manually overridden.

**User actions at approve:** approve the risk assessment or restart Risk after changing limits.

---

#### 4.8 Execution — `/stages/execution`

**Summary**: `{buys} buy orders, {sells} sell orders. Estimated total: {EUR} deployed.`

A `DRY RUN` badge is shown prominently if `execution_dry_run=True`.

**Order table**: one row per order.

| Column | Description |
| ------ | ----------- |
| Action | `BUY` (green) / `SELL` (red) badge |
| Instrument | Name, WKN, ISIN |
| Quantity | Number of units |
| Limit price (EUR) | Suggested limit based on last ask (buy) or bid (sell) |
| Estimated value (EUR) | Quantity × limit price |
| Exchange | Venue for placement |

**Skipped positions** (below main table): compact list of positions already at target (no trade needed).

**Footer totals**: total buy value, total sell value, net capital change.

**User actions at approve:**

- Button label: **"Mark as placed"** (not "Approve") — explicitly signals the user has manually placed the orders in Comdirect
- On confirm: pipeline run is marked `complete` in MongoDB Atlas

---

## HITL interaction model

### Approve flow

```text
User clicks "Approve" →
  POST /quant-systems/{qs_id}/executions/{execution_id}/stages/{stage_name}/approve
  → orchestrator advances pipeline to next stage
  → next stage runs synchronously (or queued if long)
  → redirect to GET /quant-systems/{qs_id}/executions/{execution_id}/stages/{next_stage}
```

For the screening stage, the POST body includes the list of tickers to carry forward (from the checkboxes). Same for warrant selection.

### Restart flow

The action bar includes a **"Restart from..."** dropdown listing all earlier stages. Selecting a stage and clicking Restart rewinds the pipeline to that stage and re-runs it.

```text
User selects "Restart from: screening" →
  User clicks "Restart" →
  POST /quant-systems/{qs_id}/executions/{execution_id}/stages/{stage_name}/restart
  Body: { from_stage: "screening" }
  → orchestrator rewinds pipeline to the named stage and re-runs
  → redirect to GET /quant-systems/{qs_id}/executions/{execution_id}/stages/screening
```

Config overrides are stored per execution in MongoDB Atlas under the execution document and do not affect global defaults (`.env` remains the source of truth).

### Config override parameters per stage

Each restart form shows only the parameters relevant to the stage being re-run. All other config values are carried forward unchanged from the original execution.

| Stage | Editable parameters |
| ----- | ------------------- |
| Universe | Indices (multi-checkbox: DAX, MDAX, SDAX, TecDAX) |
| Screening | `stock_selection_top_n`, `stock_selection_min_adx`, `stock_selection_allow_starting_trends` |
| Warrant selection | Min/Max maturity (months), Min/Max strike factor, `Min score`, `Max spread %` |
| Portfolio | `portfolio.max_positions` and `portfolio.slippage_bps` are set on the Quant System; quote max age is an application setting (72-hour default) |
| Risk | Position-cap multiple and sector cap (% NAV), persisted in `config_overrides.risk`; position count remains shared with Portfolio |
| Execution | `execution_dry_run`, `execution_min_trade_eur`, `execution_order_type` |

The Research stage has no editable parameters — restarting from Research simply re-fetches OHLCV data with the same universe.

Config overrides are merged with the current execution config and stored in MongoDB Atlas under the execution document. They do not modify the global config.

---

## Route table

| Method | Path | Description |
| ------ | ---- | ----------- |
| `GET` | `/quant-systems/{qs_id}/executions` | Execution list page |
| `POST` | `/quant-systems/{qs_id}/executions` | Create and start a new execution |
| `GET` | `/quant-systems/{qs_id}/executions/{execution_id}` | Redirect to current stage review |
| `GET` | `/quant-systems/{qs_id}/executions/{execution_id}/stages/{stage}` | Stage review page |
| `POST` | `/quant-systems/{qs_id}/executions/{execution_id}/stages/{stage}/approve` | Approve stage; advance pipeline |
| `POST` | `/quant-systems/{qs_id}/executions/{execution_id}/stages/{stage}/restart` | Restart from a named stage |
| `GET` | `/quant-systems/{qs_id}/executions/{execution_id}/charts/screening/{ticker}` | Lightweight Charts candlestick + indicator fragment |
| `GET` | `/quant-systems/{qs_id}/executions/{execution_id}/charts/warrant_selection/{ticker}` | Warrant-selection underlying chart fragment |
| `GET` | `/quant-systems/{qs_id}/executions/{execution_id}/charts/warrant_price/{identifier}?range={3M\|4W\|2W}` | Selected warrant traded-price chart fragment (daily or hourly) |
| `GET` | `/quant-systems/{qs_id}/executions/{execution_id}/charts/portfolio` | Portfolio chart fragment (stub) |
| `GET` | `/quant-systems/{qs_id}/executions/{execution_id}/charts/risk` | Risk chart fragment (stub) |

All `/charts/` endpoints return an HTML fragment for inline insertion and read data from MongoDB Atlas using `execution_id` and stage context.

---

## Charts reference

| Stage | Chart type | Library | Trigger |
| ----- | ---------- | ------- | ------- |
| Screening | Interactive candlestick + EMA/SMA overlays + SuperTrend + ADX sub-pane + per-candle indicator hover | Lightweight Charts v4 | Click ticker row (vanilla `fetch()`) |
| Warrant selection | Interactive candlestick + EMA/SMA overlays + SuperTrend + per-candle indicator hover + strike/expiry and NEW/BREAK markers | Lightweight Charts v4 | Click warrant row in top-3 panel |
| Portfolio | None | — | — |
| Risk | None | — | — |

The screening and warrant charts are HTML fragments returned by their `/charts/...` endpoints. Each embeds its indicator data, including one trend-indicator snapshot per OHLCV bar, as a `data-chart` JSON attribute and is initialized client-side by `initDataCharts()` in `base.html`. The crosshair uses the candle date to display that snapshot and flags policy states that changed since the prior bar. The Lightweight Charts library is loaded from CDN (`lightweight-charts@4.1.3`). Indicators are computed server-side using TA-Lib before each fragment is returned; chart snapshots are not persisted in `SelectionResult`.

---

## Template structure

```text
templates/
  base.html              ← navbar + sidebar + content block
  executions/
    list.html            ← execution list table + new execution button
  quant_systems/
    list.html            ← quant system list
    new.html             ← quant system create form
    edit.html            ← quant system edit form
  stages/
    universe.html
    research.html
    screening.html
    monitoring.html
    warrant_selection.html
    portfolio.html
    risk.html
    execution.html
  partials/
    stage_progress.html  ← sidebar pipeline progress indicator
    action_bar.html      ← approve button + restart dropdown (shared)
    chart_panel.html     ← chart container div (target for HTMX chart swaps)
```

Stage pages extend `base.html` and include `partials/action_bar.html`. Chart routes return lightweight chart HTML fragments (`HTMLResponse`) with embedded `data-chart` JSON payloads.

---

## FinHub API keepalive

The FinHub data API is deployed as an Azure Container App with **scale-to-zero**. A cold start takes 30–60 seconds; after 5 minutes of inactivity the ACA scales back down.

To keep the API warm while the browser client is open, `base.html` includes a keepalive mechanism:

### Server-side proxy — `GET /api/finhub/health`

`app/main.py` exposes a thin proxy that forwards to `settings.finhub.base_url + /health`. The browser calls this local endpoint instead of FinHub directly, which avoids CORS issues and keeps the API base URL server-side.

- Returns `200 {"status": "ok"}` on success
- Returns `503 {"status": "error"}` on any failure
- Hard-coded 10 s request timeout

### Client-side behaviour (JS IIFE in `base.html`)

| Phase | Behaviour |
| ----- | --------- |
| On `DOMContentLoaded` | Immediately pings `/api/finhub/health` to trigger cold-start |
| While waking up | Retries every **10 s** until a 200 response is received |
| Once online | Schedules a ping every **4 minutes** (below the 5-min ACA idle threshold) |
| On `beforeunload` | Clears all timers |

### Navbar status dot

A small 8px dot to the left of the theme toggle shows the current API state:

| State | Appearance | Meaning |
| ----- | ---------- | ------- |
| `unknown` | Grey | Page just loaded, not yet checked |
| `checking` | Amber, pulsing | Request in flight / waking up |
| `ok` | Green, glowing | API online |
| `error` | Red | API unreachable |

Hovering the dot shows a tooltip with the human-readable status text.
