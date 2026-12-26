from dataclasses import dataclass

from app.models.market import Position, Ticker
from app.models.signals import (
    PortfolioAccountSnapshot,
    PortfolioProposal,
    SelectionResult,
    WarrantSelectionResult,
)
from app.order_sync import OrderSyncState, order_sync_matches_run, pending_buy_isins


@dataclass
class PortfolioOrderSafety:
    order_state: OrderSyncState | None
    order_error: str | None
    selection: SelectionResult


def prepare_portfolio_order_safety(
    *,
    run: dict,
    sizing_method: str,
    current_holdings: list[Position],
    account_snapshot: PortfolioAccountSnapshot,
    warrant_result: WarrantSelectionResult,
    selection: SelectionResult,
    order_state: OrderSyncState | None,
    order_error: str | None,
) -> PortfolioOrderSafety:
    if sizing_method != "equal":
        order_error = "Only equal sizing supports real-depot open-order safeguards"
        order_state = None

    monitoring_result = run.get("stages", {}).get("monitoring", {}).get("result") or {}
    monitoring_order_sync = monitoring_result.get("order_sync") or {}
    monitoring_run_id = monitoring_order_sync.get("run_id")
    if order_state and (
        not monitoring_run_id
        or not order_sync_matches_run(order_state, str(monitoring_run_id))
    ):
        order_error = (
            "Broker order sync changed since Monitoring; restart Monitoring before "
            "generating BUY proposals"
        )
        order_state = None
    if any(not holding.ticker.isin for holding in current_holdings):
        order_error = "A held position lacks an ISIN; BUY proposals are blocked"
        order_state = None
    if any(not holding.underlying_isin for holding in account_snapshot.holdings):
        order_error = (
            "A held position has no verified underlying; BUY proposals are blocked"
        )
        order_state = None
    if order_state is None and not order_error:
        order_error = "Broker order sync is unavailable; BUY proposals are blocked"
    if order_error:
        account_snapshot.valuation_errors.append(order_error)

    if order_state:
        account_snapshot.order_sync_run_id = order_state.run_id
        account_snapshot.pending_buy_isins = sorted(
            pending_buy_isins(order_state, current_holdings)
        )
        blocked_underlyings = {
            order.underlying_isin for order in order_state.orders
        } | {holding.underlying_isin for holding in account_snapshot.holdings}
        selected = [
            warrant
            for warrant in warrant_result.selected
            if warrant.underlying.isin
            and warrant.underlying.isin not in blocked_underlyings
        ]
        selection = SelectionResult(
            selected=[
                Ticker(
                    symbol=warrant.warrant_wkn or warrant.warrant_isin,
                    isin=warrant.warrant_isin,
                    name=warrant.underlying.name,
                )
                for warrant in selected
            ],
            scores=selection.scores,
            rationale={},
        )

    return PortfolioOrderSafety(
        order_state=order_state,
        order_error=order_error,
        selection=selection,
    )


def apply_portfolio_proposal_safeguards(
    proposal: PortfolioProposal,
    *,
    account_snapshot: PortfolioAccountSnapshot,
    order_state: OrderSyncState | None,
    order_error: str | None,
    warrant_result: WarrantSelectionResult,
) -> PortfolioProposal:
    if order_state is None or account_snapshot.valuation_errors:
        proposal.positions = []
        proposal.new_positions = []
        proposal.roll_trades = []
        proposal.target_weights = {}
        proposal.sizing_blocked_reason = (
            order_error or "Account valuation is incomplete; BUY proposals are blocked"
        )
    else:
        active_isins = {order.isin for order in order_state.orders}
        if any(
            position.ticker.isin in active_isins
            for position in proposal.close_positions
        ):
            proposal.close_positions = [
                position
                for position in proposal.close_positions
                if position.ticker.isin not in active_isins
            ]
            proposal.warnings.append(
                "A SELL proposal was suppressed because an order is already active for that warrant"
            )
    if warrant_result.roll_selected:
        proposal.warnings.append(
            "Real-depot rolls require the incumbent sale to complete before proposing the replacement BUY"
        )
    return proposal
