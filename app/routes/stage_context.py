from typing import Any

from app.agents.monitoring import MonitoringAgent
from app.config import resolve_warrant_selection_settings, settings
from app.models.signals import (
    MonitoringResult,
    PortfolioProposal,
    RiskAssessment,
    SelectionResult,
    WarrantSelectionResult,
)
from app.orchestrator import get_pipeline
from app.pipeline_lifecycle import PIPELINE_STAGES
from app.policies.screening_ranking import build_screening_ranks
from app.policies.trend_detection import TrendDetectionPolicyConfig
from app.portfolio_review import build_portfolio_action_tables
from app.risk_visualization import build_risk_view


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


def _stage_ctx(execution: dict[str, Any], current_stage: str) -> dict[str, Any]:
    stage_data = execution.get("stages", {}).get(current_stage, {})
    result = stage_data.get("result") or {}
    gate = result.get("market_gate") or {}
    symbol = gate.get("benchmark_symbol", "")
    matching_indices = [
        index
        for index, benchmark in settings.research.market_regime_symbols.items()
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
        "stage_status": stage_data.get("status", "pending"),
        "stage_result": stage_data.get("result"),
        "stage_error": stage_data.get("error"),
        "stage_progress": stage_data.get("progress"),
        "market_gate_benchmark_name": benchmark_name,
    }


def build_stage_review_context(
    execution: dict[str, Any],
    stage: str,
) -> dict[str, Any]:
    context = _stage_ctx(execution, stage)
    if stage == "screening":
        screening_overrides = execution.get("config_overrides", {}).get("screening", {})
        context["screening_cfg"] = {
            **settings.screening.model_dump(),
            **screening_overrides,
        }
    if stage == "warrant_selection":
        ws_overrides = execution.get("config_overrides", {}).get(
            "warrant_selection", {}
        )
        ws_cfg = resolve_warrant_selection_settings(ws_overrides)
        context["warrant_selection_cfg"] = {
            "min_months": max(1, int(round(ws_cfg.min_days_to_expiry / 30))),
            "max_months": max(1, int(round(ws_cfg.max_days_to_expiry / 30))),
            "strike_min_factor": ws_cfg.strike_min_factor,
            "strike_max_factor": ws_cfg.strike_max_factor,
            "min_score": ws_cfg.min_score,
            "spread_max_pct": ws_cfg.spread_max_pct,
            "roll_min_improvement": ws_cfg.roll_min_improvement,
        }
    if stage == "risk":
        risk_overrides = execution.get("config_overrides", {}).get("risk", {})
        context["risk_cfg"] = settings.risk.model_dump() | risk_overrides
        portfolio_result = (execution.get("stages", {}).get("portfolio") or {}).get(
            "result"
        )
        warrant_result = (
            execution.get("stages", {}).get("warrant_selection") or {}
        ).get("result")
        if context.get("stage_result") and portfolio_result and warrant_result:
            context["risk_view"] = build_risk_view(
                PortfolioProposal.model_validate(portfolio_result),
                RiskAssessment.model_validate(context["stage_result"]),
                WarrantSelectionResult.model_validate(warrant_result),
                max_positions=get_pipeline()._portfolio_max_positions(execution),
                max_position_multiple=risk_overrides.get(
                    "max_position_multiple", settings.risk.max_position_multiple
                ),
            )
    if stage == "monitoring":
        screening = (execution.get("stages", {}).get("screening", {}) or {}).get(
            "result"
        ) or {}
        ranking_metric = (
            execution.get("config_overrides", {})
            .get("screening", {})
            .get("ranking_metric", settings.screening.ranking_metric)
        )
        screening_result = SelectionResult.model_validate(
            {"selected": [], "scores": {}, "rationale": {}} | screening
        )
        ranks = build_screening_ranks(screening_result, ranking_metric)
        context["monitoring_rank_label"] = {
            "tq60": "TQ-60",
            "tq20": "TQ-20",
            "tsi": "TSI",
        }[ranking_metric]
        context["monitoring_ranks"] = ranks
        if context.get("stage_result"):
            monitoring_result = dict(context["stage_result"])
            enabled_break_rules = TrendDetectionPolicyConfig.from_mapping(
                {
                    **settings.screening.model_dump(),
                    **execution.get("config_overrides", {}).get("screening", {}),
                }
            ).exit_enabled_rules()
            for field in (
                "positions_to_sell",
                "positions_to_roll",
                "positions_to_keep",
            ):
                monitoring_result[field] = sorted(
                    [dict(position) for position in monitoring_result.get(field) or []],
                    key=lambda position: ranks.get(
                        position.get("underlying_symbol"), {}
                    ).get("rank", float("inf")),
                )
                for position in monitoring_result[field]:
                    symbol = position.get("underlying_symbol")
                    if (
                        screening_result.trend_signals.get(symbol) == "BREAK"
                        and position.get("trend_status") == "trend degraded"
                    ):
                        position["trend_status"], position["trend_status_detail"] = (
                            MonitoringAgent.break_description(
                                screening_result.policy_results.get(symbol, {}),
                                enabled_break_rules,
                                break_policy_values=screening_result.break_policy_results.get(
                                    symbol
                                ),
                                last_break_age_bars=screening_result.last_break_age_bars.get(
                                    symbol
                                ),
                            )
                        )
            context["stage_result"] = monitoring_result
        mon_overrides = execution.get("config_overrides", {}).get("monitoring", {})
        wh_overrides = mon_overrides.get("warrant_health", {}) if mon_overrides else {}
        defaults = settings.monitoring.warrant_health
        context["monitoring_health_cfg"] = {
            "spread_max_pct": wh_overrides.get(
                "spread_max_pct", defaults.spread_max_pct
            ),
            "leverage_min": wh_overrides.get("leverage_min", defaults.leverage_min),
            "leverage_max": wh_overrides.get("leverage_max", defaults.leverage_max),
            "delta_min": wh_overrides.get("delta_min", defaults.delta_min),
            "delta_max": wh_overrides.get("delta_max", defaults.delta_max),
            "min_days_to_maturity": wh_overrides.get(
                "min_days_to_maturity", defaults.min_days_to_maturity
            ),
        }
    if stage == "portfolio" and context.get("stage_result"):
        monitoring_data = (execution.get("stages", {}).get("monitoring", {}) or {}).get(
            "result"
        )
        warrant_selection_data = (
            execution.get("stages", {}).get("warrant_selection", {}) or {}
        ).get("result")
        context["portfolio_actions"] = build_portfolio_action_tables(
            PortfolioProposal.model_validate(context["stage_result"]),
            MonitoringResult.model_validate(monitoring_data)
            if monitoring_data
            else None,
            WarrantSelectionResult.model_validate(warrant_selection_data)
            if warrant_selection_data
            else None,
        )
    return context
