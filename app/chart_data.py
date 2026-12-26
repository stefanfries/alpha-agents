from typing import Any

import numpy as np
import talib

from app.indicators import supertrend_bands
from app.policies.trend_detection import (
    TrendDetectionPolicyConfig,
    bar_indicator_values,
    build_trend_indicator_series,
    passes_rule_group,
    trend_quality_at_index,
)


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
