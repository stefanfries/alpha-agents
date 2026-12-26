from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from app.order_sync import (
    OrderSyncUnavailable,
    order_sync_matches_run,
    read_order_sync,
    resolve_order_underlyings,
)

NOW = datetime(2026, 12, 23, tzinfo=timezone.utc)


class Cursor:
    def __init__(self, collection, query):
        self.collection = collection
        self.query = query
        self.maximum = None

    def sort(self, _keys):
        return self

    def limit(self, maximum):
        self.maximum = maximum
        return self

    async def to_list(self, length=None):
        self.collection.reads += 1
        if self.collection.on_read:
            self.collection.on_read(self.collection.reads)
        rows = [
            deepcopy(row) for row in self.collection.rows
            if all(row.get(key) == value for key, value in self.query.items())
        ]
        if rows and "sync_started_at" in rows[0]:
            rows.sort(key=lambda row: (row["sync_started_at"], row["_id"]), reverse=True)
        return rows[:self.maximum] if self.maximum else rows


class Collection:
    def __init__(self, rows):
        self.rows = rows
        self.reads = 0
        self.on_read = None

    def find(self, query):
        return Cursor(self, query)


def database():
    def amount(value):
        return {"value": value, "unit": "XXC"}
    return {
        "account_sync_attempts": Collection([{
            "_id": 10, "account_name": "account", "sync_started_at": NOW,
            "sync_completed_at": NOW, "status": "complete", "error_code": None,
            "depot_ids": ["one", "two"],
        }]),
        "depot_order_snapshots": Collection([{
            "_id": n, "account_name": "account", "depot_id": depot, "run_id": 10,
            "sync_started_at": NOW, "sync_completed_at": NOW, "status": "complete",
            "error_code": None, "orders": [{
                "order_id": f"order-{depot}", "status": "PARTIALLY_EXECUTED", "side": "BUY",
                "isin": "DE0000000001", "wkn": "000001",
                "requested_quantity": amount("10"), "executed_quantity": amount("3"),
                "open_quantity": amount("7"),
            }] if depot == "one" else [],
        } for n, depot in ((20, "one"), (21, "two"))]),
        "depot_order_fill_syncs": Collection([{
            "_id": n, "account_name": "account", "depot_id": depot, "run_id": 10,
            "sync_started_at": NOW, "sync_completed_at": NOW, "status": "complete",
            "counts": {"discovered": 0, "inserted": 0, "updated": 0, "unchanged": 0, "failed": 0},
        } for n, depot in ((30, "one"), (31, "two"))]),
        "depot_orders": Collection([]),
    }


@pytest.mark.asyncio
async def test_complete_order_sync_preserves_quantity_and_validates_every_depot():
    state = await read_order_sync(database(), "account", "one")
    assert state.run_id == "10"
    assert state.fill_status == "complete"
    assert str(state.orders[0].open_quantity) == "7"
    assert state.orders[0].quantity_unit == "XXC"


@pytest.mark.asyncio
async def test_order_sync_matches_expected_run_requires_both_state_and_run_id():
    state = await read_order_sync(database(), "account", "one")

    assert order_sync_matches_run(state, "10")
    assert not order_sync_matches_run(state, "older")
    assert not order_sync_matches_run(state, None)
    assert not order_sync_matches_run(None, "10")


@pytest.mark.asyncio
async def test_partial_account_allows_active_book_but_not_fill_history():
    db = database()
    db["account_sync_attempts"].rows[0].update(status="partial", error_code="order_fill_incomplete")
    state = await read_order_sync(db, "account", "one")
    assert state.status == "partial"
    assert state.fill_status == "unavailable"
    assert len(state.orders) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["missing", "failed", "tie", "wrong_run", "invalid_quantity"])
async def test_unusable_order_book_fails_closed(kind):
    db = database()
    if kind == "missing":
        db["account_sync_attempts"].rows.clear()
    elif kind == "failed":
        db["account_sync_attempts"].rows.append({
            **db["account_sync_attempts"].rows[0], "_id": 11,
            "sync_started_at": NOW + timedelta(seconds=1), "status": "failed",
        })
    elif kind == "tie":
        db["account_sync_attempts"].rows.append({**db["account_sync_attempts"].rows[0], "_id": 11})
    elif kind == "wrong_run":
        db["depot_order_snapshots"].rows[1]["run_id"] = 9
    else:
        db["depot_order_snapshots"].rows[0]["orders"][0]["executed_quantity"] = None
    with pytest.raises(OrderSyncUnavailable):
        await read_order_sync(db, "account", "one")


@pytest.mark.asyncio
async def test_changed_attempt_during_read_is_rejected():
    db = database()
    collection = db["account_sync_attempts"]
    def change(read):
        if read == 2:
            collection.rows.append({
                **collection.rows[0], "_id": 11, "sync_started_at": NOW + timedelta(seconds=1),
            })
    collection.on_read = change
    with pytest.raises(OrderSyncUnavailable, match="changed"):
        await read_order_sync(db, "account", "one")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["depot_order_snapshots", "depot_order_fill_syncs"])
