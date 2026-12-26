from datetime import date
from typing import Any

from app.agents.monitoring import MonitoringInput, WarrantSnapshot
from app.config import MonitoringSettings, settings
from app.models.market import Position
from app.models.signals import MarketGate, SelectionResult


def resolve_monitoring_settings(overrides: dict[str, Any]) -> MonitoringSettings:
    if not overrides:
        return settings.monitoring

    base = settings.monitoring.model_dump()
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = {**base[key], **value}
        else:
            base[key] = value
    return MonitoringSettings.model_validate(base)


def build_monitoring_input(
    *,
    screening: SelectionResult,
    underlying_names: dict[str, str],
    current_holdings: list[Position],
    warrant_underlying_map: dict[str, str],
    held_since_map: dict[str, date],
    warrant_snapshots: dict[str, WarrantSnapshot],
    enabled_break_rules: dict[str, bool],
    reentry_blocked_symbols: set[str],
    market_gate: MarketGate,
    max_positions: int,
) -> MonitoringInput:
    return MonitoringInput(
        candidates=screening.selected,
        scores=screening.scores,
        trend_signals=screening.trend_signals,
        last_break_age_bars=screening.last_break_age_bars,
        underlying_names=underlying_names,
        current_holdings=current_holdings,
        warrant_underlying_map=warrant_underlying_map,
        held_since_map=held_since_map,
        warrant_snapshots=warrant_snapshots,
        policy_results=screening.policy_results,
        break_policy_results=screening.break_policy_results,
        enabled_break_rules=enabled_break_rules,
        reentry_blocked_symbols=reentry_blocked_symbols,
        market_gate=market_gate,
        max_positions=max_positions,
    )
