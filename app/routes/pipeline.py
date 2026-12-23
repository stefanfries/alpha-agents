import asyncio
import calendar
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

import numpy as np
import talib
from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app import warrant_availability
from app.agents.monitoring import MonitoringAgent
from app.config import resolve_warrant_selection_settings, settings
from app.db import executions_collection, quant_systems_collection
from app.formatting import register_currency_filters
from app.indicators import supertrend_bands
from app.models.market import Ticker
from app.models.signals import (
    MonitoringResult,
    PortfolioProposal,
    RiskAssessment,
    SelectionResult,
    WarrantSelectionResult,
)
from app.orchestrator import get_pipeline
from app.policies.screening_ranking import build_screening_ranks
from app.policies.trend_detection import (
    TrendDetectionPolicyConfig,
    bar_indicator_values,
    build_trend_indicator_series,
    passes_rule_group,
    trend_quality_at_index,
)
from app.portfolio_review import build_portfolio_action_tables
from app.risk_visualization import build_risk_view
from app.tools.finhub import FinHubTool
from app.tools.retry import retry_call
from app.tools.yfinance import YFinanceTool


def _to_series(dates: list[str], arr: Any, decimals: int = 4) -> list[dict]:
    return [{"time": dates[i], "value": round(float(arr[i]), decimals)}
            for i in range(len(arr)) if not np.isnan(arr[i])]


def _compute_sma(closes: list[float], dates: list[str], period: int) -> list[dict]:
    return _to_series(dates, talib.SMA(np.array(closes, dtype=float), timeperiod=period))


def _compute_ema(closes: list[float], dates: list[str], period: int) -> list[dict]:
    return _to_series(dates, talib.EMA(np.array(closes, dtype=float), timeperiod=period))


def _compute_regression_segment(closes: list[float], dates: list[str], lookback: int) -> list[dict]:
    """Linear regression line over the last `lookback` bars only."""
    if len(closes) < lookback or len(dates) < lookback:
        return []
    segment = np.array(closes[-lookback:], dtype=float)
    x = np.arange(lookback, dtype=float)
    slope, intercept = np.polyfit(x, segment, 1)
    fitted = slope * x + intercept
    seg_dates = dates[-lookback:]
    return [{"time": seg_dates[i], "value": round(float(fitted[i]), 4)} for i in range(lookback)]


def _compute_adx(bars: list[Any], period: int = 14) -> tuple[list[dict], list[dict], list[dict]]:
    highs  = np.array([float(b.high)  for b in bars])
    lows   = np.array([float(b.low)   for b in bars])
    closes = np.array([float(b.close) for b in bars])
    dates  = [b.date.isoformat() for b in bars]
    return (
        _to_series(dates, talib.ADX(highs, lows, closes, timeperiod=period), 2),
        _to_series(dates, talib.PLUS_DI(highs, lows, closes, timeperiod=period), 2),
        _to_series(dates, talib.MINUS_DI(highs, lows, closes, timeperiod=period), 2),
    )


def _compute_supertrend(bars: list[Any], period: int = 10, multiplier: float = 3.0) -> list[dict]:
    highs  = np.array([float(b.high)  for b in bars])
    lows   = np.array([float(b.low)   for b in bars])
    closes = np.array([float(b.close) for b in bars])
    dates  = [b.date.isoformat() for b in bars]

    final_upper, final_lower = supertrend_bands(highs, lows, closes, period, multiplier)

    result: list[dict] = []
    trend = 1
    started = False
    for i in range(len(closes)):
        if np.isnan(final_upper[i]):
            continue
        if not started:
            started = True
        elif trend == 1 and closes[i] < final_lower[i]:
            trend = -1
        elif trend == -1 and closes[i] > final_upper[i]:
            trend = 1
        val = round(float(final_lower[i] if trend == 1 else final_upper[i]), 4)
        result.append({"time": dates[i], "value": val, "bull": trend == 1})
    return result