async def test_attempt_mutated_during_read_is_rejected(name):
    db = database()
    collection = db[name]

    def change(read):
        if read == 3:
            collection.rows[0]["sync_completed_at"] += timedelta(seconds=1)

    collection.on_read = change
    with pytest.raises(OrderSyncUnavailable, match="changed"):
        await read_order_sync(db, "account", "one")


@pytest.mark.asyncio
async def test_incomplete_fill_data_is_not_available_as_complete_history():
    db = database()
    db["depot_order_fill_syncs"].rows[0]["counts"]["discovered"] = 1
    state = await read_order_sync(db, "account", "one")
    assert state.fill_status == "unavailable"


@pytest.mark.asyncio
async def test_tied_active_snapshots_are_not_accepted():
    db = database()
    db["depot_order_snapshots"].rows.append({
        **db["depot_order_snapshots"].rows[0], "_id": 22,
    })
    with pytest.raises(OrderSyncUnavailable, match="ambiguous"):
        await read_order_sync(db, "account", "one")


@pytest.mark.asyncio
async def test_fill_rows_must_belong_to_current_complete_attempt():
    db = database()
    db["depot_order_fill_syncs"].rows[0]["counts"]["discovered"] = 1
    db["depot_orders"].rows.append({
        "account_name": "account", "depot_id": "one",
        "sync_attempt_id": 29, "execution_details_complete": True,
    })
    assert (await read_order_sync(db, "account", "one")).fill_status == "unavailable"
    db["depot_orders"].rows[0]["sync_attempt_id"] = 30
    assert (await read_order_sync(db, "account", "one")).fill_status == "complete"
    db["depot_orders"].rows[0]["execution_details_complete"] = False
    assert (await read_order_sync(db, "account", "one")).fill_status == "unavailable"


@pytest.mark.asyncio
async def test_order_resolution_rejects_non_warrants_and_resolves_wkn_only():
    state = await read_order_sync(database(), "account", "one")
    state.orders[0].isin = None

    class Finhub:
        asset_class = "Stock"

        async def get_instrument(self, identifier):
            assert identifier == "000001"
            return {
                "asset_class": self.asset_class, "isin": "DE0000000001", "wkn": "000001",
                "details": {"underlying_link": "https://example.test/US0000000001"},
            }

    finhub = Finhub()
    with pytest.raises(OrderSyncUnavailable, match="not a verified warrant"):
        await resolve_order_underlyings(state, finhub)
    finhub.asset_class = "Warrant"
    resolved = await resolve_order_underlyings(state, finhub)
    assert resolved.orders[0].isin == "DE0000000001"
    assert resolved.orders[0].underlying_isin == "US0000000001"


@pytest.mark.asyncio
async def test_monitoring_groups_split_orders_and_excludes_the_underlying(monkeypatch):
    from decimal import Decimal

    from app.models.market import Position, Ticker
    from app.models.signals import MonitoringResult
    from app.orchestrator import Pipeline

    state = await read_order_sync(database(), "account", "one")
    state.orders[0].underlying_isin = "US0000000001"
    state.orders.append(state.orders[0].model_copy(update={"order_id": "split"}))
    pipeline = Pipeline()

    async def read(_run):
        return state, None

    monkeypatch.setattr(pipeline, "_read_order_sync", read)
    result = MonitoringResult(
        positions_to_keep=[], positions_to_sell=[], excluded_symbols=[], free_positions=5,
        entry_candidates=[
            Ticker(symbol="BLOCKED", isin="US0000000001"),
            Ticker(symbol="ALLOWED", isin="US0000000002"),
        ],
    )
    holding = Position(ticker=Ticker(symbol="000001", isin="DE0000000001"), quantity=Decimal("3"), avg_cost=1)
    checked = await pipeline._monitoring_order_sync({}, result, [holding], "real", 5)
    assert checked.free_positions == 4
    assert [ticker.symbol for ticker in checked.entry_candidates] == ["ALLOWED"]
    assert checked.excluded_symbols == ["BLOCKED"]

    checked = await pipeline._monitoring_order_sync({}, result, [], "real", 5)
    assert checked.free_positions == 4


@pytest.mark.asyncio
async def test_monitoring_blocks_entries_when_order_sync_is_unavailable(monkeypatch):
    from app.models.market import Ticker
    from app.models.signals import MonitoringResult
    from app.orchestrator import Pipeline

    pipeline = Pipeline()

    async def read(_run):
        return None, "Latest sync failed"

    monkeypatch.setattr(pipeline, "_read_order_sync", read)
    result = MonitoringResult(
        positions_to_keep=[], positions_to_sell=[], excluded_symbols=[], free_positions=5,
        entry_candidates=[Ticker(symbol="A", isin="US0000000001")],
    )
    checked = await pipeline._monitoring_order_sync({}, result, [], "real", 5)
    assert checked.free_positions == 0
    assert checked.entry_candidates == []
    assert checked.order_sync_error == "Latest sync failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("portfolio_sync_id, expected_buys", [("10", ["SAFE"]), ("older", [])])
