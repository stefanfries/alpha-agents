import logging
from datetime import date
from typing import Any, Literal

import httpx
from pymongo.errors import PyMongoError

from app import warrant_availability
from app.agents.execution import TradeExecutionAgent
from app.agents.monitoring import WarrantSnapshot
from app.agents.portfolio import PortfolioConstructionAgent
from app.agents.risk import RiskAgent
from app.agents.warrant_selection import WarrantSelectionAgent
from app.config import resolve_warrant_selection_settings, settings
from app.db import update_stage_progress
from app.depot_data import (
    fetch_held_since,
    fetch_holdings,
    fetch_order_sync,
    fetch_reentry_blocked_symbols,
)
from app.execution_order_safety import apply_execution_order_safety
from app.models.market import Position
from app.models.signals import (
    ExecutionPlan,
    MarketGate,
    MonitoringResult,
    PortfolioAccountSnapshot,
    PortfolioProposal,
    ResearchResult,
    RiskAssessment,
    SelectionResult,
    UniverseResult,
    WarrantSelectionResult,
)
from app.order_sync import (
    OrderSyncState,
    OrderSyncUnavailable,
    order_sync_matches_run,
)
from app.pipeline_lifecycle import run_pipeline_stage
from app.portfolio_context import build_portfolio_context
from app.portfolio_data import fetch_portfolio_account_snapshot
from app.portfolio_order_safety import (
    apply_portfolio_proposal_safeguards,
    prepare_portfolio_order_safety,
)
from app.tools.finhub import FinHubTool
from app.research_workflow import run_research, run_universe, wake_finhub
from app.screening_workflow import run_screening
from app.monitoring_workflow import (
    apply_monitoring_order_sync,
    run_monitoring,
)
from app.warrant_snapshots import fetch_warrant_snapshots
from app.warrant_underlyings import (
    fetch_warrant_underlying_map,
    resolve_underlying_names_from_universe,
)
from app.warrant_selection_context import build_warrant_selection_context

logger = logging.getLogger(__name__)