def _compute_signal_markers(
    bars: list[Any],
    policy_cfg: TrendDetectionPolicyConfig,
    series: Any | None = None,
) -> list[dict]:
    """Return NEW/BREAK transition markers across the full bar history."""
    n = len(bars)
    if n < 70:
        return []

    dates  = [b.date.isoformat() for b in bars]
    if series is None:
        series = build_trend_indicator_series(bars, policy_cfg)

    entry_rules = policy_cfg.entry_enabled_rules()
    exit_rules = policy_cfg.exit_enabled_rules()

    passes_new   = np.zeros(n, dtype=bool)
    passes_break = np.zeros(n, dtype=bool)
    for i in range(n):
        c = bar_indicator_values(i, series, policy_cfg, 60, 20)
        passes_new[i] = passes_rule_group(c, entry_rules, policy_cfg.new_min_true)
        passes_break[i] = passes_rule_group(c, exit_rules, policy_cfg.break_min_true)

    # State machine: OUT -[NEW]-> IN_TREND -[BREAK]-> OUT
    state = "OUT"
    markers: list[dict] = []
    for i in range(1, n):
        if state == "OUT" and passes_new[i] and not passes_new[i - 1]:
            markers.append({"time": dates[i], "position": "belowBar", "color": "#26a69a", "shape": "arrowUp", "text": "NEW"})
            state = "IN_TREND"
        elif state == "IN_TREND" and passes_break[i]:
            markers.append({"time": dates[i], "position": "aboveBar", "color": "#ef5350", "shape": "arrowDown", "text": "BREAK"})
            state = "OUT"
    return markers


def _compute_trend_indicator_snapshots(
    bars: list[Any],
    policy_cfg: TrendDetectionPolicyConfig,
    series: Any | None = None,
    supertrend_data: list[dict] | None = None,
) -> list[dict]:
    if series is None:
        series = build_trend_indicator_series(bars, policy_cfg)
    if supertrend_data is None:
        supertrend_data = _compute_supertrend(bars)

    highs = np.array([float(bar.high) for bar in bars])
    lows = np.array([float(bar.low) for bar in bars])
    sma200 = talib.SMA(series.close, timeperiod=200)
    plus_di = talib.PLUS_DI(highs, lows, series.close, timeperiod=14)
    minus_di = talib.MINUS_DI(highs, lows, series.close, timeperiod=14)
    supertrend_by_time = {point["time"]: point["value"] for point in supertrend_data}

    snapshots: list[dict] = []
    previous_states: dict[str, bool] | None = None
    for idx, bar in enumerate(bars):
        states = {
            key: bool(value)
            for key, value in bar_indicator_values(idx, series, policy_cfg, 60, 20).items()
        }
        changed = (
            [key for key, value in states.items() if previous_states[key] != value]
            if previous_states is not None
            else []
        )

        def value_or_none(values: np.ndarray, decimals: int = 2) -> float | None:
            value = float(values[idx])
            return round(value, decimals) if np.isfinite(value) else None

        snapshots.append({
            "time": bar.date.isoformat(),
            "values": {
                "ema20": value_or_none(series.ema20),
                "ema50": value_or_none(series.ema50),
                "sma200": value_or_none(sma200),
                "adx": value_or_none(series.adx),
                "plus_di": value_or_none(plus_di),
                "minus_di": value_or_none(minus_di),
                "tsi": value_or_none(series.tsi),
                "tq60": round(trend_quality_at_index(series.close, series.atr20, idx, 60), 4),
                "tq20": round(trend_quality_at_index(series.close, series.atr20, idx, 20), 4),
                "supertrend": supertrend_by_time.get(bar.date.isoformat()),
            },
            "states": states,
            "changed": changed,
        })
        previous_states = states

    return snapshots


router = APIRouter(prefix="/quant-systems")
templates = Jinja2Templates(directory="app/templates")
register_currency_filters(templates.env)

