# Agent Spec: Risk Agent

## Responsibility

Validate Portfolio's planned EUR BUY notionals and roll replacements against current NAV,
sector exposure, quote validity, and the shared position-count limit. Risk is a hard gate
before Execution; it does not submit orders or automatically close existing breaches.

## Input and output

Input: `PortfolioProposal`, including current `PortfolioAccountSnapshot`, planned BUY notionals,
held positions selected for SELL, and atomic roll pairs.

Output: `RiskAssessment` with approved/rejected `PlannedPosition`s, approved/rejected roll
pairs, unchanged close positions, rejection reasons, and warnings for existing over-limit
positions or sectors.

## Rules

- **Position notional cap:** `3 × NAV / max_positions` per warrant position.
- **Sector cap:** total marked EUR exposure per sector must not exceed 30% of NAV by default.
- **Position count:** use the same `portfolio.max_positions` value as Portfolio and Monitoring.
  A roll replaces an incumbent and does not consume a new-entry slot.
- For virtual depots, evaluate post-trade exposure: remove planned closes and replace a
  roll incumbent only if both legs pass. For real depots, retain planned SELL positions
  and their sector exposure until they have actually been sold and synced.
- Real-depot open BUYs count toward the position limit; the current confirmed order sync
  is checked again before Risk and Execution.
- Reject only the BUY or paired ROLL that breaches a limit. Do not redistribute rejected
  amounts in this phase; they remain cash.
- Existing positions that have naturally grown above a limit generate warnings, not automatic
  SELLs. Do not add exposure to a sector already above its limit.
- Missing/stale/non-EUR quote data or missing NAV blocks all risk-increasing orders. A quote
  is stale after `portfolio.quote_max_age_hours` (72 hours by default). This does not suppress
  separately planned SELLs.
- A held position with unknown sector prevents exposure increases until its sector can be
  classified; candidate and held-sector joins use underlying ISIN.

## Configuration

| Setting | Default | Description |
| ------- | ------- | ----------- |
| `risk.max_position_multiple` | `3.0` | Multiple of the equal target slot size (`NAV / max_positions`) |
| `risk.max_sector_weight` | `0.3` | Maximum sector share of NAV (30%) |

`max_positions` is sourced from `portfolio.max_positions`; there is no separate Risk count.
Risk limit defaults come from `RiskSettings` / `.env` and can be overridden per execution
in the Risk stage UI. Overrides are persisted in the execution's `config_overrides.risk`.

## Risk review UI

The review table shows underlying symbol/name, warrant WKN, action, approval status, BUY
notional, and the risk note. The page also shows projected post-trade sector allocation as a
donut and projected position weights as bars against the per-position limit. Projections
include approved BUYs and rolls, remove planned closes, keep incumbents for rejected rolls,
exclude rejected BUYs, and show residual NAV as cash. Charts are withheld when NAV or account
valuation data is incomplete. The donut uses independently interactive SVG sector segments.
Hovering or keyboard-focusing a sector legend row or segment opens one tooltip listing the
underlying names, symbols, and warrant WKNs contributing to that sector. Segment tooltips
follow the mouse pointer, flip near viewport edges, and use the chart edge for keyboard
focus. They dismiss on Escape, scrolling, or resizing. Legend tooltips remain row-anchored.
Position bars label each holding with its underlying symbol, underlying name, and warrant WKN.

## Atomic rolls and execution

For virtual depots, Risk approves/rejects the incumbent SELL and replacement BUY as one `RollTrade`. Execution
groups all approved close and roll SELLs before all BUYs. Since fills are manual, the operator
must confirm sale proceeds and available cash before placing the planned BUYs. For real depots,
the incumbent must be sold and synced before a replacement BUY can be proposed.
