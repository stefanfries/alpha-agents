import asyncio
import logging
import traceback
from typing import Any, Protocol

from app.db import executions_collection

logger = logging.getLogger(__name__)

PIPELINE_STAGES = (
    "universe",
    "research",
    "screening",
    "monitoring",
    "warrant_selection",
    "portfolio",
    "risk",
    "execution",
)


class StagePipeline(Protocol):
    async def _dispatch(self, stage: str, run: dict[str, Any]) -> Any: ...

    async def run_stage(self, execution_id: str, stage: str) -> None: ...


_background_tasks: set[asyncio.Task] = set()


def schedule_pipeline_stage(execution_id: str, stage: str) -> None:
    from app.orchestrator import get_pipeline

    task = asyncio.create_task(get_pipeline().run_stage(execution_id, stage))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def run_pipeline_stage(
    pipeline: StagePipeline,
    execution_id: str,
    stage: str,
) -> None:
    coll = executions_collection()
    run = await coll.find_one({"execution_id": execution_id})
    if run is None:
        logger.error("run_stage: execution %r not found", execution_id)
        return
    try:
        result = await pipeline._dispatch(stage, run)
        hitl_mode = run.get("hitl_mode", True)
        updates = {
            f"stages.{stage}.result": result.model_dump(mode="json"),
            f"stages.{stage}.status": "awaiting_review" if hitl_mode else "approved",
            "current_stage": stage,
        }
        next_stage = None
        if hitl_mode:
            updates["status"] = "awaiting_review"
        else:
            next_index = PIPELINE_STAGES.index(stage) + 1
            if next_index < len(PIPELINE_STAGES):
                next_stage = PIPELINE_STAGES[next_index]
                updates.update({
                    "current_stage": next_stage,
                    f"stages.{next_stage}.status": "running",
                    "status": "running",
                })
            else:
                updates["status"] = "complete"
        await coll.update_one(
            {"execution_id": execution_id},
            {"$set": updates},
        )
        if not hitl_mode and next_stage:
            await pipeline.run_stage(execution_id, next_stage)
    except Exception:
        tb = traceback.format_exc()
        logger.exception("Stage %r failed for execution %s", stage, execution_id)
        await coll.update_one(
            {"execution_id": execution_id},
            {"$set": {
                f"stages.{stage}.status": "error",
                f"stages.{stage}.error": tb,
                "status": "error",
            }},
        )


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
