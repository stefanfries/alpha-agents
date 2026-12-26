from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Literal

from app import warrant_availability
from app.agents.warrant_selection import WarrantSelectionAgent
from app.config import resolve_warrant_selection_settings, settings
from app.db import update_stage_progress
from app.models.signals import (
    MonitoringResult,
    SelectionResult,
    WarrantSelectionResult,
)
from app.pipeline_policies import screening_market_gate
from app.tools.finhub import FinHubTool
from app.warrant_selection_context import build_warrant_selection_context

if TYPE_CHECKING:
    from app.orchestrator import Pipeline

logger = logging.getLogger(__name__)


async def run_warrant_selection(
    pipeline: Pipeline,
    run: dict[str, Any],
) -> WarrantSelectionResult:
    execution_id = run["execution_id"]
    monitoring_data = run["stages"]["monitoring"]["result"]
    monitoring = MonitoringResult.model_validate(monitoring_data)
    screening = SelectionResult.model_validate(run["stages"]["screening"]["result"])
    gate = screening_market_gate(run, screening)
    blocked = gate.status == "blocked" or (
        monitoring.market_gate is not None and monitoring.market_gate.status == "blocked"
    )
    ranking_metric = run.get("config_overrides", {}).get("screening", {}).get(
        "ranking_metric", settings.screening.ranking_metric,
    )
    if blocked:
        logger.warning(
            "Market gate blocked new entries; searching eligible challengers for advisory comparison"
        )
    context = build_warrant_selection_context(
        run,
        screening,
        monitoring,
        blocked=blocked,
        ranking_metric=ranking_metric,
    )

    # Absence from the ENTRY shortlist is normal for incumbents. Monitoring ranks
    # use the full evaluated universe; missing ranks here mean unavailable/invalid data.
    unranked_incumbents = context.challenger_ranking.unranked_incumbents
    if unranked_incumbents:
        logger.warning(
            "Challenger discovery: retained underlyings lack valid %s ranks: %s; "
            "benchmark uses ranked holdings only",
            ranking_metric,
            ", ".join(unranked_incumbents),
        )
    for symbol in context.unresolved_roll_symbols:
        logger.info(
            "Roll candidate %s has no underlying ISIN in screening — cannot search replacement",
            symbol,
        )

    async def on_progress(
        phase: Literal["entry", "roll"],
        done: int,
        total: int,
        active: list[str],
    ) -> None:
        await update_stage_progress(execution_id, "warrant_selection", {
            "phase": phase,
            "done": done,
            "total": total,
            "active": active,
            "challenger_count": len(context.challenger_ranking.symbols),
        })

    overrides = await warrant_availability.overrides_map()
    warrant_settings = resolve_warrant_selection_settings(
        run.get("config_overrides", {}).get("warrant_selection", {})
    )
    async with FinHubTool() as finhub:
        await pipeline._wake_finhub(execution_id, finhub, "warrant_selection")
        result = await WarrantSelectionAgent(
            finhub=finhub,
            prices=context.prices,
            min_days_to_expiry=warrant_settings.min_days_to_expiry,
            max_days_to_expiry=warrant_settings.max_days_to_expiry,
            strike_min_factor=warrant_settings.strike_min_factor,
            strike_max_factor=warrant_settings.strike_max_factor,
            min_score=warrant_settings.min_score,
            spread_max_pct=warrant_settings.spread_max_pct,
            atm_band_fallback=warrant_settings.atm_band_fallback,
            max_selected=0 if blocked else monitoring.free_positions,
            isin_overrides=overrides,
            on_progress=on_progress,
            roll_candidates=context.roll_candidates,
            roll_min_improvement=warrant_settings.roll_min_improvement,
            challenger_symbols=context.challenger_ranking.symbols,
        ).run(SelectionResult(
            selected=context.candidates,
            scores={ticker.symbol: 1.0 for ticker in context.candidates},
            rationale={},
        ))

    result.challenger_ranking_metric = ranking_metric
    result.challenger_benchmark_symbol = context.challenger_ranking.benchmark_symbol
    result.challenger_benchmark_rank = context.challenger_ranking.benchmark_rank
    result.challenger_unranked_incumbents = unranked_incumbents
    result.entry_blocked_by_market_gate = blocked
    return result
