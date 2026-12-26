from datetime import datetime, timezone
from decimal import Decimal

from app.models.market import Position, Ticker
from app.models.signals import (
    PlannedPosition,
    PortfolioAccountSnapshot,
    PortfolioProposal,
    SelectionResult,
    WarrantSelectionResult,
)
from app.order_sync import ActiveOrder, OrderSyncState
from app.portfolio_order_safety import (
    apply_portfolio_proposal_safeguards,
    prepare_portfolio_order_safety,
)


def test_missing_order_sync_blocks_portfolio_buys():
    snapshot = PortfolioAccountSnapshot(source="real")
    warrant_result = WarrantSelectionResult(selected=[], skipped=[])

    safety = prepare_portfolio_order_safety(
        run={"stages": {"monitoring": {"result": {}}}},
        sizing_method="equal",
        current_holdings=[],
        account_snapshot=snapshot,
        warrant_result=warrant_result,
        selection=SelectionResult(selected=[], scores={}, rationale={}),
        order_state=None,
        order_error=None,
    )
    position = PlannedPosition(
        ticker=Ticker(symbol="BUY", isin="BUY-ISIN"),
        notional_eur=Decimal("1000"),
        target_weight=0.1,
    )
    close_position = Position(
        ticker=Ticker(symbol="SELL", isin="SELL-ISIN"),
        quantity=Decimal("1"),
        avg_cost=Decimal("0"),
    )
    proposal = PortfolioProposal(
        positions=[position],
        new_positions=[position],
        target_weights={"BUY": 0.1},
        close_positions=[close_position],
    )

    guarded = apply_portfolio_proposal_safeguards(
        proposal,
        account_snapshot=snapshot,
        order_state=safety.order_state,
        order_error=safety.order_error,
        warrant_result=warrant_result,
    )

    assert guarded.positions == []
    assert guarded.new_positions == []
    assert guarded.target_weights == {}
    assert guarded.close_positions == [close_position]
    assert guarded.sizing_blocked_reason == (
        "Broker order sync is unavailable; BUY proposals are blocked"
    )


def test_active_order_suppresses_sell_for_same_warrant_only():
    now = datetime.now(timezone.utc)
    state = OrderSyncState(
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
                side="SELL",
                isin="ACTIVE-ISIN",
                requested_quantity=Decimal("1"),
                executed_quantity=Decimal("0"),
                open_quantity=Decimal("1"),
                quantity_unit="ST",
            )
        ],
    )
    active_position = Position(
        ticker=Ticker(symbol="ACTIVE", isin="ACTIVE-ISIN"),
        quantity=Decimal("1"),
        avg_cost=Decimal("0"),
    )
    other_position = Position(
        ticker=Ticker(symbol="OTHER", isin="OTHER-ISIN"),
        quantity=Decimal("1"),
        avg_cost=Decimal("0"),
    )
    proposal = PortfolioProposal(
        positions=[],
        target_weights={},
        close_positions=[active_position, other_position],
    )

    guarded = apply_portfolio_proposal_safeguards(
        proposal,
        account_snapshot=PortfolioAccountSnapshot(source="real"),
        order_state=state,
        order_error=None,
        warrant_result=WarrantSelectionResult(selected=[], skipped=[]),
    )

    assert guarded.close_positions == [other_position]
    assert guarded.warnings == [
        "A SELL proposal was suppressed because an order is already active for that warrant"
    ]
