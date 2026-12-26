from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.agents.execution import TradeExecutionAgent
from app.config import settings
from app.execution_order_safety import apply_execution_order_safety
from app.models.signals import ExecutionPlan, RiskAssessment
from app.order_sync import OrderSyncState

if TYPE_CHECKING:
    from app.orchestrator import Pipeline


async def run_execution(
    pipeline: Pipeline,
    run: dict[str, Any],
) -> ExecutionPlan:
    assessment = RiskAssessment.model_validate(run["stages"]["risk"]["result"])
    snapshot_data = (
        run.get("stages", {}).get("portfolio", {}).get("result") or {}
    ).get("account_snapshot") or {}
    state: OrderSyncState | None = None
    error: str | None = None
    if snapshot_data.get("source") == "real":
        state, error = await pipeline._read_order_sync(run)
    warnings = apply_execution_order_safety(assessment, snapshot_data, state, error)
    plan = await TradeExecutionAgent(
        dry_run=settings.execution.dry_run,
        min_trade_eur=settings.execution.min_trade_eur,
        order_type=settings.execution.order_type,
    ).run(assessment)
    plan.warnings.extend(warnings)
    return plan