STAGES = ["universe", "research", "screening", "monitoring", "warrant_selection", "portfolio", "risk", "execution"]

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
    confirm_order_sync: Annotated[bool, Form()] = False,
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
        if stage == "monitoring":
            confirmed_run = None
            if confirm_order_sync:
                execution = await executions_collection().find_one(
                    {"execution_id": execution_id, "quant_system_id": qs_id}, _NO_ID,
                )
                result = ((execution or {}).get("stages", {}).get("monitoring") or {}).get("result") or {}
                sync = result.get("order_sync") or {}
                if not result.get("order_sync_required") or not sync.get("run_id"):
                    raise HTTPException(status_code=409, detail="No verified order sync is available to confirm")
                confirmed_run = sync["run_id"]
            updates["order_sync_confirmed_run_id"] = confirmed_run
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


# ---------------------------------------------------------------------------
# Chart fragments (stubs)
# ---------------------------------------------------------------------------

@router.get("/{qs_id}/executions/{execution_id}/charts/screening/{ticker}", response_class=HTMLResponse)
async def chart_screening(
    qs_id: str,
    execution_id: str,
    ticker: str,
    signals: int = Query(default=1),
    regressions: int = Query(default=0),
) -> HTMLResponse:
    execution = await executions_collection().find_one({"execution_id": execution_id}, _NO_ID)
    scr_cfg: dict[str, Any] = {
        "policy_tsi_new_min": settings.screening.policy_tsi_new_min,
        "policy_tsi_break_max": settings.screening.policy_tsi_break_max,
    }
    if execution:
        scr_cfg.update(execution.get("config_overrides", {}).get("screening", {}))
    policy_cfg = TrendDetectionPolicyConfig.from_mapping(scr_cfg)
    try:
        t = Ticker(symbol=ticker)
        async with YFinanceTool() as yf:
            bars_map = await yf.fetch_ohlcv_batch([t], lookback_days=1460)
    except Exception as exc:
        return HTMLResponse(f"<p class='text-danger small mt-2'>Chart error: {exc}</p>")

    bars = bars_map.get(ticker, [])
    if not bars:
        return HTMLResponse(f"<p class='text-muted text-center small mt-4'>No data for {ticker}</p>")

    dates  = [b.date.isoformat() for b in bars]
    closes = [float(b.close)     for b in bars]
    ohlcv  = [
        {"time": d, "open": float(b.open), "high": float(b.high),
         "low": float(b.low), "close": float(b.close)}
        for d, b in zip(dates, bars)
    ]
    adx_data, plus_di, minus_di = _compute_adx(bars)
    trend_series = build_trend_indicator_series(bars, policy_cfg)
    supertrend_data = _compute_supertrend(bars)
    trend_indicators = _compute_trend_indicator_snapshots(
        bars, policy_cfg, trend_series, supertrend_data
    )
    signal_markers = (
        _compute_signal_markers(bars, policy_cfg, trend_series) if signals != 0 else []
    )
    show_regressions = regressions != 0
    chart_data = json.dumps({
        "ticker":         ticker,
        "ohlcv":          ohlcv,
        "ema20":          _compute_ema(closes, dates, 20),
        "ema50":          _compute_ema(closes, dates, 50),
        "sma200":         _compute_sma(closes, dates, 200),
        "tq_reg20":       _compute_regression_segment(closes, dates, 20) if show_regressions else [],
        "tq_reg60":       _compute_regression_segment(closes, dates, 60) if show_regressions else [],
        "adx":            adx_data,
        "plus_di":        plus_di,
        "minus_di":       minus_di,
        "supertrend":     supertrend_data,
        "trend_indicators": trend_indicators,
        "tsi_new_min":    policy_cfg.policy_tsi_new_min,
        "tsi_break_max":  policy_cfg.policy_tsi_break_max,
        "min_adx":        policy_cfg.min_adx,
        "signal_markers": signal_markers,
    })
    regression_buttons = ""
    if show_regressions:
        regression_buttons = (
            "<button class='btn btn-outline-secondary active' data-indicator='tq_reg20'>TQ-20 LR</button>"
            "<button class='btn btn-outline-secondary active' data-indicator='tq_reg60'>TQ-60 LR</button>"
        )
    return HTMLResponse(
        f"<div class='d-flex flex-column gap-1' data-chart='{chart_data}'>"
        f"  <div class='d-flex justify-content-between align-items-center flex-wrap gap-1 mb-1'>"
        f"    <span class='small fw-semibold'>{ticker}</span>"
        f"    <div class='d-flex gap-1 flex-wrap'>"
        f"      <div class='btn-group btn-group-sm'>"
        f"        <button class='btn btn-outline-secondary' data-range='3M'>3M</button>"
        f"        <button class='btn btn-outline-secondary' data-range='6M'>6M</button>"
        f"        <button class='btn btn-outline-secondary active' data-range='1Y'>1Y</button>"
        f"        <button class='btn btn-outline-secondary' data-range='3Y'>3Y</button>"
        f"      </div>"
        f"      <div class='btn-group btn-group-sm'>"
        f"        <button class='btn btn-outline-secondary active' data-indicator='ema20'>EMA 20</button>"
        f"        <button class='btn btn-outline-secondary' data-indicator='ema50'>EMA 50</button>"
        f"        <button class='btn btn-outline-secondary' data-indicator='sma200'>SMA 200</button>"
        f"        {regression_buttons}"
        f"        <button class='btn btn-outline-secondary' data-indicator='supertrend'>SuperTrend</button>"
        f"        <button class='btn btn-outline-secondary active' data-indicator='adx'>ADX</button>"
        f"      </div>"
        f"    </div>"
        f"  </div>"
        f"  <div class='lw-price' style='height:380px'></div>"
        f"  <div class='lw-adx' style='height:120px'></div>"
        f"</div>"
    )


