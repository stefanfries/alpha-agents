import asyncio
import uuid
from datetime import datetime, timezone
from typing import Annotated, Any

import numpy as np
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app import warrant_availability
from app.agents.monitoring import MonitoringAgent
from app.config import resolve_warrant_selection_settings, settings
from app.db import executions_collection, quant_systems_collection
from app.formatting import register_currency_filters
from app.models.signals import (
    MonitoringResult,
    PortfolioProposal,
    RiskAssessment,
    SelectionResult,
    WarrantSelectionResult,
)
from app.orchestrator import PIPELINE_STAGES, get_pipeline
from app.policies.screening_ranking import build_screening_ranks
from app.policies.trend_detection import (
    TrendDetectionPolicyConfig,
)
from app.portfolio_review import build_portfolio_action_tables
from app.risk_visualization import build_risk_view
from app.tools.finhub import FinHubTool
from app.routes.charts import router as charts_router


router = APIRouter(prefix="/quant-systems")
router.include_router(charts_router)
templates = Jinja2Templates(directory="app/templates")
register_currency_filters(templates.env)

STAGES = PIPELINE_STAGES

STAGE_LABELS: dict[str, str] = {
    "universe": "Universe",
    "research": "Research",
    "screening": "Screening",
    "monitoring": "Monitoring",
    "warrant_selection": "Warrant Selection",
    "portfolio": "Portfolio",
    "risk": "Risk",
    "execution": "Execution",
}

_NO_ID = {"_id": 0}

# Keep task references alive to prevent GC before completion
_bg_tasks: set[asyncio.Task] = set()


def _fire(coro) -> None:
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


def _stage_ctx(execution: dict, current_stage: str) -> dict:
    s_data = execution.get("stages", {}).get(current_stage, {})
    result = s_data.get("result") or {}
    gate = result.get("market_gate") or {}
    symbol = gate.get("benchmark_symbol", "")
    matching_indices = [
        index for index, benchmark in settings.research.market_regime_symbols.items()
        if benchmark == symbol and symbol
    ]
    regime = (
        (execution.get("stages", {}).get("screening") or {}).get("result") or {}
    ).get("market_regime") or {}
    if len(matching_indices) == 1:
        index = matching_indices[0]
        benchmark_name = settings.research.market_regime_display_names.get(index, index)
    elif regime.get("symbol") == symbol:
        benchmark_name = regime.get("display_name") or symbol
    else:
        benchmark_name = symbol
    return {
        "execution": execution,
        "execution_id": execution["execution_id"],
        "qs_id": execution["quant_system_id"],
        "current_stage": current_stage,
        "stages": STAGES,
        "stage_labels": STAGE_LABELS,
        "stage_status": s_data.get("status", "pending"),
        "stage_result": s_data.get("result"),
        "stage_error": s_data.get("error"),
        "stage_progress": s_data.get("progress"),
        "market_gate_benchmark_name": benchmark_name,
    }


# ---------------------------------------------------------------------------
# Per-QS execution list
# ---------------------------------------------------------------------------

@router.get("/{qs_id}/executions", response_class=HTMLResponse)
async def list_qs_executions(request: Request, qs_id: str) -> HTMLResponse:
    qs = await quant_systems_collection().find_one({"quant_system_id": qs_id}, _NO_ID)
    executions = await executions_collection().find({"quant_system_id": qs_id}, _NO_ID).sort("created_at", -1).to_list()
    return templates.TemplateResponse(request, "executions/list.html", {"executions": executions, "qs": qs})


# ---------------------------------------------------------------------------
# New execution — reads config from parent QuantSystem
# ---------------------------------------------------------------------------

