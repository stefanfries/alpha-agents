import uuid
from datetime import datetime, timezone
from typing import Annotated, Any

import numpy as np
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app import warrant_availability
from app.config import settings
from app.db import executions_collection, quant_systems_collection
from app.formatting import register_currency_filters
from app.pipeline_lifecycle import (
    approve_execution_stage,
    persist_and_start_execution,
    restart_execution_from_stage,
)
from app.routes.charts import router as charts_router
from app.routes.pipeline_forms import build_screening_overrides
from app.routes.stage_context import STAGES, build_stage_review_context
from app.tools.finhub import FinHubTool


router = APIRouter(prefix="/quant-systems")
router.include_router(charts_router)
templates = Jinja2Templates(directory="app/templates")
register_currency_filters(templates.env)

_NO_ID = {"_id": 0}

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
    await persist_and_start_execution(execution_doc)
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
    ctx = build_stage_review_context(execution, stage)
    if stage == "universe" and ctx.get("stage_result"):
        adr_isins = ctx["stage_result"].get("adr_isins", [])
        ctx["availability"] = await warrant_availability.availability_map(adr_isins)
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
    next_stage = await approve_execution_stage(execution_id, stage)
    redirect_stage = next_stage or stage
    return RedirectResponse(
        url=f"/quant-systems/{qs_id}/executions/{execution_id}/stages/{redirect_stage}",
        status_code=303,
    )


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
    updates: dict[str, Any] = {}

    if policies_submitted is not None:
        updates["config_overrides.screening"] = build_screening_overrides(
            settings.screening,
            ranking_metric=ranking_metric,
            top_n=top_n,
            market_gate_supertrend=market_gate_supertrend,
            market_gate_red_regime=market_gate_red_regime,
            policy_supertrend=policy_supertrend,
            policy_ema20_rising=policy_ema20_rising,
            policy_adx_above=policy_adx_above,
            policy_adx_rising=policy_adx_rising,
            policy_price_above_ema50=policy_price_above_ema50,
            policy_tq60_above=policy_tq60_above,
            policy_tq20_above=policy_tq20_above,
            policy_tq60_min=policy_tq60_min,
            policy_tq20_min=policy_tq20_min,
            policy_tsi_above=policy_tsi_above,
            policy_tsi_rising=policy_tsi_rising,
            policy_tsi_new_min=policy_tsi_new_min,
            new_min_true=new_min_true,
            policy_supertrend_break=policy_supertrend_break,
            policy_ema20_falling_break=policy_ema20_falling_break,
            policy_adx_below_break=policy_adx_below_break,
            policy_adx_falling_break=policy_adx_falling_break,
            policy_price_below_ema50_break=policy_price_below_ema50_break,
            policy_tsi_falling_break=policy_tsi_falling_break,
            policy_tsi_below_break=policy_tsi_below_break,
            policy_tsi_break_max=policy_tsi_break_max,
            break_min_true=break_min_true,
        )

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

    await restart_execution_from_stage(execution_id, from_stage, updates)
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
