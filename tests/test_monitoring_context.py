from decimal import Decimal

from app.config import settings
from app.models.signals import MonitoringResult, PortfolioAccountSnapshot
from app.monitoring_context import apply_account_snapshot, resolve_monitoring_settings


def test_apply_account_snapshot_attaches_cash_and_valuation_fields():
    result = MonitoringResult(
        positions_to_sell=[],
        positions_to_keep=[],
        entry_candidates=[],
        free_positions=2,
        excluded_symbols=[],
    )
    snapshot = PortfolioAccountSnapshot(
        source="virtual",
        total_cash_eur=Decimal("100"),
        available_cash_eur=Decimal("75"),
        nav_eur=Decimal("125"),
        valuation_errors=["One held quote is unavailable"],
    )

    enriched = apply_account_snapshot(result, snapshot)

    assert enriched.nav_eur == Decimal("125")
    assert enriched.total_cash_eur == Decimal("100")
    assert enriched.available_cash_eur == Decimal("75")
    assert enriched.unavailable_cash_eur == Decimal("25")
    assert enriched.valuation_errors == ["One held quote is unavailable"]
    assert enriched.free_positions == 2
    assert result.nav_eur is None


def test_apply_account_snapshot_leaves_unavailable_cash_unknown_if_either_cash_value_is_missing():
    result = MonitoringResult(
        positions_to_sell=[],
        positions_to_keep=[],
        entry_candidates=[],
        free_positions=0,
        excluded_symbols=[],
    )
    snapshot = PortfolioAccountSnapshot(
        source="real",
        total_cash_eur=Decimal("100"),
        nav_eur=Decimal("100"),
    )

    assert apply_account_snapshot(result, snapshot).unavailable_cash_eur is None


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
