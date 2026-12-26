import asyncio
from typing import Any

from app.db import executions_collection
from app.orchestrator import PIPELINE_STAGES, get_pipeline


_background_tasks: set[asyncio.Task] = set()


def schedule_pipeline_stage(execution_id: str, stage: str) -> None:
    task = asyncio.create_task(get_pipeline().run_stage(execution_id, stage))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def persist_and_start_execution(execution: dict[str, Any]) -> None:
    await executions_collection().insert_one(execution)
    schedule_pipeline_stage(execution["execution_id"], PIPELINE_STAGES[0])


async def approve_execution_stage(execution_id: str, stage: str) -> str | None:
    stage_index = PIPELINE_STAGES.index(stage)
    if stage_index + 1 < len(PIPELINE_STAGES):
        next_stage = PIPELINE_STAGES[stage_index + 1]
        updates: dict[str, Any] = {
            f"stages.{stage}.status": "approved",
            "current_stage": next_stage,
            f"stages.{next_stage}.status": "running",
            "status": "running",
        }
        await executions_collection().update_one(
            {"execution_id": execution_id},
            {"$set": updates},
        )
        schedule_pipeline_stage(execution_id, next_stage)
        return next_stage

    await executions_collection().update_one(
        {"execution_id": execution_id},
        {"$set": {f"stages.{stage}.status": "approved", "status": "complete"}},
    )
    return None


async def restart_execution_from_stage(
    execution_id: str,
    from_stage: str,
    config_updates: dict[str, Any],
) -> None:
    stage_index = PIPELINE_STAGES.index(from_stage)
    updates: dict[str, Any] = {}
    for stage in PIPELINE_STAGES[stage_index:]:
        updates[f"stages.{stage}.status"] = "pending"
        updates[f"stages.{stage}.result"] = None
        updates[f"stages.{stage}.error"] = None
        updates[f"stages.{stage}.progress"] = None
    updates["current_stage"] = from_stage
    updates[f"stages.{from_stage}.status"] = "running"
    updates["status"] = "running"
    updates.update(config_updates)

    await executions_collection().update_one(
        {"execution_id": execution_id},
        {"$set": updates},
    )
    schedule_pipeline_stage(execution_id, from_stage)