@router.get("/{qs_id}/executions/{execution_id}/charts/warrant_selection/{ticker}", response_class=HTMLResponse)
async def chart_warrant(qs_id: str, execution_id: str, ticker: str, strike: float | None = None, maturity: str | None = None, chart_symbol: str | None = None) -> HTMLResponse:
    # `chart_symbol` overrides the underlying charted (e.g. an ADR's warrants are
    # written on the EUR-listed stock); it keeps candles in the strike currency.
    execution = await executions_collection().find_one({"execution_id": execution_id}, _NO_ID)
    scr_cfg: dict[str, Any] = {
        "policy_tsi_new_min": settings.screening.policy_tsi_new_min,
        "policy_tsi_break_max": settings.screening.policy_tsi_break_max,
    }
    if execution:
        scr_cfg.update(execution.get("config_overrides", {}).get("screening", {}))
    policy_cfg = TrendDetectionPolicyConfig.from_mapping(scr_cfg)

    plot_symbol = chart_symbol or ticker
    try:
        t = Ticker(symbol=plot_symbol)
        async with YFinanceTool() as yf:
            bars_map = await yf.fetch_ohlcv_batch([t], lookback_days=1460)
    except Exception as exc:
        return HTMLResponse(f"<p class='text-danger small mt-2'>Chart error: {exc}</p>")

    bars = bars_map.get(plot_symbol, [])
    if not bars:
        return HTMLResponse(f"<p class='text-muted text-center small mt-4'>No data for {plot_symbol}</p>")

    dates  = [b.date.isoformat() for b in bars]
    closes = [float(b.close)     for b in bars]
    ohlcv  = [
        {"time": d, "open": float(b.open), "high": float(b.high),
         "low": float(b.low), "close": float(b.close)}
        for d, b in zip(dates, bars)
    ]
    trend_series = build_trend_indicator_series(bars, policy_cfg)
    supertrend_data = _compute_supertrend(bars)
    trend_indicators = _compute_trend_indicator_snapshots(
        bars, policy_cfg, trend_series, supertrend_data
    )
    signal_markers = _compute_signal_markers(bars, policy_cfg, trend_series)
    chart_data = json.dumps({
        "ticker":     plot_symbol,
        "ohlcv":      ohlcv,
        "ema20":      _compute_ema(closes, dates, 20),
        "ema50":      _compute_ema(closes, dates, 50),
        "sma200":     _compute_sma(closes, dates, 200),
        "supertrend": supertrend_data,
        "trend_indicators": trend_indicators,
        "tsi_new_min": policy_cfg.policy_tsi_new_min,
        "tsi_break_max": policy_cfg.policy_tsi_break_max,
        "adx":        [],
        "plus_di":    [],
        "minus_di":   [],
        "signal_markers": signal_markers,
        "strike":     strike,
        "maturity":   maturity,
    })
    return HTMLResponse(
        f"<div class='d-flex flex-column gap-1' data-chart='{chart_data}'>"
        f"  <div class='d-flex justify-content-between align-items-center flex-wrap gap-1 mb-1'>"
        f"    <span class='small fw-semibold'>{plot_symbol}"
        + (f" — strike <strong>{strike:.2f}</strong>" if strike else "")
        + (f" — expires <strong>{maturity}</strong>" if maturity else "")
        + "</span>"
        "    <div class='btn-group btn-group-sm'>"
        "      <button class='btn btn-outline-secondary' data-range='3M'>3M</button>"
        "      <button class='btn btn-outline-secondary' data-range='6M'>6M</button>"
        "      <button class='btn btn-outline-secondary active' data-range='1Y'>1Y</button>"
        "      <button class='btn btn-outline-secondary' data-range='3Y'>3Y</button>"
        "    </div>"
        "  </div>"
        "  <div class='lw-price' style='height:340px'></div>"
        "</div>"
    )