@router.post("/{qs_id}/executions", response_class=RedirectResponse)
async def create_execution(
    qs_id: str,
    hitl_mode: Annotated[bool, Form()] = True,
) -> RedirectResponse:
    qs = await quant_systems_collection().find_one({"quant_system_id": qs_id}, _NO_ID)
    if qs is None:
        return RedirectResponse(url=f"/quant-systems/{qs_id}/executions", status_code=303)
    execution_id = uuid.uuid4().hex[:6]
    execution_doc = {
        "execution_id": execution_id,
        "quant_system_id": qs_id,
        "created_at": datetime.now(timezone.utc),
        "indices": qs["indices"],
        "capital_eur": qs["capital_eur"],
        "hitl_mode": hitl_mode,
        "config_overrides": dict(qs.get("config_overrides", {})),
        "current_stage": STAGES[0],
        "status": "running",
        "stages": {s: {"status": "pending"} for s in STAGES},
    }
    execution_doc["stages"][STAGES[0]]["status"] = "running"
    await executions_collection().insert_one(execution_doc)
    _fire(get_pipeline().run_stage(execution_id, STAGES[0]))
    return RedirectResponse(url=f"/quant-systems/{qs_id}/executions/{execution_id}", status_code=303)


# ---------------------------------------------------------------------------
# Execution detail — redirect to current stage
# ---------------------------------------------------------------------------

@router.get("/{qs_id}/executions/{execution_id}", response_class=RedirectResponse)
async def execution_detail(qs_id: str, execution_id: str) -> RedirectResponse:
    execution = await executions_collection().find_one({"execution_id": execution_id}, _NO_ID)
    stage = execution["current_stage"] if execution else STAGES[0]
    return RedirectResponse(url=f"/quant-systems/{qs_id}/executions/{execution_id}/stages/{stage}")


# ---------------------------------------------------------------------------
# Stage review pages
# ---------------------------------------------------------------------------