class Pipeline:
    @staticmethod
    def _screening_market_gate(run: dict, screening: SelectionResult) -> MarketGate:
        if screening.market_gate is not None:
            return screening.market_gate
        overrides = run.get("config_overrides", {}).get("screening", {})
        cfg = settings.screening.model_copy(update=overrides)
        enabled = cfg.market_gate_supertrend or cfg.market_gate_red_regime
        if enabled:
            logger.warning("Market gate not evaluated; blocking entries until Research and Screening are rerun")
        return MarketGate(
            status="blocked" if enabled else "disabled",
            reasons=["Market gate not evaluated; restart Research"] if enabled else [],
        )

    def _portfolio_max_positions(self, run: dict) -> int:
        """Resolve max positions from execution config, fallback to global settings."""
        portfolio_cfg = run.get("config_overrides", {}).get("portfolio", {})
        raw = portfolio_cfg.get("max_positions")
        if raw is None:
            return settings.portfolio.max_positions
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return settings.portfolio.max_positions
        return value if value > 0 else settings.portfolio.max_positions

    async def run_stage(self, execution_id: str, stage: str) -> None:
        await run_pipeline_stage(self, execution_id, stage)

    async def _dispatch(self, stage: str, run: dict) -> Any:
        match stage:
            case "universe":
                return await self._run_universe(run)
            case "research":
                return await self._run_research(run)
            case "screening":
                return await self._run_screening(run)
            case "monitoring":
                return await self._run_monitoring(run)
            case "warrant_selection":
                return await self._run_warrant_selection(run)
            case "portfolio":
                return await self._run_portfolio(run)
            case "risk":
                return await self._run_risk(run)
            case "execution":
                return await self._run_execution(run)
            case _:
                raise ValueError(f"Unknown stage: {stage!r}")

    async def _run_universe(self, run: dict) -> UniverseResult:
        return await run_universe(run, self._wake_finhub)

    async def _wake_finhub(self, execution_id: str, finhub: FinHubTool, stage: str) -> None:
        await wake_finhub(execution_id, finhub, stage)

    async def _run_research(self, run: dict) -> ResearchResult:
        return await run_research(run)

    async def _run_screening(self, run: dict) -> SelectionResult:
        return await run_screening(run)

    async def _run_warrant_selection(self, run: dict) -> WarrantSelectionResult:
        execution_id = run["execution_id"]
        monitoring_data = run["stages"]["monitoring"]["result"]
        monitoring = MonitoringResult.model_validate(monitoring_data)
        screening = SelectionResult.model_validate(run["stages"]["screening"]["result"])
        gate = self._screening_market_gate(run, screening)
        blocked = gate.status == "blocked" or (
            monitoring.market_gate is not None and monitoring.market_gate.status == "blocked"
        )
        ranking_metric = run.get("config_overrides", {}).get("screening", {}).get(
            "ranking_metric", settings.screening.ranking_metric,
        )
        if blocked:
            logger.warning("Market gate blocked new entries; searching eligible challengers for advisory comparison")
        context = build_warrant_selection_context(
            run,
            screening,
            monitoring,
            blocked=blocked,
            ranking_metric=ranking_metric,
        )

        # Absence from the ENTRY shortlist is normal for incumbents. Monitoring ranks
        # use the full evaluated universe; missing ranks here mean unavailable/invalid data.
        unranked_incumbents = context.challenger_ranking.unranked_incumbents
        if unranked_incumbents:
            logger.warning(
                "Challenger discovery: retained underlyings lack valid %s ranks: %s; "
                "benchmark uses ranked holdings only",
                ranking_metric, ", ".join(unranked_incumbents),
            )
        for symbol in context.unresolved_roll_symbols:
            logger.info(
                "Roll candidate %s has no underlying ISIN in screening — cannot search replacement",
                symbol,
            )

        async def on_progress(phase: Literal["entry", "roll"], done: int, total: int, active: list[str]) -> None:
            await update_stage_progress(execution_id, "warrant_selection", {
                "phase": phase, "done": done, "total": total, "active": active,
                "challenger_count": len(context.challenger_ranking.symbols),
            })

        overrides = await warrant_availability.overrides_map()
        ws_overrides = run.get("config_overrides", {}).get("warrant_selection", {})
        ws_cfg = resolve_warrant_selection_settings(ws_overrides)
        async with FinHubTool() as finhub:
            await self._wake_finhub(execution_id, finhub, "warrant_selection")
            result = await WarrantSelectionAgent(
                finhub=finhub,
                prices=context.prices,
                min_days_to_expiry=ws_cfg.min_days_to_expiry,
                max_days_to_expiry=ws_cfg.max_days_to_expiry,
                strike_min_factor=ws_cfg.strike_min_factor,
                strike_max_factor=ws_cfg.strike_max_factor,
                min_score=ws_cfg.min_score,
                spread_max_pct=ws_cfg.spread_max_pct,
                atm_band_fallback=ws_cfg.atm_band_fallback,
                max_selected=0 if blocked else monitoring.free_positions,
                isin_overrides=overrides,
                on_progress=on_progress,
                roll_candidates=context.roll_candidates,
                roll_min_improvement=ws_cfg.roll_min_improvement,
                challenger_symbols=context.challenger_ranking.symbols,
            ).run(SelectionResult(
                selected=context.candidates,
                scores={ticker.symbol: 1.0 for ticker in context.candidates},
                rationale={},
            ))

        result.challenger_ranking_metric = ranking_metric
        result.challenger_benchmark_symbol = context.challenger_ranking.benchmark_symbol
        result.challenger_benchmark_rank = context.challenger_ranking.benchmark_rank
        result.challenger_unranked_incumbents = unranked_incumbents
        result.entry_blocked_by_market_gate = blocked
        return result

    async def _run_monitoring(self, run: dict) -> MonitoringResult:
        return await run_monitoring(self, run)

    @staticmethod
    async def _read_order_sync(run: dict) -> tuple[OrderSyncState | None, str | None]:
        try:
            return await fetch_order_sync(run), None
        except (OrderSyncUnavailable, PyMongoError, httpx.HTTPError) as exc:
            logger.warning("Cannot verify broker order sync: %s", exc)
            return None, f"Cannot verify broker order sync: {exc}"

    async def _monitoring_order_sync(
        self, run: dict, result: MonitoringResult, holdings: list[Position],
        source: str, max_positions: int,
    ) -> MonitoringResult:
        return await apply_monitoring_order_sync(
            self, run, result, holdings, source, max_positions
        )

    @staticmethod
    def _normalize_underlying_symbol_for_screening(
        symbol: str,
        screening_symbols: set[str],
    ) -> str:
        if symbol in screening_symbols:
            return symbol
        if "." in symbol:
            base = symbol.split(".", 1)[0]
            if base in screening_symbols:
                return base
        return symbol

    async def _fetch_warrant_snapshots(self, warrant_isins: list[str]) -> dict[str, WarrantSnapshot]:
        """Fetch current warrant snapshot data for monitoring health checks."""
        if not warrant_isins:
            return {}

        unique_isins = list(dict.fromkeys(x for x in warrant_isins if x))
        today = date.today()
        async with FinHubTool() as finhub:
            return await fetch_warrant_snapshots(finhub, unique_isins, today)

    async def _fetch_warrant_underlying_map(self, run: dict, holdings: list[Position]) -> dict[str, str]:
        """Resolve {warrant_isin -> underlying_symbol} live via FinHub /instruments."""
        if not holdings:
            return {}
        async with FinHubTool() as finhub:
            return await fetch_warrant_underlying_map(finhub, holdings)

    async def _resolve_underlying_names_from_universe(
        self,
        holdings: list[Position],
        warrant_underlying_map: dict[str, str],
        universe_names_by_isin: dict[str, str],
    ) -> dict[str, str]:
        """Resolve held underlying names via warrant /instruments -> underlying ISIN -> universe name."""
        if not holdings or not universe_names_by_isin:
            return {}

        async with FinHubTool() as finhub:
            return await resolve_underlying_names_from_universe(
                finhub, holdings, warrant_underlying_map, universe_names_by_isin
            )

    async def _fetch_held_since(self, run: dict) -> dict[str, date]:
        """Return {warrant_wkn -> held_since_date} using latest snapshot per depot.

        For virtual depots only, missing held_since_date values fall back to BUY
        transactions when available.
        """
        return await fetch_held_since(run)

    async def _fetch_reentry_blocked_symbols(
        self,
        run: dict,
        *,
        screening_symbols: set[str],
        prevention_days: int,
    ) -> set[str]:
        """Return underlyings sold within the configured re-entry prevention window."""
        return await fetch_reentry_blocked_symbols(
            run, screening_symbols=screening_symbols, prevention_days=prevention_days
        )

    async def _run_portfolio(self, run: dict) -> PortfolioProposal:
        warrant_result = WarrantSelectionResult.model_validate(
            run["stages"]["warrant_selection"]["result"]
        )
        portfolio_context = build_portfolio_context(run, warrant_result)
        selection = portfolio_context.selection
        current_holdings = await self._fetch_holdings(run)
        account_snapshot = await self._fetch_portfolio_account_snapshot(
            run,
            current_holdings,
            portfolio_context.sectors_by_underlying_isin,
            portfolio_context.underlying_isins_by_symbol,
            portfolio_context.underlying_names_by_symbol,
        )
        order_state: OrderSyncState | None = None
        order_error: str | None = None
        if account_snapshot.source == "real":
            order_state, order_error = await self._read_order_sync(run)
            order_safety = prepare_portfolio_order_safety(
                run=run,
                sizing_method=settings.portfolio.sizing_method,
                current_holdings=current_holdings,
                account_snapshot=account_snapshot,
                warrant_result=warrant_result,
                selection=selection,
                order_state=order_state,
                order_error=order_error,
            )
            order_state = order_safety.order_state
            order_error = order_safety.order_error
            selection = order_safety.selection
        portfolio_overrides = run.get("config_overrides", {}).get("portfolio", {})
        proposal = await PortfolioConstructionAgent(
            capital_eur=run.get("capital_eur", settings.portfolio.capital_eur),
            current_holdings=current_holdings,
            sizing_method=settings.portfolio.sizing_method,
            max_positions=self._portfolio_max_positions(run),
            slippage_bps=portfolio_overrides.get("slippage_bps", settings.portfolio.slippage_bps),
            planned_metadata_by_isin=portfolio_context.planned_metadata_by_isin,
            kept_warrant_isins=portfolio_context.kept_warrant_isins,
            roll_replacements=warrant_result.roll_selected,
            roll_incumbent_isins=portfolio_context.roll_incumbent_isins,
            account_snapshot=account_snapshot,
            pending_buy_isins=set(account_snapshot.pending_buy_isins),
            use_planned_sale_proceeds=account_snapshot.source != "real",
        ).run(selection)
        if account_snapshot.source == "real":
            proposal = apply_portfolio_proposal_safeguards(
                proposal,
                account_snapshot=account_snapshot,
                order_state=order_state,
                order_error=order_error,
                warrant_result=warrant_result,
            )
        return proposal

    async def _fetch_portfolio_account_snapshot(
        self,
        run: dict,
        holdings: list[Position],
        sectors_by_underlying_isin: dict[str, str],
        underlying_isins_by_symbol: dict[str, str],
        underlying_names_by_symbol: dict[str, str] | None = None,
        *,
        underlying_map: dict[str, str] | None = None,
        warrant_quotes: dict[str, WarrantSnapshot] | None = None,
    ) -> PortfolioAccountSnapshot:
        return await fetch_portfolio_account_snapshot(
            run,
            holdings=holdings,
            sectors_by_underlying_isin=sectors_by_underlying_isin,
            underlying_isins_by_symbol=underlying_isins_by_symbol,
            underlying_names_by_symbol=underlying_names_by_symbol,
            underlying_map=underlying_map,
            warrant_quotes=warrant_quotes,
            fetch_underlying_map=self._fetch_warrant_underlying_map,
            fetch_warrant_snapshots=self._fetch_warrant_snapshots,
        )

    async def _fetch_holdings(self, run: dict) -> list[Position]:
        """Return current holdings from the depot linked to the QuantSystem."""
        return await fetch_holdings(run)

    async def _run_risk(self, run: dict) -> RiskAssessment:
        proposal = PortfolioProposal.model_validate(run["stages"]["portfolio"]["result"])
        snapshot = proposal.account_snapshot
        if snapshot and snapshot.source == "real":
            state, error = await self._read_order_sync(run)
            if not order_sync_matches_run(state, snapshot.order_sync_run_id):
                snapshot.valuation_errors.append(error or "Broker order sync changed; restart Monitoring")
        risk_overrides = run.get("config_overrides", {}).get("risk", {})
        risk_config = settings.risk.model_dump() | risk_overrides
        return await RiskAgent(
            max_position_multiple=risk_config["max_position_multiple"],
            max_sector_weight=risk_config["max_sector_weight"],
            max_positions=self._portfolio_max_positions(run),
            quote_max_age_hours=settings.portfolio.quote_max_age_hours,
        ).run(proposal)

    async def _run_execution(self, run: dict) -> ExecutionPlan:
        assessment = RiskAssessment.model_validate(run["stages"]["risk"]["result"])
        snapshot_data = (run.get("stages", {}).get("portfolio", {}).get("result") or {}).get("account_snapshot") or {}
        state: OrderSyncState | None = None
        error: str | None = None
        if snapshot_data.get("source") == "real":
            state, error = await self._read_order_sync(run)
        warnings = apply_execution_order_safety(assessment, snapshot_data, state, error)
        plan = await TradeExecutionAgent(
            dry_run=settings.execution.dry_run,
            min_trade_eur=settings.execution.min_trade_eur,
            order_type=settings.execution.order_type,
        ).run(assessment)
        plan.warnings.extend(warnings)
        return plan


_pipeline = Pipeline()


def get_pipeline() -> Pipeline:
    return _pipeline
