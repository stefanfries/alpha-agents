from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.agents.monitoring import MonitoringAgent
from app.config import settings
from app.models.market import Position
from app.models.signals import MonitoringResult, SelectionResult
from app.monitoring_context import (
    apply_account_snapshot,
    build_monitoring_input,
    resolve_monitoring_settings,
)
from app.order_sync import pending_buy_isins
from app.pipeline_policies import portfolio_max_positions, screening_market_gate
from app.policies.trend_detection import TrendDetectionPolicyConfig

if TYPE_CHECKING:
    from app.orchestrator import Pipeline


async def run_monitoring(pipeline: Pipeline, run: dict[str, Any]) -> MonitoringResult:
    screening = SelectionResult.model_validate(run["stages"]["screening"]["result"])
    screening_overrides = run.get("config_overrides", {}).get("screening", {})
    market_gate = screening_market_gate(run, screening)
    name_source = screening.all_tickers or screening.selected
    universe_names_by_isin = {t.isin: t.name for t in name_source if t.isin and t.name}
    underlying_names = {t.symbol: t.name for t in name_source if t.name}
    screening_symbols = set(screening.trend_signals.keys())
    current_holdings = await pipeline._fetch_holdings(run)
    max_positions = portfolio_max_positions(run)

    # Warrant selection fills free positions from the permitted candidate pool.
    if not current_holdings:
        account_snapshot = await pipeline._fetch_portfolio_account_snapshot(
            run,
            [],
            {},
            {},
            underlying_map={},
            warrant_quotes={},
        )
        result = MonitoringResult(
            positions_to_sell=[],
            positions_to_keep=[],
            positions_to_roll=[],
            entry_candidates=[] if market_gate.status == "blocked" else screening.selected,
            free_positions=max_positions,
            excluded_symbols=[],
            market_gate=market_gate,
        )
        result = apply_account_snapshot(result, account_snapshot)
        return await pipeline._monitoring_order_sync(
            run, result, current_holdings, account_snapshot.source, max_positions
        )

    warrant_underlying_map = await pipeline._fetch_warrant_underlying_map(
        run, current_holdings
    )
    if screening_symbols:
        warrant_underlying_map = {
            key: pipeline._normalize_underlying_symbol_for_screening(
                value, screening_symbols
            )
            for key, value in warrant_underlying_map.items()
        }
    warrant_isins = [position.ticker.isin for position in current_holdings if position.ticker.isin]
    warrant_snapshots = await pipeline._fetch_warrant_snapshots(warrant_isins)
    account_snapshot = await pipeline._fetch_portfolio_account_snapshot(
        run,
        current_holdings,
        {},
        {},
        underlying_map=warrant_underlying_map,
        warrant_quotes=warrant_snapshots,
    )
    # Prefer canonical universe names by resolving each held warrant to underlying ISIN via /instruments.
    names_from_universe = await pipeline._resolve_underlying_names_from_universe(
        holdings=current_holdings,
        warrant_underlying_map=warrant_underlying_map,
        universe_names_by_isin=universe_names_by_isin,
    )
    underlying_names.update(names_from_universe)
    held_since_map = await pipeline._fetch_held_since(run)
    monitoring_settings = resolve_monitoring_settings(
        run.get("config_overrides", {}).get("monitoring", {})
    )
    reentry_blocked_symbols = await pipeline._fetch_reentry_blocked_symbols(
        run,
        screening_symbols=screening_symbols,
        prevention_days=monitoring_settings.re_entry_prevention_days,
    )
    enabled_break_rules = TrendDetectionPolicyConfig.from_mapping(
        {**settings.screening.model_dump(), **screening_overrides}
    ).exit_enabled_rules()
    monitoring_input = build_monitoring_input(
        screening=screening,
        underlying_names=underlying_names,
        current_holdings=current_holdings,
        warrant_underlying_map=warrant_underlying_map,
        held_since_map=held_since_map,
        warrant_snapshots=warrant_snapshots,
        enabled_break_rules=enabled_break_rules,
        reentry_blocked_symbols=reentry_blocked_symbols,
        market_gate=market_gate,
        max_positions=max_positions,
    )
    result = await MonitoringAgent(
        settings=monitoring_settings,
        max_positions=max_positions,
    ).run(monitoring_input)

    # Monitoring is classification-only. Replacement lookup happens in warrant_selection.
    result.keep_existing_isins = []
    result.roll_underlyings = sorted({
        position.underlying_symbol
        for position in result.positions_to_roll
        if position.underlying_symbol
    })
    result.roll_keep_underlyings = []
    result = apply_account_snapshot(result, account_snapshot)
    return await pipeline._monitoring_order_sync(
        run, result, current_holdings, account_snapshot.source, max_positions
    )


async def apply_monitoring_order_sync(
    pipeline: Pipeline,
    run: dict[str, Any],
    result: MonitoringResult,
    holdings: list[Position],
    source: str,
    max_positions: int,
) -> MonitoringResult:
    if source != "real":
        return result
    if any(not holding.ticker.isin for holding in holdings):
        return result.model_copy(update={
            "order_sync_error": "A held position lacks an ISIN; BUY proposals are blocked",
            "entry_candidates": [],
            "free_positions": 0,
        })
    state, error = await pipeline._read_order_sync(run)
    if state is None:
        return result.model_copy(update={
            "order_sync_error": error,
            "entry_candidates": [],
            "free_positions": 0,
        })
    pending = pending_buy_isins(state, holdings)
    blocked = {order.underlying_isin for order in state.orders}
    candidates = [
        ticker for ticker in result.entry_candidates
        if ticker.isin and ticker.isin not in blocked
    ] if blocked else result.entry_candidates
    excluded = set(result.excluded_symbols) | {
        ticker.symbol for ticker in result.entry_candidates if ticker not in candidates
    }
    return result.model_copy(update={
        "order_sync": state,
        "free_positions": max(0, max_positions - len(holdings) - len(pending)),
        "excluded_symbols": sorted(excluded),
        "entry_candidates": candidates,
    })