@router.get("/{qs_id}/executions/{execution_id}/stages/{stage}", response_class=HTMLResponse)
async def stage_review(request: Request, qs_id: str, execution_id: str, stage: str) -> HTMLResponse:
    execution = await executions_collection().find_one({"execution_id": execution_id}, _NO_ID)
    ctx = _stage_ctx(execution, stage)
    if stage == "screening":
        screening_overrides = execution.get("config_overrides", {}).get("screening", {})
        ctx["screening_cfg"] = {**settings.screening.model_dump(), **screening_overrides}
    if stage == "universe" and ctx.get("stage_result"):
        adr_isins = ctx["stage_result"].get("adr_isins", [])
        ctx["availability"] = await warrant_availability.availability_map(adr_isins)
    if stage == "warrant_selection":
        ws_overrides = execution.get("config_overrides", {}).get("warrant_selection", {}) if execution else {}
        ws_cfg = resolve_warrant_selection_settings(ws_overrides)
        ctx["warrant_selection_cfg"] = {
            "min_months": max(1, int(round(ws_cfg.min_days_to_expiry / 30))),
            "max_months": max(1, int(round(ws_cfg.max_days_to_expiry / 30))),
            "strike_min_factor": ws_cfg.strike_min_factor,
            "strike_max_factor": ws_cfg.strike_max_factor,
            "min_score": ws_cfg.min_score,
            "spread_max_pct": ws_cfg.spread_max_pct,
            "roll_min_improvement": ws_cfg.roll_min_improvement,
        }
    if stage == "risk" and execution:
        risk_overrides = execution.get("config_overrides", {}).get("risk", {})
        ctx["risk_cfg"] = settings.risk.model_dump() | risk_overrides
        portfolio_result = (execution.get("stages", {}).get("portfolio") or {}).get("result")
        warrant_result = (execution.get("stages", {}).get("warrant_selection") or {}).get("result")
        if ctx.get("stage_result") and portfolio_result and warrant_result:
            ctx["risk_view"] = build_risk_view(
                PortfolioProposal.model_validate(portfolio_result),
                RiskAssessment.model_validate(ctx["stage_result"]),
                WarrantSelectionResult.model_validate(warrant_result),
                max_positions=get_pipeline()._portfolio_max_positions(execution),
                max_position_multiple=risk_overrides.get(
                    "max_position_multiple", settings.risk.max_position_multiple
                ),
            )
    if stage == "monitoring" and execution:
        screening = (execution.get("stages", {}).get("screening", {}) or {}).get("result") or {}
        ranking_metric = execution.get("config_overrides", {}).get("screening", {}).get(
            "ranking_metric", settings.screening.ranking_metric,
        )
        screening_result = SelectionResult.model_validate(
            {"selected": [], "scores": {}, "rationale": {}} | screening
        )
        ranks = build_screening_ranks(screening_result, ranking_metric)
        ctx["monitoring_rank_label"] = {"tq60": "TQ-60", "tq20": "TQ-20", "tsi": "TSI"}[ranking_metric]
        ctx["monitoring_ranks"] = ranks
        if ctx.get("stage_result"):
            monitoring_result = dict(ctx["stage_result"])
            enabled_break_rules = TrendDetectionPolicyConfig.from_mapping(
                {**settings.screening.model_dump(),
                 **execution.get("config_overrides", {}).get("screening", {})}
            ).exit_enabled_rules()
            for field in ("positions_to_sell", "positions_to_roll", "positions_to_keep"):
                monitoring_result[field] = sorted(
                    [dict(position) for position in monitoring_result.get(field) or []],
                    key=lambda position: ranks.get(position.get("underlying_symbol"), {}).get("rank", float("inf")),
                )
                for position in monitoring_result[field]:
                    symbol = position.get("underlying_symbol")
                    if (
                        screening_result.trend_signals.get(symbol) == "BREAK"
                        and position.get("trend_status") == "trend degraded"
                    ):
                        position["trend_status"], position["trend_status_detail"] = MonitoringAgent.break_description(
                            screening_result.policy_results.get(symbol, {}),
                            enabled_break_rules,
                            break_policy_values=screening_result.break_policy_results.get(symbol),
                            last_break_age_bars=screening_result.last_break_age_bars.get(symbol),
                        )
            ctx["stage_result"] = monitoring_result
        mon_overrides = execution.get("config_overrides", {}).get("monitoring", {})
        wh_overrides = mon_overrides.get("warrant_health", {}) if mon_overrides else {}
        defs = settings.monitoring.warrant_health
        ctx["monitoring_health_cfg"] = {
            "spread_max_pct":       wh_overrides.get("spread_max_pct",       defs.spread_max_pct),
            "leverage_min":         wh_overrides.get("leverage_min",         defs.leverage_min),
            "leverage_max":         wh_overrides.get("leverage_max",         defs.leverage_max),
            "delta_min":            wh_overrides.get("delta_min",            defs.delta_min),
            "delta_max":            wh_overrides.get("delta_max",            defs.delta_max),
            "min_days_to_maturity": wh_overrides.get("min_days_to_maturity", defs.min_days_to_maturity),
        }
    if stage == "portfolio" and ctx.get("stage_result"):
        monitoring_data = (execution.get("stages", {}).get("monitoring", {}) or {}).get("result")
        warrant_selection_data = (execution.get("stages", {}).get("warrant_selection", {}) or {}).get("result")
        ctx["portfolio_actions"] = build_portfolio_action_tables(
            PortfolioProposal.model_validate(ctx["stage_result"]),
            MonitoringResult.model_validate(monitoring_data) if monitoring_data else None,
            WarrantSelectionResult.model_validate(warrant_selection_data) if warrant_selection_data else None,
        )
    if stage == "universe" and request.query_params.get("partial") == "1":
        return templates.TemplateResponse(request, "stages/partials/universe_stage_body.html", ctx)
    return templates.TemplateResponse(request, f"stages/{stage}.html", ctx)


# ---------------------------------------------------------------------------
# Approve — triggers the next stage
# ---------------------------------------------------------------------------

