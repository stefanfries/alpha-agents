from app.config import settings
from app.monitoring_context import resolve_monitoring_settings


def test_resolve_monitoring_settings_merges_nested_overrides_without_mutating_defaults():
    original_spread_max_pct = settings.monitoring.warrant_health.spread_max_pct

    resolved = resolve_monitoring_settings(
        {
            "min_holding_days": 2,
            "warrant_health": {"spread_max_pct": 1.8},
        }
    )

    assert resolved.min_holding_days == 2
    assert (
        resolved.re_entry_prevention_days
        == settings.monitoring.re_entry_prevention_days
    )
    assert resolved.warrant_health.spread_max_pct == 1.8
    assert (
        resolved.warrant_health.leverage_min
        == settings.monitoring.warrant_health.leverage_min
    )
    assert settings.monitoring.warrant_health.spread_max_pct == original_spread_max_pct
