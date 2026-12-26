from datetime import datetime, timezone
from decimal import Decimal

from app.execution_order_safety import apply_execution_order_safety
from app.models.market import Position, Ticker
from app.models.signals import PlannedPosition, RiskAssessment, RollTrade
from app.order_sync import ActiveOrder, OrderSyncState


def _planned(symbol: str, *, underlying_isin: str | None = None) -> PlannedPosition:
    return PlannedPosition(
        ticker=Ticker(symbol=symbol, isin=f"{symbol}-WARRANT"),
        notional_eur=Decimal("1000"),
        target_weight=0.1,
        underlying_isin=underlying_isin,
    )


def _active_order_state() -> OrderSyncState:
    now = datetime.now(timezone.utc)
    return OrderSyncState(
        account_name="account",
        depot_id="depot",
        run_id="sync",
        status="complete",
        started_at=now,
        completed_at=now,
        order_book_started_at=now,
        order_book_completed_at=now,
        fill_status="complete",
        orders=[
            ActiveOrder(
                order_id="active",
                status="OPEN",
                side="BUY",
                isin="ACTIVE-WARRANT",
                requested_quantity=Decimal("1"),
                executed_quantity=Decimal("0"),
                open_quantity=Decimal("1"),
                quantity_unit="ST",
                underlying_isin="BLOCKED-UNDERLYING",
            )
        ],
    )


def test_unknown_account_source_blocks_buys_and_rolls_but_preserves_sells():
    held = Position(
        ticker=Ticker(symbol="HELD", isin="HELD-WARRANT"),
        quantity=Decimal("1"),
        avg_cost=Decimal("1"),
    )
    replacement = _planned("REPLACEMENT", underlying_isin="UNDERLYING")
    roll = RollTrade(
        incumbent=held,
        replacement=replacement,
        target_weight=0.1,
    )
    assessment = RiskAssessment(
        approved_positions=[_planned("BUY", underlying_isin="UNDERLYING")],
        rejected_positions=[],
        risk_notes={},
        close_positions=[held],
        approved_roll_trades=[roll],
    )

    warnings = apply_execution_order_safety(assessment, {}, None, None)

    assert assessment.approved_positions == []
    assert assessment.approved_roll_trades == []
    assert assessment.close_positions == [held]
    assert warnings == ["Account source is unavailable; BUY orders are blocked"]


def test_current_sync_filters_active_underlyings_and_conflicting_sell():
    held = Position(
        ticker=Ticker(symbol="ACTIVE", isin="ACTIVE-WARRANT"),
        quantity=Decimal("1"),
        avg_cost=Decimal("1"),
    )
    safe_close = Position(
        ticker=Ticker(symbol="SAFE", isin="SAFE-WARRANT"),
        quantity=Decimal("1"),
        avg_cost=Decimal("1"),
    )
    conflict_roll = RollTrade(
        incumbent=held,
        replacement=_planned("ROLL", underlying_isin="BLOCKED-UNDERLYING"),
        target_weight=0.1,
    )
    assessment = RiskAssessment(
        approved_positions=[
            _planned("BLOCKED", underlying_isin="BLOCKED-UNDERLYING"),
            _planned("UNKNOWN"),
            _planned("SAFE", underlying_isin="SAFE-UNDERLYING"),
        ],
        rejected_positions=[],
        risk_notes={},
        close_positions=[held, safe_close],
        approved_roll_trades=[conflict_roll],
    )

    warnings = apply_execution_order_safety(
        assessment,
        {"source": "real", "order_sync_run_id": "sync"},
        _active_order_state(),
        None,
    )

    assert [position.ticker.symbol for position in assessment.approved_positions] == [
        "SAFE"
    ]
    assert assessment.approved_roll_trades == []
    assert assessment.close_positions == [safe_close]
    assert warnings == [
        "BUY orders were blocked because of active orders or unresolved underlyings",
        "An order was suppressed because an order is already active for that warrant",
    ]