@router.post("/{qs_id}/executions/{execution_id}/stages/{stage}/approve", response_class=RedirectResponse)
async def approve_stage(
    qs_id: str,
    execution_id: str,
    stage: str,
    kept: Annotated[list[str] | None, Form()] = None,
) -> RedirectResponse:
    idx = STAGES.index(stage)
    if idx + 1 < len(STAGES):
        next_stage = STAGES[idx + 1]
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
        _fire(get_pipeline().run_stage(execution_id, next_stage))
        return RedirectResponse(url=f"/quant-systems/{qs_id}/executions/{execution_id}/stages/{next_stage}", status_code=303)

    await executions_collection().update_one(
        {"execution_id": execution_id},
        {"$set": {f"stages.{stage}.status": "approved", "status": "complete"}},
    )
    return RedirectResponse(url=f"/quant-systems/{qs_id}/executions/{execution_id}/stages/{stage}", status_code=303)


# ---------------------------------------------------------------------------
# Restart — re-runs from the chosen stage
# ---------------------------------------------------------------------------

@router.post("/{qs_id}/executions/{execution_id}/stages/{stage}/restart", response_class=RedirectResponse)
async def restart_stage(
    qs_id: str,
    execution_id: str,
    stage: str,
    from_stage: Annotated[str, Form()],
    policies_submitted: Annotated[str | None, Form()] = None,
    ranking_metric: Annotated[str | None, Form()] = None,
    top_n: Annotated[str | None, Form()] = None,
    market_gate_supertrend: Annotated[str | None, Form()] = None,
    market_gate_red_regime: Annotated[str | None, Form()] = None,
    policy_supertrend: Annotated[str | None, Form()] = None,
    policy_ema20_rising: Annotated[str | None, Form()] = None,
    policy_adx_above: Annotated[str | None, Form()] = None,
    policy_adx_rising: Annotated[str | None, Form()] = None,
    policy_price_above_ema50: Annotated[str | None, Form()] = None,
    policy_tq60_above: Annotated[str | None, Form()] = None,
    policy_tq20_above: Annotated[str | None, Form()] = None,
    policy_tq60_min: Annotated[str | None, Form()] = None,
    policy_tq20_min: Annotated[str | None, Form()] = None,
    policy_tsi_above: Annotated[str | None, Form()] = None,
    policy_tsi_rising: Annotated[str | None, Form()] = None,
    policy_tsi_new_min: Annotated[str | None, Form()] = None,
    new_min_true: Annotated[str | None, Form()] = None,
    policy_supertrend_break: Annotated[str | None, Form()] = None,
    policy_ema20_falling_break: Annotated[str | None, Form()] = None,
    policy_adx_below_break: Annotated[str | None, Form()] = None,
    policy_adx_falling_break: Annotated[str | None, Form()] = None,
    policy_price_below_ema50_break: Annotated[str | None, Form()] = None,
    policy_tsi_falling_break: Annotated[str | None, Form()] = None,
    policy_tsi_below_break: Annotated[str | None, Form()] = None,
    policy_tsi_break_max: Annotated[str | None, Form()] = None,
    break_min_true: Annotated[str | None, Form()] = None,
    maturity_range_submitted: Annotated[str | None, Form()] = None,
    ws_min_months: Annotated[str | None, Form()] = None,
    ws_max_months: Annotated[str | None, Form()] = None,
    ws_strike_min_factor: Annotated[str | None, Form()] = None,
    ws_strike_max_factor: Annotated[str | None, Form()] = None,
    ws_min_score: Annotated[str | None, Form()] = None,
    ws_spread_max_pct: Annotated[str | None, Form()] = None,
    monitoring_health_submitted: Annotated[str | None, Form()] = None,
    wh_spread_max_pct: Annotated[str | None, Form()] = None,
    wh_leverage_min: Annotated[str | None, Form()] = None,
    wh_leverage_max: Annotated[str | None, Form()] = None,
    wh_delta_min: Annotated[str | None, Form()] = None,
    wh_delta_max: Annotated[str | None, Form()] = None,
    wh_min_days_to_maturity: Annotated[str | None, Form()] = None,
    risk_limits_submitted: Annotated[str | None, Form()] = None,
    risk_max_position_multiple: Annotated[str | None, Form()] = None,
    risk_max_sector_pct: Annotated[str | None, Form()] = None,
) -> RedirectResponse:
    idx = STAGES.index(from_stage)
    updates: dict = {}
    for s in STAGES[idx:]:
        updates[f"stages.{s}.status"] = "pending"
        updates[f"stages.{s}.result"] = None
        updates[f"stages.{s}.error"] = None
        updates[f"stages.{s}.progress"] = None
    updates["current_stage"] = from_stage
    updates[f"stages.{from_stage}.status"] = "running"
    updates["status"] = "running"

    if policies_submitted is not None:
        try:
            parsed_top_n = int(top_n) if top_n not in (None, "") else settings.screening.top_n
        except (ValueError, TypeError):
            parsed_top_n = settings.screening.top_n
        safe_top_n = max(1, parsed_top_n)
        allowed_ranking_metrics = {"tq60", "tq20", "tsi"}
        safe_ranking_metric = (
            ranking_metric
            if ranking_metric in allowed_ranking_metrics
            else settings.screening.ranking_metric
        )
        parsed_new_min: int | None = None
        parsed_break_min: int | None = None
        parsed_tq60_min: float = 0.05
        parsed_tq20_min: float = 0.0
        try:
            parsed_new_min = int(new_min_true) if new_min_true not in (None, "") else None
        except ValueError:
            parsed_new_min = None
        try:
            parsed_break_min = int(break_min_true) if break_min_true not in (None, "") else None
        except ValueError:
            parsed_break_min = None
        try:
            parsed_tq60_min = float(policy_tq60_min) if policy_tq60_min not in (None, "") else 0.05
        except (ValueError, TypeError):
            parsed_tq60_min = 0.05
        try:
            parsed_tq20_min = float(policy_tq20_min) if policy_tq20_min not in (None, "") else 0.0
        except (ValueError, TypeError):
            parsed_tq20_min = 0.0
        try:
            parsed_tsi_new_min = float(policy_tsi_new_min) if policy_tsi_new_min not in (None, "") else 25.0
        except (ValueError, TypeError):
            parsed_tsi_new_min = 25.0
        try:
            parsed_tsi_break_max = float(policy_tsi_break_max) if policy_tsi_break_max not in (None, "") else 20.0
        except (ValueError, TypeError):
            parsed_tsi_break_max = 20.0
        if not np.isfinite(parsed_tq60_min):
            parsed_tq60_min = 0.05
        if not np.isfinite(parsed_tq20_min):
            parsed_tq20_min = 0.0
        if not np.isfinite(parsed_tsi_new_min):
            parsed_tsi_new_min = 25.0
        if not np.isfinite(parsed_tsi_break_max):
            parsed_tsi_break_max = 20.0
        parsed_tq60_min = max(0.0, min(parsed_tq60_min, 1.0))
        parsed_tq20_min = max(0.0, min(parsed_tq20_min, 1.0))
        parsed_tsi_new_min = max(-100.0, min(parsed_tsi_new_min, 100.0))
        parsed_tsi_break_max = max(-100.0, min(parsed_tsi_break_max, 100.0))
        new_selected = sum(
            [
                policy_supertrend is not None,
                policy_ema20_rising is not None,
                policy_adx_above is not None,
                policy_adx_rising is not None,
                policy_price_above_ema50 is not None,
                policy_tq60_above is not None,
                policy_tq20_above is not None,
                policy_tsi_above is not None,
                policy_tsi_rising is not None,
            ]
        )
        break_selected = sum(
            [
                policy_supertrend_break is not None,
                policy_ema20_falling_break is not None,
                policy_adx_below_break is not None,
                policy_adx_falling_break is not None,
                policy_price_below_ema50_break is not None,
                policy_tsi_falling_break is not None,
                policy_tsi_below_break is not None,
            ]
        )
        safe_new_min = None
        safe_break_min = None
        if parsed_new_min is not None and new_selected > 0:
            safe_new_min = max(1, min(parsed_new_min, new_selected))
        if parsed_break_min is not None and break_selected > 0:
            safe_break_min = max(1, min(parsed_break_min, break_selected))
        updates["config_overrides.screening"] = {
            "top_n": safe_top_n,
            "ranking_metric": safe_ranking_metric,
            "market_gate_supertrend": market_gate_supertrend is not None,
            "market_gate_red_regime": market_gate_red_regime is not None,
            "policy_supertrend": policy_supertrend is not None,
            "policy_ema20_rising": policy_ema20_rising is not None,
            "policy_adx_above": policy_adx_above is not None,
            "policy_adx_rising": policy_adx_rising is not None,
            "policy_price_above_ema50": policy_price_above_ema50 is not None,
            "policy_tq60_above": policy_tq60_above is not None,
            "policy_tq20_above": policy_tq20_above is not None,
            "policy_tq60_min": parsed_tq60_min,
            "policy_tq20_min": parsed_tq20_min,
            "policy_tsi_above": policy_tsi_above is not None,
            "policy_tsi_rising": policy_tsi_rising is not None,
            "policy_tsi_new_min": parsed_tsi_new_min,
            "new_min_true": safe_new_min,
            "policy_supertrend_break": policy_supertrend_break is not None,
            "policy_ema20_falling_break": policy_ema20_falling_break is not None,
            "policy_adx_below_break": policy_adx_below_break is not None,
            "policy_adx_falling_break": policy_adx_falling_break is not None,
            "policy_price_below_ema50_break": policy_price_below_ema50_break is not None,
            "policy_tsi_falling_break": policy_tsi_falling_break is not None,
            "policy_tsi_below_break": policy_tsi_below_break is not None,
            "policy_tsi_break_max": parsed_tsi_break_max,
            "break_min_true": safe_break_min,
        }

    if maturity_range_submitted is not None:
        try:
            parsed_min_months = int(ws_min_months) if ws_min_months not in (None, "") else 9
        except ValueError:
            parsed_min_months = 9
        try:
            parsed_max_months = int(ws_max_months) if ws_max_months not in (None, "") else 15
        except ValueError:
            parsed_max_months = 15

        safe_min_months = max(1, min(parsed_min_months, 36))
        safe_max_months = max(1, min(parsed_max_months, 36))
        if safe_max_months < safe_min_months:
            safe_max_months = safe_min_months

        try:
            parsed_strike_min_factor = (
                float(ws_strike_min_factor)
                if ws_strike_min_factor not in (None, "")
                else 0.95
            )
        except ValueError:
            parsed_strike_min_factor = 0.95
        try:
            parsed_strike_max_factor = (
                float(ws_strike_max_factor)
                if ws_strike_max_factor not in (None, "")
                else 1.00
            )
        except ValueError:
            parsed_strike_max_factor = 1.00

        safe_strike_min_factor = max(0.1, min(parsed_strike_min_factor, 2.0))
        safe_strike_max_factor = max(0.1, min(parsed_strike_max_factor, 2.0))
        if safe_strike_max_factor < safe_strike_min_factor:
            safe_strike_max_factor = safe_strike_min_factor

        try:
            parsed_min_score = (
                float(ws_min_score)
                if ws_min_score not in (None, "")
                else 0.0
            )
        except ValueError:
            parsed_min_score = 0.0
        safe_min_score = max(0.0, min(parsed_min_score, 1.0))

        try:
            parsed_spread_max_pct = (
                float(ws_spread_max_pct)
                if ws_spread_max_pct not in (None, "")
                else settings.warrant_selection.spread_max_pct
            )
        except ValueError:
            parsed_spread_max_pct = settings.warrant_selection.spread_max_pct
        safe_spread_max_pct = max(0.0, min(parsed_spread_max_pct, 20.0))

        updates["config_overrides.warrant_selection"] = {
            "min_days_to_expiry": safe_min_months * 30,
            "max_days_to_expiry": safe_max_months * 30,
            "strike_min_factor": safe_strike_min_factor,
            "strike_max_factor": safe_strike_max_factor,
            "min_score": safe_min_score,
            "spread_max_pct": safe_spread_max_pct,
        }

    if monitoring_health_submitted is not None:
        defs = settings.monitoring.warrant_health

        def _parse_float(val: str | None, default: float) -> float:
            try:
                return float(val) if val not in (None, "") else default
            except ValueError:
                return default

        def _parse_int(val: str | None, default: int) -> int:
            try:
                return int(val) if val not in (None, "") else default
            except ValueError:
                return default

        safe_spread   = max(0.0, min(_parse_float(wh_spread_max_pct,   defs.spread_max_pct),  20.0))
        safe_lev_min  = max(0.0, min(_parse_float(wh_leverage_min,      defs.leverage_min),    50.0))
        safe_lev_max  = max(0.0, min(_parse_float(wh_leverage_max,      defs.leverage_max),    50.0))
        safe_delta_min = max(0.0, min(_parse_float(wh_delta_min,        defs.delta_min),        1.0))
        safe_delta_max = max(0.0, min(_parse_float(wh_delta_max,        defs.delta_max),        1.0))
        safe_days     = max(0,    min(_parse_int(wh_min_days_to_maturity, defs.min_days_to_maturity), 730))
        if safe_lev_max < safe_lev_min:
            safe_lev_max = safe_lev_min
        if safe_delta_max < safe_delta_min:
            safe_delta_max = safe_delta_min
        updates["config_overrides.monitoring"] = {
            "warrant_health": {
                "spread_max_pct":       safe_spread,
                "leverage_min":         safe_lev_min,
                "leverage_max":         safe_lev_max,
                "delta_min":            safe_delta_min,
                "delta_max":            safe_delta_max,
                "min_days_to_maturity": safe_days,
            }
        }

    if risk_limits_submitted is not None:
        def _risk_float(value: str | None, default: float) -> float:
            try:
                parsed = float(value) if value not in (None, "") else default
            except ValueError:
                parsed = default
            return parsed if np.isfinite(parsed) else default

        max_position_multiple = max(
            0.0,
            min(_risk_float(risk_max_position_multiple, settings.risk.max_position_multiple), 20.0),
        )
        max_sector_pct = max(
            0.0,
            min(_risk_float(risk_max_sector_pct, settings.risk.max_sector_weight * 100), 100.0),
        )
        updates["config_overrides.risk"] = {
            "max_position_multiple": max_position_multiple,
            "max_sector_weight": max_sector_pct / 100,
        }

    await executions_collection().update_one({"execution_id": execution_id}, {"$set": updates})
    _fire(get_pipeline().run_stage(execution_id, from_stage))
    return RedirectResponse(url=f"/quant-systems/{qs_id}/executions/{execution_id}/stages/{from_stage}", status_code=303)


# ---------------------------------------------------------------------------
# Warrant availability — manual ISIN override / re-check (global, by ISIN)
# ---------------------------------------------------------------------------

@router.post("/{qs_id}/executions/{execution_id}/warrant-availability/override", response_class=RedirectResponse)
async def set_warrant_override(
    qs_id: str,
    execution_id: str,
    original_isin: Annotated[str, Form()],
    override_isin: Annotated[str, Form()] = "",
) -> RedirectResponse:
    override = override_isin.strip().upper()
    async with FinHubTool() as finhub:
        if override:
            await warrant_availability.set_override(finhub, original_isin, override)
        else:
            await warrant_availability.clear_override(original_isin)
    return RedirectResponse(
        url=f"/quant-systems/{qs_id}/executions/{execution_id}/stages/universe", status_code=303
    )
