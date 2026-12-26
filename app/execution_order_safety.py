from typing import Any

from app.models.signals import RiskAssessment
from app.order_sync import OrderSyncState, order_sync_matches_run


def apply_execution_order_safety(
    assessment: RiskAssessment,
    snapshot_data: dict[str, Any],
    order_state: OrderSyncState | None,
    order_error: str | None,
) -> list[str]:
    warnings: list[str] = []
    source = snapshot_data.get("source")
    if source not in {"real", "virtual"}:
        warnings.append("Account source is unavailable; BUY orders are blocked")
        assessment.approved_positions = []
        assessment.approved_roll_trades = []
    elif source == "real":
        if not order_sync_matches_run(
            order_state, snapshot_data.get("order_sync_run_id")
        ):
            warnings.append(
                order_error
                or "Broker order sync changed; restart Monitoring before BUY orders"
            )
            assessment.approved_positions = []
            assessment.approved_roll_trades = []
        else:
            blocked_underlyings = {
                order.underlying_isin for order in order_state.orders
            }
            old_count = len(assessment.approved_positions) + len(
                assessment.approved_roll_trades
            )
            assessment.approved_positions = [
                position
                for position in assessment.approved_positions
                if position.underlying_isin
                and position.underlying_isin not in blocked_underlyings
            ]
            assessment.approved_roll_trades = [
                roll
                for roll in assessment.approved_roll_trades
                if roll.replacement.underlying_isin
                and roll.replacement.underlying_isin not in blocked_underlyings
            ]
            if (
                len(assessment.approved_positions)
                + len(assessment.approved_roll_trades)
                != old_count
            ):
                warnings.append(
                    "BUY orders were blocked because of active orders or unresolved underlyings"
                )
            active_isins = {order.isin for order in order_state.orders}
            if any(
                position.ticker.isin in active_isins
                for position in assessment.close_positions
            ):
                assessment.close_positions = [
                    position
                    for position in assessment.close_positions
                    if position.ticker.isin not in active_isins
                ]
                warnings.append(
                    "An order was suppressed because an order is already active for that warrant"
                )
    return warnings
