import numpy as np

from app.config import (
    MonitoringWarrantHealthSettings,
    RiskSettings,
    ScreeningSettings,
    WarrantSelectionSettings,
)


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


def build_warrant_selection_overrides(
    defaults: WarrantSelectionSettings,
    *,
    min_months: str | None = None,
    max_months: str | None = None,
    strike_min_factor: str | None = None,
    strike_max_factor: str | None = None,
    min_score: str | None = None,
    spread_max_pct: str | None = None,
) -> dict[str, int | float]:
    try:
        parsed_min_months = int(min_months) if min_months not in (None, "") else 9
    except ValueError:
        parsed_min_months = 9
    try:
        parsed_max_months = int(max_months) if max_months not in (None, "") else 15
    except ValueError:
        parsed_max_months = 15

    safe_min_months = max(1, min(parsed_min_months, 36))
    safe_max_months = max(1, min(parsed_max_months, 36))
    if safe_max_months < safe_min_months:
        safe_max_months = safe_min_months

    try:
        parsed_strike_min_factor = (
            float(strike_min_factor) if strike_min_factor not in (None, "") else 0.95
        )
    except ValueError:
        parsed_strike_min_factor = 0.95
    try:
        parsed_strike_max_factor = (
            float(strike_max_factor) if strike_max_factor not in (None, "") else 1.00
        )
    except ValueError:
        parsed_strike_max_factor = 1.00
    safe_strike_min_factor = max(0.1, min(parsed_strike_min_factor, 2.0))
    safe_strike_max_factor = max(0.1, min(parsed_strike_max_factor, 2.0))
    if safe_strike_max_factor < safe_strike_min_factor:
        safe_strike_max_factor = safe_strike_min_factor

    try:
        parsed_min_score = float(min_score) if min_score not in (None, "") else 0.0
    except ValueError:
        parsed_min_score = 0.0
    safe_min_score = max(0.0, min(parsed_min_score, 1.0))

    try:
        parsed_spread_max_pct = (
            float(spread_max_pct)
            if spread_max_pct not in (None, "")
            else defaults.spread_max_pct
        )
    except ValueError:
        parsed_spread_max_pct = defaults.spread_max_pct
    safe_spread_max_pct = max(0.0, min(parsed_spread_max_pct, 20.0))

    return {
        "min_days_to_expiry": safe_min_months * 30,
        "max_days_to_expiry": safe_max_months * 30,
        "strike_min_factor": safe_strike_min_factor,
        "strike_max_factor": safe_strike_max_factor,
        "min_score": safe_min_score,
        "spread_max_pct": safe_spread_max_pct,
    }


def build_monitoring_health_overrides(
    defaults: MonitoringWarrantHealthSettings,
    *,
    spread_max_pct: str | None = None,
    leverage_min: str | None = None,
    leverage_max: str | None = None,
    delta_min: str | None = None,
    delta_max: str | None = None,
    min_days_to_maturity: str | None = None,
) -> dict[str, int | float]:
    def parse_float(value: str | None, default: float) -> float:
        try:
            return float(value) if value not in (None, "") else default
        except ValueError:
            return default

    def parse_int(value: str | None, default: int) -> int:
        try:
            return int(value) if value not in (None, "") else default
        except ValueError:
            return default

    safe_spread = max(
        0.0, min(parse_float(spread_max_pct, defaults.spread_max_pct), 20.0)
    )
    safe_leverage_min = max(
        0.0, min(parse_float(leverage_min, defaults.leverage_min), 50.0)
    )
    safe_leverage_max = max(
        0.0, min(parse_float(leverage_max, defaults.leverage_max), 50.0)
    )
    safe_delta_min = max(0.0, min(parse_float(delta_min, defaults.delta_min), 1.0))
    safe_delta_max = max(0.0, min(parse_float(delta_max, defaults.delta_max), 1.0))
    safe_days = max(
        0,
        min(
            parse_int(min_days_to_maturity, defaults.min_days_to_maturity),
            730,
        ),
    )
    if safe_leverage_max < safe_leverage_min:
        safe_leverage_max = safe_leverage_min
    if safe_delta_max < safe_delta_min:
        safe_delta_max = safe_delta_min
    return {
        "spread_max_pct": safe_spread,
        "leverage_min": safe_leverage_min,
        "leverage_max": safe_leverage_max,
        "delta_min": safe_delta_min,
        "delta_max": safe_delta_max,
        "min_days_to_maturity": safe_days,
    }


def build_risk_overrides(
    defaults: RiskSettings,
    *,
    max_position_multiple: str | None = None,
    max_sector_pct: str | None = None,
) -> dict[str, float]:
    def parse_float(value: str | None, default: float) -> float:
        try:
            parsed = float(value) if value not in (None, "") else default
        except ValueError:
            parsed = default
        return parsed if np.isfinite(parsed) else default

    safe_position_multiple = max(
        0.0,
        min(
            parse_float(max_position_multiple, defaults.max_position_multiple),
            20.0,
        ),
    )
    safe_sector_pct = max(
        0.0,
        min(parse_float(max_sector_pct, defaults.max_sector_weight * 100), 100.0),
    )
    return {
        "max_position_multiple": safe_position_multiple,
        "max_sector_weight": safe_sector_pct / 100,
    }
