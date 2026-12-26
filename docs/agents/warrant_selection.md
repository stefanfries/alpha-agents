# Agent Spec: Warrant Selection Agent

## Responsibility

For each stock selected by the `SecuritySelectionAgent`, find available Call Warrants (Optionsscheine) via the FinHub API, score them using a systematic multi-criteria model, and return the best warrant plus a top-3 shortlist per underlying. This is the fourth pipeline stage.

## Input

`SelectionResult` (output of `SecuritySelectionAgent`, forwarded via monitoring's `entry_candidates`) — the `selected` list is consumed as underlyings, in screening rank order. The agent fills warrants up to `max_selected` slots (set to monitoring `free_positions`); the candidate pool is intentionally larger than the number of free slots so lower-ranked underlyings can backfill slots where no warrant exists.

## Output

```python
class WarrantSelectionResult(BaseModel):
    selected: list[SelectedWarrant]           # Single best warrant per underlying (for portfolio)
    challenger_selected: list[SelectedWarrant]  # Advisory warrants; never consumed as extra buys
    challenger_symbols: list[str]            # Eligible challengers searched, including lookup failures
    challenger_ranking_metric: str | None    # Execution's configured tsi/tq20/tq60
    challenger_benchmark_symbol: str | None  # Weakest ranked retained KEEP/ROLL underlying
    challenger_benchmark_rank: int | None    # Monitoring universe-wide rank
    challenger_unranked_incumbents: list[str]  # Explicit missing-rank diagnostics
    entry_blocked_by_market_gate: bool       # New entries blocked; challengers remain advisory
    skipped: list[str]                        # Underlying symbols where no warrant was found
    skipped_reasons: dict[str, str]           # Symbol -> human-readable skip reason
    skipped_names: dict[str, str]             # Symbol -> underlying display name
    top3: dict[str, list[SelectedWarrant]]    # Symbol -> up to 3 best warrants by score
    analyzed_count: dict[str, int]            # Symbol -> total candidates detail-fetched
    # Monitoring metadata (consumed by UI/portfolio flows):
    sell_existing_isins: list[str]            # Incumbent warrant ISINs recommended for SELL (no better replacement found)
    roll_underlyings: list[str]               # Roll underlyings where a better replacement was found
    roll_sell_underlyings: list[str]          # Roll underlyings recommended for SELL (replacement below score margin)
    roll_selected: list[SelectedWarrant]      # Chosen replacement warrants (rolls; separate from `selected`)
    roll_incumbents: dict[str, RollReplacement]  # Underlying -> incumbent snapshot (re-scored) for before→after UI
```

### `SelectedWarrant`

| Field | Type | Description |
| ----- | ---- | ----------- |
| `underlying` | `Ticker` | The underlying stock |
| `warrant_isin` | `str` | Warrant ISIN |
| `warrant_wkn` | `str` | German WKN (6 chars) |
| `strike` | `float \| None` | Strike price (Basispreis) |
| `maturity_date` | `str \| None` | Maturity date as ISO-8601 string |
| `spread_pct` | `float \| None` | Bid-ask spread as % of ask |
| `leverage` | `float \| None` | Simple leverage ratio |
| `delta` | `float \| None` | Option delta |
| `bid` | `float \| None` | Bid price |
| `ask` | `float \| None` | Ask price |
| `score` | `float` | Composite score in [0, 1] |
| `rationale` | `str` | Human-readable score breakdown |
| `issuer_action` | `bool` | Issuer promo flag ("Aktion") |
| `issuer_no_fee_action` | `bool` | Issuer fee-free promo flag |
| `chart_symbol` | `str \| None` | yfinance symbol to chart for the strike currency; set only for ISIN-override underlyings (e.g. `ASML.AS`), otherwise `None` |

## Tools used

- `FinHubTool` — four FinHub API endpoints:
  - `GET /v1/quotes/{isin}` — live quote for override underlyings; used to anchor the strike band in the warrant's strike currency
  - `GET /v1/warrants` — warrant search filtered by underlying ISIN, type, maturity range, and strike band
  - `GET /v1/warrants/{isin}` — full reference data, live market data, and analytics (Greeks)
  - `GET /v1/instruments/{isin}` — resolves an override underlying's yfinance symbol (for the chart)

The web UI additionally loads `GET /v1/history/{identifier}` on demand for the
selected warrant's traded-price candles. This is not part of agent scoring or
persisted stage results. It uses `id_notation=preferred_id_notation_life_trading`
and the shared transient-error retry helper.

## ISIN overrides (ADRs)

For an ADR whose warrants are written on a different underlying (e.g. the ASML ADR
`USN070592100`, whose EUR-listed stock `NL0010273215` carries the warrants), a persisted
manual override (see ADR-012) redirects **warrant lookup only**. When an override is active
for a ticker:

- `get_warrants` / `get_warrant_detail` use the **override ISIN**, not the ADR's.
- The strike band is derived from the **override underlying's live native-currency quote**
  fetched from the FinHub `/quotes` endpoint — **no FX conversion**. The agent first uses a
  direct last/current-price field (`currentPrice`, `price`, `lastPrice`, `last`, `close`), and
  falls back to the bid/ask midprice when the quote payload only exposes `bid` and `ask`.
  Using the ADR's `currentPrice` would be the wrong currency and magnitude (USD vs EUR).
- `chart_symbol` is set to the override underlying's yfinance symbol (e.g. `ASML.AS`) so the
  warrant-selection chart plots candles in the same currency as the strike line.

The ADR remains the analyzed instrument everywhere else (research, screening, fundamentals,
name); only warrant sourcing and the strike chart follow the override.

## Behaviour

1. For each selected underlying, call `GET /v1/warrants` with `preselection=CALL`, the underlying's ISIN, and a strike range of `current_price × strike_min_factor .. current_price × strike_max_factor` (default `0.90 .. 1.05`)
2. For ADR overrides, the `current_price` comes from the FinHub `/quotes` endpoint for the override ISIN; if the quote has no explicit last/current field, the bid/ask midprice is used instead. Otherwise it comes from the research-stage current price map.
3. Adapt strike interval width by candidate count (up to two adjustments each direction): if `<5` candidates, widen interval by doubling width; if `>50`, narrow interval by halving width.
4. If no candidates remain after adaptation, retry once with the wider fallback band `current_price × (1 ± atm_band_fallback)` (default ±10%)
5. For each candidate, call `GET /v1/warrants/{isin}` to fetch full detail. Both steps use the shared `retry_call()` helper (`app/tools/retry.py`: up to 3 attempts with exponential backoff, roughly 2 s then 4 s) for transient API errors.
6. Drop **capped** warrants (`reference_data.is_capped`). Then apply the **hard spread cap**: drop any warrant whose `market_data.spread_percent` exceeds `spread_max_pct` (default `2.0`%). The spread cap is filtered **locally after detail fetch** — never passed as a `get_warrants` query parameter (doing so pre-filtered the search and produced misleading empty results). `spread_percent` is already expressed in percent (e.g. `2.0` = 2.0%).
7. Score the remaining details using the scoring model and keep only candidates with `score > min_score`.
8. Sort by score descending; record the best warrant as `selected`, the top-3 as `top3[symbol]`, and the total detail-fetch count as `analyzed_count[symbol]`.
9. **Entry cap with backfill (`max_selected`)**: candidates are processed in screening rank order and warrants fill up to `max_selected` slots (= monitoring `free_positions`). Once the slots are full, further underlyings that *do* have a viable warrant are simply not entered (no free slot). This lets a lower-ranked underlying backfill a slot that a higher-ranked one could not fill because it had no viable warrant.
10. Underlyings with no suitable candidate are recorded in `skipped` with a human-readable reason in `skipped_reasons` (and the display name in `skipped_names`) and excluded from portfolio construction. Reasons include: `no candidates in configured maturity/strike range`, `only capped call warrants available`, `all candidates above configured spread cap`, `no candidate exceeded min score …`, `all detail fetches failed`, `missing ISIN`, `lookup failed`.
11. When `max_selected` is zero or negative, only eligible momentum challengers are searched from the entry pool; other ordinary entry candidates are not searched or marked as skipped. Roll replacement searches remain independent. Progress separately counts entry/challenger and roll lookups, including completed failures, and shows active underlyings. Restarts clear stale progress.

### Advisory momentum challengers

`app/warrant_selection_context.py` prepares candidate prices and roll candidates.
The screening-ranking policy in `app/policies/screening_ranking.py` uses the
execution's Screening ranking metric (`tsi`, `tq20`, or `tq60`) and the exact
universe-wide ranking shared with Monitoring to determine the benchmark and
eligible challenger list. A challenger
must already be in Screening's selected top-N pool, be eligible apart from the
market gate (not held or blocked from re-entry), and rank strictly better than the weakest ranked KEEP/ROLL
underlying. SELL holdings do not set the benchmark. Equal metric values share a
rank and do not qualify as an improvement. No minimum metric delta is applied yet.

Screening's entry shortlist row numbers are not Monitoring's universe-wide ranks.
An incumbent absent from the entry shortlist (for example, an older intact trend)
can still have a valid Monitoring rank. Only evaluated symbols with finite metric
values are ranked. Truly missing incumbent ranks are logged and surfaced in the
result/UI, never treated as the worst rank. The benchmark uses the remaining ranked
KEEP/ROLL holdings; without any, no challenger discovery occurs.

Each entry/challenger underlying is searched once. When free slots are positive,
the existing full entry-pool search and capacity-limited backfill remain unchanged.
When the market gate is blocked or unevaluated, eligible challengers are still
searched for advisory comparison, but ordinary entries remain disabled regardless
of free slots. The review page shows the block; roll searches remain independent.
Successful challenger warrants are also retained in `challenger_selected`, including
those beyond entry capacity, with their `top3` alternatives. A warrant may be both
an ordinary entry and an advisory challenger; the UI renders it only once.
Unsuccessful challenger searches use the normal `skipped` diagnostics.

Challenger discovery does not sell incumbents, reserve capacity, create extra buys,
or enable momentum replacement. Portfolio/Risk/Execution continue to consume only
ordinary selected entries and confirmed same-underlying rolls.

Up to 5 underlyings are processed concurrently (`asyncio.Semaphore(5)`); detail fetches share a pool of 5 concurrent connections (`asyncio.Semaphore(5)`). The detail concurrency was reduced from 10 to 5 to avoid triggering Comdirect rate limiting on the FinHub backend when processing large candidate pools (e.g. AMD with 100+ candidates).

## Scoring model

Each warrant receives a continuous composite score in `[0, 1]` from four criteria:

| # | Criterion | Weight | Function |
| - | --------- | ------ | -------- |
| 1 | **Bid-ask spread** | 25% | Linear: 0% -> 1.0, 3% -> 0.0; clamped at 0 |
| 2 | **Leverage** | 25% | Gaussian peak at 5x, sigma=3 (sweet spot 3–8x) |
| 3 | **Days to expiry** | 20% | Gaussian peak at midpoint of active maturity window (default 360 days for 9–15 months), sigma adapts with range width |
| 4 | **Delta** | 30% | Linear: peak at delta derived from strike-band midpoint (ATM = 0.5); penalty proportional to abs(delta - derived_peak) |

Final score = weighted sum. The warrant with the highest score per underlying becomes `selected[i]`.

**Dynamic delta peak:** The scoring `delta_peak` is automatically aligned with the midpoint of the active strike-factor band (mirroring how `days_mean` tracks the maturity window midpoint). The formula is `delta_peak = clamp(0.5 − (strike_target − 1.0) × 1.5, 0.1, 0.9)`, where `strike_target = (strike_min_factor + strike_max_factor) / 2`. With the default band (0.90–1.05, centre 0.975), `delta_peak` ≈ 0.538. The sensitivity constant 1.5 approximates ∂delta/∂strike_factor for a medium-term European call (σ≈30%, T≈1yr).

**Implementation:** Scoring logic is extracted to [app/policies/warrant_scoring.py](../../app/policies/warrant_scoring.py) with pure helper functions (`score_spread`, `score_leverage`, `score_days_to_expiry`, `score_delta`, `compute_warrant_score`, `build_warrant_rationale`) and a `WarrantScoringConfig` dataclass for centralized, reusable evaluation. See [Warrant Scoring Refactor Plan](../warrant-scoring-refactor-plan.md) for architecture and testing details.

## Configuration

**WarrantSelectionSettings** (selection filters):

| Parameter | Default | Description |
| --------- | ------- | ----------- |
| `min_days_to_expiry` | `270` | Minimum remaining life (9 months) for maturity filter |
| `max_days_to_expiry` | `450` | Maximum remaining life (15 months) for maturity filter |
| `strike_min_factor` | `0.90` | Primary strike lower bound factor (`strike_min = current_price × factor`) |
| `strike_max_factor` | `1.05` | Primary strike upper bound factor (`strike_max = current_price × factor`) |
| `min_score` | `0.0` | Minimum accepted score; only warrants with `score > min_score` are eligible |
| `spread_max_pct` | `2.0` | Hard bid-ask spread cap (%) applied at selection time; wider warrants are dropped. Should stay ≤ monitoring `warrant_health.spread_max_pct` (entry stricter than degradation). |
| `atm_band_fallback` | `0.10` | Fallback strike filter half-width (±10%) |
| `roll_min_improvement` | `0.10` | Minimum score improvement over the incumbent required to roll; below this the known-degraded incumbent is recommended for SELL |

**WarrantScoringSettings** (scoring component weights & thresholds, runtime-tunable via `.env`):

| Parameter | Default | Description |
| --------- | ------- | ----------- |
| `spread_weight` | `0.25` | Weight for spread component in composite score |
| `spread_cutoff_pct` | `3.0` | Spread % at which linear falloff reaches zero |
| `leverage_weight` | `0.25` | Weight for leverage component |
| `leverage_mean` | `5.0` | Gaussian peak leverage (sweet spot) |
| `leverage_sigma` | `3.0` | Gaussian standard deviation (range ~3–8×) |
| `days_weight` | `0.20` | Weight for days-to-expiry component |
| `days_mean` | `315` | Base/fallback Gaussian peak days (~midpoint of 9–12 months); warrant selection runtime aligns target to midpoint of selected min/max maturity (e.g. 360 for the 9–15 month default) |
| `days_sigma` | `45.0` | Base/fallback Gaussian sigma; warrant selection runtime widens sigma for wider maturity windows |
| `delta_weight` | `0.30` | Weight for delta component |
| `delta_peak` | `0.5` | Base linear peak delta; overridden dynamically by `_range_adjusted_scoring_config` based on strike-band midpoint |
| `delta_half_width` | `0.5` | Linear falloff half-width (range ~0–1) |

**To tune scoring parameters without redeployment:** Edit `.env` with any of the above params prefixed with `WARRANT_SCORING__`, e.g.:

```bash
WARRANT_SCORING__SPREAD_WEIGHT=0.25
WARRANT_SCORING__DELTA_WEIGHT=0.30
WARRANT_SCORING__LEVERAGE_MEAN=6.0
WARRANT_SCORING__DAYS_MEAN=315
```

Note: in warrant selection, the effective maturity target is derived from the selected maturity window shown in the UI (`target = (min + max) / 2`) and therefore adjusts automatically when the user changes min/max months.

## Web UI

The warrant selection stage page shows:

Entry rows use `SelectionResult.selected` as the authoritative screening order, regardless of the configured ranking metric. They retain the original screening rank numbers, including gaps caused by monitoring exclusions or missing suitable warrants. Best-ranked means rank 1 first (descending screening metric, ascending rank number); warrant scores choose between warrants for an underlying, not between underlyings.

- **Status summary** (top): count of selected warrants, rolls, and skipped underlyings. Skipped underlyings are listed as `SYMBOL - underlying name - reason` (name and reason shown when available).
- **Main table** (left, 55%): one row per underlying, ordered by the configured screening rank, best first, with original rank numbers retained. Columns include: rank, underlying symbol, analyzed count, best warrant WKN/ISIN, strike, maturity, spread, leverage, delta, composite score, **Type** badge showing `ENTRY` (new) or `ROLL` (replacement). Optional `ROLL/SELL` is supported when `roll_sell_underlyings` is populated (no replacement cleared the roll score margin — the incumbent is a known-degraded warrant, so it is recommended for SELL rather than being kept).
- **Top-3 detail panel** (top-right): shows the top 3 warrants by score for the selected underlying. Clicking a warrant row loads both the underlying and warrant charts independently.
- **Maturity controls** (below table): configurable min/max maturity in months plus a read-only target maturity field showing the scoring midpoint used for days-to-expiry.
- **Strike controls** (below table): configurable strike min/max factors plus a read-only target strike factor field showing the midpoint of the selected strike range.
- **Filter controls** (below table): `Max spread %` (hard spread cap, `ws_spread_max_pct`) and `Min score` (`ws_min_score`), rendered side by side. Values are persisted per execution and re-applied on rerun.
- **Underlying stock chart** (bottom-right): candlestick chart with EMA20/50, SMA200, SuperTrend, NEW/BREAK signal markers (derived from active screening policy config), a horizontal price line at the strike price, and an arrow marker at the maturity date. Hovering a candle shows its indicator values and policy states; states changed since the previous candle are marked. Loaded via `GET /quant-systems/{qs_id}/executions/{execution_id}/charts/warrant_selection/{ticker}?strike={n}&maturity={date}&chart_symbol={sym}`. For ISIN-override underlyings, `chart_symbol` plots the override underlying (native currency) so candles and the strike line share one currency; otherwise the ADR/underlying symbol is charted.
- **Selected warrant chart**: shares the chart area equally with the underlying chart (underlying left, warrant right), with both stacked on narrow screens. Shows traded-price candles, WKN, currency, and venue from FinHub, without trend indicators. Independent ranges are `3M` (default, three calendar months, daily), `4W` (28 calendar days, daily), and `2W` (14 calendar days, hourly); the warrant period is retained when switching warrants. The underlying retains its existing independent `3M / 6M / 1Y / 3Y` selector. History is requested by ISIN with WKN fallback through `GET /quant-systems/{qs_id}/executions/{execution_id}/charts/warrant_price/{identifier}?range={3M|4W|2W}`. Missing history is not synthesized, and warrant errors do not block the underlying chart. See [Web UI](../web-ui.md) for timestamp and loading behavior.

Monitoring integration note:

- Monitoring classifies roll candidates and emits `roll_underlyings`.
- This stage searches for a same-underlying replacement (reusing the entry search and
  scoring), re-scores the incumbent from its snapshot metrics, and rolls only when
  `replacement.score >= incumbent.score + roll_min_improvement` (default `0.10`);
  otherwise the known-degraded incumbent is recommended for SELL. Roll replacements
  are stored in `roll_selected` / `roll_incumbents` (not `selected`) and are passed
  downstream as paired incumbent SELL + replacement BUY trades without consuming
  ordinary entry slots. See [roll-warrant-selection-plan](../roll-warrant-selection-plan.md).
