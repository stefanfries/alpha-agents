from copy import deepcopy
from decimal import Decimal

import pytest

from app.agents.execution import TradeExecutionAgent
from app.models.market import Ticker
from app.models.signals import ExecutionPlan, PlannedPosition
from app.orchestrator import Pipeline
from app.pipeline_lifecycle import PIPELINE_STAGES


@pytest.mark.asyncio
async def test_execution_dry_run_does_not_raise():
    from app.models.signals import RiskAssessment

    ticker = Ticker(symbol="AAPL")
    agent = TradeExecutionAgent(dry_run=True, min_trade_eur=100.0, order_type="limit")
    result = await agent.run(
        RiskAssessment(
            approved_positions=[
                PlannedPosition(
                    ticker=ticker,
                    notional_eur=Decimal("500"),
                    target_weight=0.05,
                )
            ],
            rejected_positions=[],
            risk_notes={},
        )
    )
    assert len(result.orders) == 1
    assert result.orders[0].side == "buy"


@pytest.mark.asyncio
async def test_non_hitl_pipeline_auto_approves_each_stage_and_completes(monkeypatch):
    class FakeCollection:
        def __init__(self) -> None:
            self.run = {
                "execution_id": "execution-1",
                "hitl_mode": False,
                "current_stage": PIPELINE_STAGES[0],
                "status": "running",
                "stages": {
                    stage: {"status": "pending"}
                    for stage in PIPELINE_STAGES
                },
            }
            self.run["stages"][PIPELINE_STAGES[0]]["status"] = "running"

        async def find_one(self, _query: dict) -> dict:
            return deepcopy(self.run)

        async def update_one(self, _query: dict, update: dict) -> None:
            for path, value in update["$set"].items():
                target = self.run
                parts = path.split(".")
                for part in parts[:-1]:
                    target = target.setdefault(part, {})
                target[parts[-1]] = value

    collection = FakeCollection()
    monkeypatch.setattr("app.pipeline_lifecycle.executions_collection", lambda: collection)
    pipeline = Pipeline()
    dispatched: list[str] = []

    async def dispatch(stage: str, _run: dict) -> ExecutionPlan:
        dispatched.append(stage)
        return ExecutionPlan(orders=[], skipped=[])

    monkeypatch.setattr(pipeline, "_dispatch", dispatch)
    await pipeline.run_stage("execution-1", PIPELINE_STAGES[0])

    assert dispatched == list(PIPELINE_STAGES)
    assert all(
        collection.run["stages"][stage]["status"] == "approved"
        for stage in PIPELINE_STAGES
    )
    assert collection.run["current_stage"] == PIPELINE_STAGES[-1]
    assert collection.run["status"] == "complete"


@pytest.mark.asyncio
@pytest.mark.parametrize("hitl_mode", [True, None])
async def test_hitl_pipeline_pauses_after_each_stage_by_default(monkeypatch, hitl_mode):
    class FakeCollection:
        def __init__(self) -> None:
            self.run = {
                "execution_id": "execution-1",
                "current_stage": PIPELINE_STAGES[0],
                "status": "running",
                "stages": {
                    stage: {"status": "pending"}
                    for stage in PIPELINE_STAGES
                },
            }
            self.run["stages"][PIPELINE_STAGES[0]]["status"] = "running"
            if hitl_mode is not None:
                self.run["hitl_mode"] = hitl_mode

        async def find_one(self, _query: dict) -> dict:
            return deepcopy(self.run)

        async def update_one(self, _query: dict, update: dict) -> None:
            for path, value in update["$set"].items():
                target = self.run
                parts = path.split(".")
                for part in parts[:-1]:
                    target = target.setdefault(part, {})
                target[parts[-1]] = value

    collection = FakeCollection()
    monkeypatch.setattr("app.pipeline_lifecycle.executions_collection", lambda: collection)
    pipeline = Pipeline()
    dispatched: list[str] = []

    async def dispatch(stage: str, _run: dict) -> ExecutionPlan:
        dispatched.append(stage)
        return ExecutionPlan(orders=[], skipped=[])

    monkeypatch.setattr(pipeline, "_dispatch", dispatch)
    await pipeline.run_stage("execution-1", PIPELINE_STAGES[0])

    assert dispatched == [PIPELINE_STAGES[0]]
    assert collection.run["stages"][PIPELINE_STAGES[0]]["status"] == "awaiting_review"
    assert collection.run["stages"][PIPELINE_STAGES[1]]["status"] == "pending"
    assert collection.run["status"] == "awaiting_review"


@pytest.mark.asyncio
async def test_failed_stage_persists_error_state(monkeypatch):
    class FakeCollection:
        def __init__(self) -> None:
            self.run = {
                "execution_id": "execution-1",
                "stages": {"universe": {"status": "running"}},
            }

        async def find_one(self, _query: dict) -> dict:
            return deepcopy(self.run)

        async def update_one(self, _query: dict, update: dict) -> None:
            self.update = update

    collection = FakeCollection()
    monkeypatch.setattr(
        "app.pipeline_lifecycle.executions_collection", lambda: collection
    )
    pipeline = Pipeline()

    async def fail_dispatch(_stage: str, _run: dict):
        raise RuntimeError("test stage failure")

    monkeypatch.setattr(pipeline, "_dispatch", fail_dispatch)

    await pipeline.run_stage("execution-1", "universe")

    updates = collection.update["$set"]
    assert updates["stages.universe.status"] == "error"
    assert "RuntimeError: test stage failure" in updates["stages.universe.error"]
    assert updates["status"] == "error"


@pytest.mark.asyncio
async def test_non_dry_run_execution_only_generates_plan(caplog):
    from app.models.signals import RiskAssessment

    result = await TradeExecutionAgent(
        dry_run=False, min_trade_eur=100.0, order_type="limit",
    ).run(RiskAssessment(
        approved_positions=[PlannedPosition(
            ticker=Ticker(symbol="AAPL"),
            notional_eur=Decimal("500"),
            target_weight=0.05,
        )],
        rejected_positions=[],
        risk_notes={},
    ))

    assert len(result.orders) == 1
    assert "Broker submission is not implemented" in caplog.text
