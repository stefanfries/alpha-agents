# Agent Spec: Portfolio Construction Agent

## Responsibility

Construct the target warrant portfolio from selected entry warrants, current holdings,
account cash, and confirmed roll replacements. Current holdings are valued at fresh FinHub
bid prices. Portfolio emits explicit EUR notionals for planned BUYs; held instrument units
remain represented separately as `Position.quantity`.

## Inputs

- Selected warrants, converted to a `SelectionResult` for the agent contract.
- Current held warrant positions from the linked real or virtual depot.
- Real-depot free cash uses the newest EUR balance for Girokonto and Tagesgeld PLUS-Konto,
  and the newest EUR available cash amount for Verrechnungskonto. Account records are selected
  per type because unchanged values may not receive a new timestamp. Verrechnungskonto is
  required; Girokonto and Tagesgeld PLUS-Konto are optional but must be valid when present.
  An optional account with no balance record is treated as absent.
- `PortfolioAccountSnapshot` with current EUR cash, held positions' EUR bid values, quote
  timestamps, underlying ISINs/symbols, sectors, and valuation issues.
- Confirmed roll replacements and incumbent ISINs from Warrant Selection.
- Shared `max_positions` and configurable slippage-basis-point setting. Per-order fees follow
  the Comdirect schedule in `app/policies/transaction_costs.py`.

## Output

`PortfolioProposal` contains:

- `positions`, `new_positions`, and `existing_positions` as `PlannedPosition` values with
  `notional_eur`, target weight, optional selected-warrant ask (`buy_price_eur`) and selection
  rationale, underlying ISIN/symbol, and sector.
- `close_positions` as held `Position` values; their `quantity` is instrument units.
- `roll_trades` as atomic incumbent `Position` / replacement `PlannedPosition` pairs.
- The account snapshot, standard BUY amount, expected net SELL proceeds, cost reserve, and an
  explicit sizing-block reason when inputs are incomplete or cost assumptions are unset.
- `PortfolioHoldingValue` includes the held underlying display name where available, alongside
  its bid and current market value.

## Sizing

For virtual depots, `equal` sizing calculates BUY-slot capacity as vacant slots after planned close SELLs plus
planned roll replacements. The standard per-BUY amount allocates opening cash plus expected
net proceeds from every planned SELL across that capacity, reserving transaction fees and
slippage for planned BUYs. It is not divided by configured `max_positions` when fewer slots
are available. Only vacant slots after planned SELLs are available to ordinary entries; rolls
replace occupied slots but their proceeds join the same run-wide BUY funding pool.

When fewer entry candidates are selected than the available slot capacity, keep the same
per-slot amount and leave the unallocated balance in cash. Do not increase individual BUYs to
consume cash reserved for unfilled slots. Risk-rejected allocations also remain cash.

BUYs are not sized unless NAV, cash, quote validity, and slippage input are available. Slippage
defaults to 25 bps and can be overridden per Quant System. Fees follow the Comdirect schedule
and issuer-action flags.
Unused or risk-rejected allocations remain cash; they are not redistributed.

## Configuration

| Setting | Default | Description |
| ------- | ------- | ----------- |
| `portfolio.max_positions` | `15` | Shared target breadth and position-slot limit |
| `portfolio.slippage_bps` | `25` | Global slippage allowance in basis points; overridable per Quant System |
| `portfolio.quote_max_age_hours` | `72` | Maximum age of a held-warrant quote for NAV/risk validation |
| `portfolio.sizing_method` | `equal` | Equal sizing is the account-backed v1 method |

The orchestrator fetches cash and warrant quotes; `app/portfolio_valuation.py`
validates those quotes and builds the bid-valued account snapshot and NAV.
`app/portfolio_context.py` assembles selected-warrant, incumbent-roll, research metadata,
kept-position, and planned-warrant metadata for Portfolio Construction.

Per-order fees are computed by `app/policies/transaction_costs.py`:

- Standard order: €4.90 Grundentgelt + 0.25% Orderprovision, with a €9.90 minimum and €59.90
  maximum; Börsenplatzentgelt is €0.00.
- `issuer_action`: €3.90 total fee.
- `issuer_no_fee_action`: €0.00 total fee; this takes precedence if both flags are true.

## Virtual-depot roll behavior

- Sell the full incumbent and buy the replacement at the standard per-BUY amount.
- Include expected net incumbent sale proceeds in the shared run-wide cash pool; do not size
  the replacement directly to consume the incumbent's full value.

  For real depots, only currently available cash funds BUYs. Open BUYs occupy one slot per
  distinct warrant, including split orders; a partially filled warrant already held occupies
  only one slot. Planned SELLs neither free slots nor fund BUYs until they execute and the
  account is synced again. The operator must confirm the displayed current sync in Monitoring;
  unavailable, changed or unverifiable order data blocks BUY proposals. Active orders also
  block BUYs of other warrants on the same underlying. A real-depot roll becomes a SELL
  proposal; the replacement BUY requires a later sync and pipeline run after the sale.
  Portfolio-stage order-sync checks are isolated in `app/portfolio_order_safety.py`.
  The shared expected-run comparison lives in `app/order_sync.py`; Portfolio, Risk, and
  Execution keep their stage-specific blocking and warning behavior.
- Risk approves/rejects both legs together. Execution lists all approved SELLs before any
  BUYs and omits both roll legs if the replacement is rejected or undersized.

## Portfolio review UI

The Portfolio stage presents three action tables in order: SELL, BUY, then KEEP. SELL rows
combine the Monitoring trend status and warrant-health status/reason; failed roll searches and
paired replacement context are added where applicable. BUY rows retain the Warrant Selection
rationale, distinguish new entries from roll replacements, estimate whole units by flooring
the allocated EUR BUY amount over the selected warrant ask, and show estimated spend. This
estimate is not a guaranteed fill; the BUY budget remains in the summary. KEEP rows show current
bid-marked value and NAV weight plus the Monitoring reason. Roll legs are paired by underlying.

## Quote and identity rules

- Use FinHub bid for held-warrant liquidation value.
- A risk-increasing plan requires a timezone-aware UTC quote no older than
  `portfolio.quote_max_age_hours` (72 hours by default) and EUR
  currency. Missing, stale, invalid, or non-EUR quotes block BUY/ROLL sizing; SELLs remain
  available.
- `underlying_isin` is the canonical join key for sector and exposure aggregation.
  `underlying_symbol` is optional supporting/display metadata.

## Notes

- Real-depot balances, positions and orders are not an atomic snapshot. The operator must
  verify the latest sync outcome and actual cash before placing any order.
- The Portfolio stage does not submit orders. Execution remains dry-run/manual.