@router.get("/{qs_id}/executions/{execution_id}/charts/warrant_price/{identifier}", response_class=HTMLResponse)
async def chart_warrant_price(
    qs_id: str,
    execution_id: str,
    identifier: str,
    range_name: Annotated[Literal["3M", "4W", "2W"], Query(alias="range")] = "3M",
) -> HTMLResponse:
    market_timezone = ZoneInfo("Europe/Berlin")
    end = datetime.now(market_timezone).replace(tzinfo=None)
    if range_name == "3M":
        month = (end.month - 4) % 12 + 1
        year = end.year - (end.month <= 3)
        start = end.replace(year=year, month=month, day=min(end.day, calendar.monthrange(year, month)[1]))
    else:
        start = end - timedelta(days=14 if range_name == "2W" else 28)
    interval = "hour" if range_name == "2W" else "day"
    chart_data = None
    history: dict[str, Any] = {}
    message = ""
    try:
        async with FinHubTool() as finhub:
            history = await retry_call(
                finhub.get_history_data,
                identifier,
                "preferred_id_notation_life_trading",
                start=start,
                end=end,
                interval=interval,
            )
        candles = {}
        for bar in history.get("data", []):
            timestamp = datetime.fromisoformat(bar["datetime"])
            if interval == "hour":
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=market_timezone)
                time = int(timestamp.timestamp())
            else:
                time = timestamp.date().isoformat()
            candles[time] = {"time": time, **{key: float(bar[key]) for key in ("open", "high", "low", "close")}}
        if candles:
            chart_data = {
                "ohlcv": [candles[key] for key in sorted(candles)],
                "ema20": [], "ema50": [], "sma200": [],
                "intraday": interval == "hour", "fit_content": True,
                "price_precision": 4,
            }
        else:
            message = "No traded-price history available for this period."
    except Exception:
        message = "Warrant history unavailable. Select a period to retry."
    return HTMLResponse(templates.get_template("partials/warrant_price_chart.html").render(
        identifier=identifier, history=history, chart_data=chart_data,
        range_name=range_name, message=message,
    ))


@router.get("/{qs_id}/executions/{execution_id}/charts/portfolio", response_class=HTMLResponse)
async def chart_portfolio(qs_id: str, execution_id: str) -> HTMLResponse:
    return HTMLResponse("<p class='text-muted'>Portfolio weight chart — not yet implemented</p>")


@router.get("/{qs_id}/executions/{execution_id}/charts/risk", response_class=HTMLResponse)
async def chart_risk(qs_id: str, execution_id: str) -> HTMLResponse:
    return HTMLResponse("<p class='text-muted'>Risk weight chart — not yet implemented</p>")
