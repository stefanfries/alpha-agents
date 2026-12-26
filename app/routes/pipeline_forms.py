import numpy as np

from app.config import ScreeningSettings


def build_screening_overrides(
    defaults: ScreeningSettings,
    *,
    ranking_metric: str | None = None,
    top_n: str | None = None,
    market_gate_supertrend: str | None = None,
    market_gate_red_regime: str | None = None,
    policy_supertrend: str | None = None,
    policy_ema20_rising: str | None = None,
    policy_adx_above: str | None = None,
    policy_adx_rising: str | None = None,
    policy_price_above_ema50: str | None = None,
    policy_tq60_above: str | None = None,
    policy_tq20_above: str | None = None,
    policy_tq60_min: str | None = None,
    policy_tq20_min: str | None = None,
    policy_tsi_above: str | None = None,
    policy_tsi_rising: str | None = None,
    policy_tsi_new_min: str | None = None,
    new_min_true: str | None = None,
    policy_supertrend_break: str | None = None,
    policy_ema20_falling_break: str | None = None,
    policy_adx_below_break: str | None = None,
    policy_adx_falling_break: str | None = None,
    policy_price_below_ema50_break: str | None = None,
    policy_tsi_falling_break: str | None = None,
    policy_tsi_below_break: str | None = None,
    policy_tsi_break_max: str | None = None,
    break_min_true: str | None = None,
) -> dict[str, int | float | str | bool | None]:
    try:
        parsed_top_n = int(top_n) if top_n not in (None, "") else defaults.top_n
    except (ValueError, TypeError):
        parsed_top_n = defaults.top_n
    safe_top_n = max(1, parsed_top_n)
    allowed_ranking_metrics = {"tq60", "tq20", "tsi"}
    safe_ranking_metric = (
        ranking_metric
        if ranking_metric in allowed_ranking_metrics
        else defaults.ranking_metric
    )
    parsed_new_min: int | None = None
    parsed_break_min: int | None = None
    parsed_tq60_min = 0.05
    parsed_tq20_min = 0.0
    try:
        parsed_new_min = int(new_min_true) if new_min_true not in (None, "") else None
    except ValueError:
        parsed_new_min = None
    try:
        parsed_break_min = (
            int(break_min_true) if break_min_true not in (None, "") else None
        )
    except ValueError:
        parsed_break_min = None
    try:
        parsed_tq60_min = (
            float(policy_tq60_min) if policy_tq60_min not in (None, "") else 0.05
        )
    except (ValueError, TypeError):
        parsed_tq60_min = 0.05
    try:
        parsed_tq20_min = (
            float(policy_tq20_min) if policy_tq20_min not in (None, "") else 0.0
        )
    except (ValueError, TypeError):
        parsed_tq20_min = 0.0
    try:
        parsed_tsi_new_min = (
            float(policy_tsi_new_min) if policy_tsi_new_min not in (None, "") else 25.0
        )
    except (ValueError, TypeError):
        parsed_tsi_new_min = 25.0
    try:
        parsed_tsi_break_max = (
            float(policy_tsi_break_max)
            if policy_tsi_break_max not in (None, "")
            else 20.0
        )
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
    return {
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