async def test_execution_rechecks_sync_and_blocks_conflicting_buys(
    monkeypatch, portfolio_sync_id, expected_buys,
):
    from decimal import Decimal

    from app.models.market import Ticker
    from app.models.signals import PlannedPosition, RiskAssessment
    from app.orchestrator import Pipeline

    state = await read_order_sync(database(), "account", "one")
    state.orders[0].underlying_isin = "US0000000001"
    pipeline = Pipeline()

    async def read(_run):
        return state, None

    monkeypatch.setattr(pipeline, "_read_order_sync", read)
    assessment = RiskAssessment(
        approved_positions=[
            PlannedPosition(
                ticker=Ticker(symbol="CONFLICT"), notional_eur=Decimal("1000"),
                target_weight=0.1, underlying_isin="US0000000001",
            ),
            PlannedPosition(
                ticker=Ticker(symbol="SAFE"), notional_eur=Decimal("1000"),
                target_weight=0.1, underlying_isin="US0000000002",
            ),
        ],
        rejected_positions=[], risk_notes={},
    )
    run = {
        "stages": {
            "risk": {"result": assessment.model_dump(mode="json")},
            "portfolio": {"result": {"account_snapshot": {
                "source": "real", "order_sync_run_id": portfolio_sync_id,
            }}},
        },
    }
    plan = await pipeline._run_execution(run)
    assert [order.ticker.symbol for order in plan.orders if order.side == "buy"] == expected_buys
    assert plan.warnings


@pytest.mark.asyncio
async def test_real_execution_blocks_unknown_underlying_with_empty_order_book(monkeypatch):
    from decimal import Decimal

    from app.models.market import Ticker
    from app.models.signals import PlannedPosition, RiskAssessment
    from app.orchestrator import Pipeline

    state = await read_order_sync(database(), "account", "one")
    state.orders = []
    pipeline = Pipeline()

    async def read(_run):
        return state, None

    monkeypatch.setattr(pipeline, "_read_order_sync", read)
    assessment = RiskAssessment(
        approved_positions=[PlannedPosition(
            ticker=Ticker(symbol="UNKNOWN"), notional_eur=Decimal("1000"), target_weight=0.1,
        )],
        rejected_positions=[], risk_notes={},
    )
    run = {
        "stages": {
            "risk": {"result": assessment.model_dump(mode="json")},
            "portfolio": {"result": {"account_snapshot": {"source": "real", "order_sync_run_id": "10"}}},
        },
    }
    plan = await pipeline._run_execution(run)
    assert not plan.orders
    assert any("unresolved underlyings" in warning for warning in plan.warnings)


@pytest.mark.asyncio
@pytest.mark.parametrize("monitoring_sync_id, expected", [("10", ["SAFE"]), ("older", [])])
async def test_real_portfolio_rechecks_monitoring_sync_and_excludes_open_underlyings(
    monkeypatch, monitoring_sync_id, expected,
):
    from decimal import Decimal

    from app.models.market import Ticker
    from app.models.signals import (
        MonitoringResult, PortfolioAccountSnapshot, SelectedWarrant, WarrantSelectionResult,
    )
    from app.orchestrator import Pipeline

    state = await read_order_sync(database(), "account", "one")
    state.orders[0].underlying_isin = "US0000000001"
    pipeline = Pipeline()

    async def read(_run):
        return state, None

    async def holdings(_run):
        return []

    async def snapshot(*_args, **_kwargs):
        return PortfolioAccountSnapshot(
            source="real", available_cash_eur=Decimal("10000"), nav_eur=Decimal("10000"),
        )

    monkeypatch.setattr(pipeline, "_read_order_sync", read)
    monkeypatch.setattr(pipeline, "_fetch_holdings", holdings)
    monkeypatch.setattr(pipeline, "_fetch_portfolio_account_snapshot", snapshot)
    selection = WarrantSelectionResult(selected=[
        SelectedWarrant(
            underlying=Ticker(symbol="OPEN", isin="US0000000001"),
            warrant_isin="W1", warrant_wkn="OPEN", score=1, rationale="test",
        ),
        SelectedWarrant(
            underlying=Ticker(symbol="SAFE", isin="US0000000002"),
            warrant_isin="W2", warrant_wkn="SAFE", score=1, rationale="test",
        ),
    ], skipped=[])
    monitoring_state = state.model_copy(update={"run_id": monitoring_sync_id})
    monitoring = MonitoringResult(
        positions_to_sell=[], positions_to_keep=[], entry_candidates=[],
        free_positions=2, excluded_symbols=[], order_sync=monitoring_state,
    )
    run = {
        "config_overrides": {"portfolio": {"max_positions": 2, "slippage_bps": 0}},
        "stages": {
            "monitoring": {"result": monitoring.model_dump(mode="json")},
            "warrant_selection": {"result": selection.model_dump(mode="json")},
        },
    }
    proposal = await pipeline._run_portfolio(run)
    assert [position.ticker.symbol for position in proposal.new_positions] == expected
    if monitoring_sync_id != "10":
        assert "changed since Monitoring" in proposal.sizing_blocked_reason
