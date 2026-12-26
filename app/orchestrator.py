import asyncio
import logging
import traceback
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

import httpx
from pymongo.errors import PyMongoError

from app import warrant_availability
from app.accounting import sum_latest_cash_balances_eur
from app.agents.execution import TradeExecutionAgent
from app.agents.monitoring import MonitoringAgent, MonitoringInput, WarrantSnapshot
from app.agents.portfolio import PortfolioConstructionAgent
from app.agents.research import ResearchAgent, ResearchInput
from app.agents.risk import RiskAgent
from app.agents.screening import SecuritySelectionAgent
from app.agents.universe import UniverseAgent, UniverseInput
from app.agents.warrant_selection import WarrantSelectionAgent
from app.config import MonitoringSettings, resolve_warrant_selection_settings, settings
from app.db import (
    executions_collection,
    finance_db,
    quant_systems_collection,
    update_stage_progress,
    virtual_depot_snapshots_collection,
    virtual_depots_collection,
)
from app.depot_data import (
    fetch_held_since,
    fetch_holdings,
    fetch_order_sync,
    fetch_reentry_blocked_symbols,
)
from app.models.market import Position, Ticker
from app.models.signals import (
    ExecutionPlan,
    MarketGate,
    MonitoringResult,
    PortfolioAccountSnapshot,
    PortfolioProposal,
    ResearchResult,
    RiskAssessment,
    RollCandidate,
    SelectionResult,
    UniverseResult,
    WarrantSelectionResult,
)
from app.order_sync import OrderSyncState, OrderSyncUnavailable, pending_buy_isins
from app.policies.screening_ranking import build_screening_ranks
from app.policies.trend_detection import TrendDetectionPolicyConfig
from app.portfolio_valuation import build_portfolio_account_snapshot
from app.tools.finhub import FinHubTool
from app.tools.wikipedia import WikipediaIndexTool
from app.tools.yfinance import YFinanceTool
from app.warrant_snapshots import fetch_warrant_snapshots
from app.warrant_underlyings import (
    fetch_warrant_underlying_map,
    resolve_underlying_names_from_universe,
)

logger = logging.getLogger(__name__)

PIPELINE_STAGES = (
    "universe",
    "research",
    "screening",
    "monitoring",
    "warrant_selection",
    "portfolio",
    "risk",
    "execution",
)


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
        coll = executions_collection()
        run = await coll.find_one({"execution_id": execution_id})
        if run is None:
            logger.error("run_stage: execution %r not found", execution_id)
            return
        try:
            result = await self._dispatch(stage, run)
            hitl_mode = run.get("hitl_mode", True)
            updates = {
                f"stages.{stage}.result": result.model_dump(mode="json"),
                f"stages.{stage}.status": "awaiting_review" if hitl_mode else "approved",
                "current_stage": stage,
            }
            if hitl_mode:
                updates["status"] = "awaiting_review"
            else:
                next_index = PIPELINE_STAGES.index(stage) + 1
                if next_index < len(PIPELINE_STAGES):
                    next_stage = PIPELINE_STAGES[next_index]
                    updates.update({
                        "current_stage": next_stage,
                        f"stages.{next_stage}.status": "running",
                        "status": "running",
                    })
                else:
                    next_stage = None
                    updates["status"] = "complete"
            await coll.update_one(
                {"execution_id": execution_id},
                {"$set": updates},
            )
            if not hitl_mode and next_stage:
                await self.run_stage(execution_id, next_stage)
        except Exception:
            tb = traceback.format_exc()
            logger.exception("Stage %r failed for execution %s", stage, execution_id)
            await coll.update_one(
                {"execution_id": execution_id},
                {"$set": {
                    f"stages.{stage}.status": "error",
                    f"stages.{stage}.error": tb,
                    "status": "error",
                }},
            )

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
        execution_id = run["execution_id"]
        async with FinHubTool() as finhub, WikipediaIndexTool() as wikipedia:
            await self._wake_finhub(execution_id, finhub, "universe")

            async def on_universe_progress(done: int, total: int) -> None:
                await update_stage_progress(execution_id, "universe", {
                    "step": "instruments",
                    "done": done,
                    "total": total,
                    "message": "Resolving instrument mappings…",
                })

            result = await UniverseAgent(
                finhub=finhub,
                wikipedia=wikipedia,
                on_progress=on_universe_progress,
            ).run(
                UniverseInput(indices=run.get("indices", []))
            )

            # Warrant availability is only uncertain for ADRs — regular stocks
            # reliably have warrants at comdirect, so only ADR ISINs are scanned.
            adr_set = set(result.adr_isins)
            adr_tickers = [t for t in result.tickers if t.isin in adr_set]

            async def on_avail_progress(done: int, total: int) -> None:
                await update_stage_progress(execution_id, "universe", {
                    "step": "warrants", "done": done, "total": total,
                })

            await warrant_availability.scan(finhub, adr_tickers, on_avail_progress)
            await update_stage_progress(execution_id, "universe", None)
            return result

    async def _wake_finhub(self, execution_id: str, finhub: FinHubTool, stage: str) -> None:
        """Ping FinHub; if cold-start takes >3 s, surface a progress message."""
        ping_task = asyncio.create_task(finhub.ping())
        await asyncio.sleep(3)
        if not ping_task.done():
            await update_stage_progress(execution_id, stage, {
                "message": "Waking up FinHub API (may take 30–60 s)…",
                "waking_up_since": datetime.now(timezone.utc).isoformat(),
            })
            try:
                await ping_task
            except Exception:
                pass
            await update_stage_progress(execution_id, stage, None)

    async def _run_research(self, run: dict) -> ResearchResult:
        execution_id = run["execution_id"]
        universe = UniverseResult.model_validate(run["stages"]["universe"]["result"])
        total = len(universe.tickers)
        _last: list[int] = [0]
        batch = max(1, total // 20)

        async def on_progress(step: str, done: int, total: int) -> None:
            if step == "ohlcv" or done - _last[0] >= batch or done == total:
                _last[0] = done
                await update_stage_progress(execution_id, "research", {"step": step, "done": done, "total": total})

        async with YFinanceTool() as yf:
            result = await ResearchAgent(tool=yf, on_progress=on_progress).run(
                ResearchInput(
                    tickers=universe.tickers,
                    lookback_days=settings.research.lookback_days,
                    universe_source=universe.source,
                )
            )
        # OHLCV bars are excluded from the stored document — 500+ tickers × 365 bars
        # exceeds MongoDB's 16 MB BSON limit. Bars are re-fetched in the screening stage.
        # The small benchmark series is retained for screening's configurable market gate.
        return ResearchResult(
            tickers=result.tickers,
            bars={},
            fundamentals=result.fundamentals,
            benchmark_symbol=result.benchmark_symbol,
            benchmark_bars=result.benchmark_bars,
            market_regime=result.market_regime,
        )

    async def _run_screening(self, run: dict) -> SelectionResult:
        research = ResearchResult.model_validate(run["stages"]["research"]["result"])
        async with YFinanceTool() as yf:
            bars = await yf.fetch_ohlcv_batch(research.tickers, settings.research.lookback_days)
        research_with_bars = ResearchResult(
            tickers=research.tickers,
            bars=bars,
            fundamentals=research.fundamentals,
            benchmark_symbol=research.benchmark_symbol,
            benchmark_bars=research.benchmark_bars,
            market_regime=research.market_regime,
        )
        overrides = run.get("config_overrides", {}).get("screening", {})
        screening_cfg = settings.screening.model_copy(update=overrides)
        result = await SecuritySelectionAgent(
            settings=screening_cfg,
        ).run(research_with_bars)
        return result

    async def _run_warrant_selection(self, run: dict) -> WarrantSelectionResult:
        execution_id = run["execution_id"]
        monitoring_data = run["stages"]["monitoring"]["result"]
        monitoring = MonitoringResult.model_validate(monitoring_data)
        screening = SelectionResult.model_validate(run["stages"]["screening"]["result"])
        gate = self._screening_market_gate(run, screening)
        blocked = gate.status == "blocked" or (
            monitoring.market_gate is not None and monitoring.market_gate.status == "blocked"
        )
        if blocked:
            excluded_symbols = set(monitoring.excluded_symbols)
            candidates = [ticker for ticker in screening.selected if ticker.symbol not in excluded_symbols]
            logger.warning("Market gate blocked new entries; searching eligible challengers for advisory comparison")
        else:
            candidates = monitoring.entry_candidates

        research = ResearchResult.model_validate(run["stages"]["research"]["result"])
        prices: dict[str, float] = {
            sym: float(fund["currentPrice"])
            for sym, fund in research.fundamentals.items()
            if fund.get("currentPrice")
        }

        ranking_metric = run.get("config_overrides", {}).get("screening", {}).get(
            "ranking_metric", settings.screening.ranking_metric,
        )
        ranks = build_screening_ranks(screening, ranking_metric)
        retained_symbols = {
            review.underlying_symbol
            for review in [*monitoring.positions_to_keep, *monitoring.positions_to_roll]
        }
        # Absence from the ENTRY shortlist is normal for incumbents. Monitoring ranks
        # use the full evaluated universe; missing ranks here mean unavailable/invalid data.
        unranked_incumbents = sorted(retained_symbols - ranks.keys())
        if unranked_incumbents:
            logger.warning(
                "Challenger discovery: retained underlyings lack valid %s ranks: %s; "
                "benchmark uses ranked holdings only",
                ranking_metric, ", ".join(unranked_incumbents),
            )
        benchmark_symbol = max(
            retained_symbols & ranks.keys(),
            key=lambda symbol: (ranks[symbol]["rank"], symbol),
            default=None,
        )
        benchmark_rank = ranks[benchmark_symbol]["rank"] if benchmark_symbol is not None else None
        screened_symbols = {ticker.symbol for ticker in screening.selected}
        challenger_symbols = [
            ticker.symbol for ticker in candidates
            if ticker.symbol in screened_symbols
            and ticker.symbol in ranks
            and benchmark_rank is not None
            and ranks[ticker.symbol]["rank"] < benchmark_rank
        ]
        underlying_by_symbol = {
            t.symbol: t for t in (screening.all_tickers or screening.selected) if t.isin
        }
        roll_candidates: list[RollCandidate] = []
        for review in monitoring.positions_to_roll:
            underlying = underlying_by_symbol.get(review.underlying_symbol)
            if underlying is None:
                logger.info(
                    "Roll candidate %s has no underlying ISIN in screening — cannot search replacement",
                    review.underlying_symbol,
                )
                continue
            roll_candidates.append(RollCandidate(
                underlying=underlying,
                warrant_isin=review.warrant_isin,
                warrant_wkn=review.warrant_wkn,
                spread_pct=review.spread_pct,
                leverage=review.leverage,
                delta=review.delta,
                days_to_maturity=review.days_to_maturity,
                strike=review.strike,
                maturity_date=review.maturity_date,
            ))

        async def on_progress(phase: Literal["entry", "roll"], done: int, total: int, active: list[str]) -> None:
            await update_stage_progress(execution_id, "warrant_selection", {
                "phase": phase, "done": done, "total": total, "active": active,
                "challenger_count": len(challenger_symbols),
            })

        overrides = await warrant_availability.overrides_map()
        ws_overrides = run.get("config_overrides", {}).get("warrant_selection", {})
        ws_cfg = resolve_warrant_selection_settings(ws_overrides)
        async with FinHubTool() as finhub:
            await self._wake_finhub(execution_id, finhub, "warrant_selection")
            result = await WarrantSelectionAgent(
                finhub=finhub,
                prices=prices,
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
                roll_candidates=roll_candidates,
                roll_min_improvement=ws_cfg.roll_min_improvement,
                challenger_symbols=challenger_symbols,
            ).run(SelectionResult(selected=candidates, scores={t.symbol: 1.0 for t in candidates}, rationale={}))

        result.challenger_ranking_metric = ranking_metric
        result.challenger_benchmark_symbol = benchmark_symbol
        result.challenger_benchmark_rank = benchmark_rank
        result.challenger_unranked_incumbents = unranked_incumbents
        result.entry_blocked_by_market_gate = blocked
        return result

    async def _run_monitoring(self, run: dict) -> MonitoringResult:
        screening = SelectionResult.model_validate(run["stages"]["screening"]["result"])
        screening_overrides = run.get("config_overrides", {}).get("screening", {})
        market_gate = self._screening_market_gate(run, screening)
        name_source = screening.all_tickers or screening.selected
        universe_names_by_isin = {t.isin: t.name for t in name_source if t.isin and t.name}
        underlying_names = {t.symbol: t.name for t in name_source if t.name}
        screening_symbols = set(screening.trend_signals.keys())
        current_holdings = await self._fetch_holdings(run)
        max_positions = self._portfolio_max_positions(run)

        # Warrant selection fills free positions from the permitted candidate pool.
        if not current_holdings:
            account_snapshot = await self._fetch_portfolio_account_snapshot(
                run,
                [],
                {},
                {},
                underlying_map={},
                warrant_quotes={},
            )
            free = max_positions
            result = MonitoringResult(
                positions_to_sell=[],
                positions_to_keep=[],
                positions_to_roll=[],
                entry_candidates=[] if market_gate.status == "blocked" else screening.selected,
                free_positions=free,
                excluded_symbols=[],
                market_gate=market_gate,
                nav_eur=account_snapshot.nav_eur,
                total_cash_eur=account_snapshot.total_cash_eur,
                available_cash_eur=account_snapshot.available_cash_eur,
                unavailable_cash_eur=(
                    account_snapshot.total_cash_eur - account_snapshot.available_cash_eur
                    if account_snapshot.total_cash_eur is not None and account_snapshot.available_cash_eur is not None
                    else None
                ),
                valuation_errors=account_snapshot.valuation_errors,
            )
            return await self._monitoring_order_sync(run, result, current_holdings, account_snapshot.source, max_positions)

        warrant_underlying_map = await self._fetch_warrant_underlying_map(run, current_holdings)
        if screening_symbols:
            warrant_underlying_map = {
                key: self._normalize_underlying_symbol_for_screening(value, screening_symbols)
                for key, value in warrant_underlying_map.items()
            }
        warrant_isins = [pos.ticker.isin for pos in current_holdings if pos.ticker.isin]
        warrant_snapshots = await self._fetch_warrant_snapshots(warrant_isins)
        account_snapshot = await self._fetch_portfolio_account_snapshot(
            run,
            current_holdings,
            {},
            {},
            underlying_map=warrant_underlying_map,
            warrant_quotes=warrant_snapshots,
        )
        # Prefer canonical universe names by resolving each held warrant to underlying ISIN via /instruments.
        names_from_universe = await self._resolve_underlying_names_from_universe(
            holdings=current_holdings,
            warrant_underlying_map=warrant_underlying_map,
            universe_names_by_isin=universe_names_by_isin,
        )
        underlying_names.update(names_from_universe)
        held_since_map = await self._fetch_held_since(run)
        overrides = run.get("config_overrides", {}).get("monitoring", {})
        if overrides:
            base = settings.monitoring.model_dump()
            for k, v in overrides.items():
                if isinstance(v, dict) and isinstance(base.get(k), dict):
                    base[k] = {**base[k], **v}
                else:
                    base[k] = v
            mon_cfg = MonitoringSettings.model_validate(base)
        else:
            mon_cfg = settings.monitoring
        reentry_blocked_symbols = await self._fetch_reentry_blocked_symbols(
            run,
            screening_symbols=screening_symbols,
            prevention_days=mon_cfg.re_entry_prevention_days,
        )
        enabled_break_rules = TrendDetectionPolicyConfig.from_mapping(
            {**settings.screening.model_dump(), **screening_overrides}
        ).exit_enabled_rules()
        result = await MonitoringAgent(
            settings=mon_cfg,
            max_positions=max_positions,
        ).run(MonitoringInput(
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
        ))

        # Monitoring is classification-only. Replacement lookup happens in warrant_selection.
        result.keep_existing_isins = []
        result.roll_underlyings = sorted({p.underlying_symbol for p in result.positions_to_roll if p.underlying_symbol})
        result.roll_keep_underlyings = []
        result = result.model_copy(update={
            "nav_eur": account_snapshot.nav_eur,
            "total_cash_eur": account_snapshot.total_cash_eur,
            "available_cash_eur": account_snapshot.available_cash_eur,
            "unavailable_cash_eur": (
                account_snapshot.total_cash_eur - account_snapshot.available_cash_eur
                if account_snapshot.total_cash_eur is not None and account_snapshot.available_cash_eur is not None
                else None
            ),
            "valuation_errors": account_snapshot.valuation_errors,
        })
        return await self._monitoring_order_sync(run, result, current_holdings, account_snapshot.source, max_positions)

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
        if source != "real":
            return result
        if any(not holding.ticker.isin for holding in holdings):
            return result.model_copy(update={
                "order_sync_error": "A held position lacks an ISIN; BUY proposals are blocked",
                "entry_candidates": [], "free_positions": 0,
            })
        state, error = await self._read_order_sync(run)
        if state is None:
            return result.model_copy(update={
                "order_sync_error": error,
                "entry_candidates": [], "free_positions": 0,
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
            "excluded_symbols": sorted(excluded), "entry_candidates": candidates,
        })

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
        # Build SelectionResult for PortfolioAgent — each position is the warrant instrument
        warrant_tickers = [
            Ticker(symbol=w.warrant_wkn or w.warrant_isin, isin=w.warrant_isin, name=w.underlying.name)
            for w in warrant_result.selected
        ]
        scores = {(w.warrant_wkn or w.warrant_isin): w.score for w in warrant_result.selected}
        selection = SelectionResult(selected=warrant_tickers, scores=scores, rationale={})
        roll_incumbent_isins = {
            replacement.underlying.symbol: incumbent.warrant_isin
            for replacement in warrant_result.roll_selected
            if (incumbent := warrant_result.roll_incumbents.get(replacement.underlying.symbol))
        }

        current_holdings = await self._fetch_holdings(run)
        research_data = run.get("stages", {}).get("research", {}).get("result", {}) or {}
        raw_fundamentals = research_data.get("fundamentals", {})
        underlying_isins_by_symbol = {
            ticker["symbol"]: ticker["isin"]
            for ticker in research_data.get("tickers", [])
            if ticker.get("symbol") and ticker.get("isin")
        }
        underlying_names_by_symbol = {
            ticker["symbol"]: ticker["name"]
            for ticker in research_data.get("tickers", [])
            if ticker.get("symbol") and ticker.get("name")
        }
        sectors_by_underlying_isin = {
            underlying_isins_by_symbol[symbol]: str(fundamentals["sector"])
            for symbol, fundamentals in raw_fundamentals.items()
            if (
                symbol in underlying_isins_by_symbol
                and isinstance(fundamentals, dict)
                and fundamentals.get("sector")
            )
        }
        account_snapshot = await self._fetch_portfolio_account_snapshot(
            run,
            current_holdings,
            sectors_by_underlying_isin,
            underlying_isins_by_symbol,
            underlying_names_by_symbol,
        )
        order_state: OrderSyncState | None = None
        order_error: str | None = None
        if account_snapshot.source == "real":
            order_state, order_error = await self._read_order_sync(run)
            if settings.portfolio.sizing_method != "equal":
                order_error = "Only equal sizing supports real-depot open-order safeguards"
                order_state = None
            monitoring_result = (
                run.get("stages", {}).get("monitoring", {}).get("result") or {}
            )
            monitoring_order_sync = monitoring_result.get("order_sync") or {}
            monitoring_run_id = monitoring_order_sync.get("run_id")
            if order_state and (
                not monitoring_run_id or order_state.run_id != str(monitoring_run_id)
            ):
                order_error = "Broker order sync changed since Monitoring; restart Monitoring before generating BUY proposals"
                order_state = None
            if any(not holding.ticker.isin for holding in current_holdings):
                order_error = "A held position lacks an ISIN; BUY proposals are blocked"
                order_state = None
            if any(not holding.underlying_isin for holding in account_snapshot.holdings):
                order_error = "A held position has no verified underlying; BUY proposals are blocked"
                order_state = None
            if order_state is None and not order_error:
                order_error = "Broker order sync is unavailable; BUY proposals are blocked"
            if order_error:
                account_snapshot.valuation_errors.append(order_error)
            if order_state:
                account_snapshot.order_sync_run_id = order_state.run_id
                account_snapshot.pending_buy_isins = sorted(pending_buy_isins(order_state, current_holdings))
                blocked_underlyings = {
                    order.underlying_isin for order in order_state.orders
                } | {holding.underlying_isin for holding in account_snapshot.holdings}
                selected = [
                    warrant for warrant in warrant_result.selected
                    if warrant.underlying.isin and warrant.underlying.isin not in blocked_underlyings
                ]
                warrant_tickers = [
                    Ticker(symbol=w.warrant_wkn or w.warrant_isin, isin=w.warrant_isin, name=w.underlying.name)
                    for w in selected
                ]
                selection = SelectionResult(selected=warrant_tickers, scores=scores, rationale={})
        # Warrant ISINs that monitoring decided to keep — excluded from close_positions
        kept_warrant_isins: set[str] = set()
        monitoring_data = run.get("stages", {}).get("monitoring", {}).get("result")
        if monitoring_data:
            monitoring = MonitoringResult.model_validate(monitoring_data)
            kept_warrant_isins = {p.warrant_isin for p in monitoring.positions_to_keep if p.warrant_isin}
        portfolio_overrides = run.get("config_overrides", {}).get("portfolio", {})
        proposal = await PortfolioConstructionAgent(
            capital_eur=run.get("capital_eur", settings.portfolio.capital_eur),
            current_holdings=current_holdings,
            sizing_method=settings.portfolio.sizing_method,
            max_positions=self._portfolio_max_positions(run),
            slippage_bps=portfolio_overrides.get("slippage_bps", settings.portfolio.slippage_bps),
            planned_metadata_by_isin={
                warrant.warrant_isin: {
                    "underlying_isin": warrant.underlying.isin or "",
                    "underlying_symbol": warrant.underlying.symbol,
                    "ask": warrant.ask,
                    "reason": warrant.rationale,
                    "sector": sectors_by_underlying_isin.get(warrant.underlying.isin or "", ""),
                    "issuer_action": warrant.issuer_action,
                    "issuer_no_fee_action": warrant.issuer_no_fee_action,
                }
                for warrant in [*warrant_result.selected, *warrant_result.roll_selected]
            },
            kept_warrant_isins=kept_warrant_isins,
            roll_replacements=warrant_result.roll_selected,
            roll_incumbent_isins=roll_incumbent_isins,
            account_snapshot=account_snapshot,
            pending_buy_isins=set(account_snapshot.pending_buy_isins),
            use_planned_sale_proceeds=account_snapshot.source != "real",
        ).run(selection)
        if account_snapshot.source == "real":
            if order_state is None or account_snapshot.valuation_errors:
                proposal.positions = []
                proposal.new_positions = []
                proposal.roll_trades = []
                proposal.target_weights = {}
                proposal.sizing_blocked_reason = order_error or "Account valuation is incomplete; BUY proposals are blocked"
            else:
                active_isins = {order.isin for order in order_state.orders}
                if any(position.ticker.isin in active_isins for position in proposal.close_positions):
                    proposal.close_positions = [
                        position for position in proposal.close_positions
                        if position.ticker.isin not in active_isins
                    ]
                    proposal.warnings.append(
                        "A SELL proposal was suppressed because an order is already active for that warrant"
                    )
            if warrant_result.roll_selected:
                proposal.warnings.append(
                    "Real-depot rolls require the incumbent sale to complete before proposing the replacement BUY"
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
        qs_id = run.get("quant_system_id")
        qs = await quant_systems_collection().find_one({"quant_system_id": qs_id}) if qs_id else None
        depot_id = qs.get("depot_id") if qs else None
        source = (qs or {}).get("depot_type", "virtual")
        errors: list[str] = []
        cash_eur: Decimal | None = None
        total_cash_eur: Decimal | None = None

        if not depot_id:
            errors.append("No depot is linked to this Quant System")
        elif source == "real":
            depot_snapshot = await finance_db()["depot_snapshots"].find_one(
                {"depot_id": depot_id}, sort=[("recorded_at", -1)]
            )
            if depot_snapshot:
                account_name = depot_snapshot.get("account_name")
                if account_name:
                    balance_records = await finance_db()["account_balances"].find(
                        {"account_name": account_name},
                        {
                            "account_type": 1,
                            "balance": 1,
                            "available_cash_amount": 1,
                            "recorded_at": 1,
                            "_id": 0,
                        },
                    ).sort("recorded_at", -1).to_list(length=None)
                    cash_eur, cash_errors = sum_latest_cash_balances_eur(
                        balance_records,
                        use_available_cash_for_verrechnungskonto=True,
                    )
                    errors.extend(cash_errors)
                    total_cash_eur, total_cash_errors = sum_latest_cash_balances_eur(balance_records)
                    errors.extend(total_cash_errors)
            else:
                errors.append("No real-depot snapshot is available")
            if cash_eur is None:
                errors.append("Current EUR cash balance is unavailable")
            if total_cash_eur is None:
                errors.append("Total EUR cash balance is unavailable")
        else:
            depot_snapshot = await virtual_depot_snapshots_collection().find_one(
                {"depot_id": depot_id}, sort=[("recorded_at", -1)]
            ) if depot_id else None
            if depot_snapshot and depot_snapshot.get("current_cash") is not None:
                cash_eur = self._parse_eur_amount(depot_snapshot["current_cash"], assume_eur=True)
            elif depot_id:
                virtual_depot = await virtual_depots_collection().find_one({"depot_id": depot_id})
                starting_capital = (virtual_depot or {}).get("starting_capital")
                if starting_capital is not None:
                    cash_eur = self._parse_eur_amount(starting_capital, assume_eur=True)
            if cash_eur is None:
                errors.append("Current virtual-depot EUR cash is unavailable")
            total_cash_eur = cash_eur

        if underlying_map is None:
            underlying_map = await self._fetch_warrant_underlying_map(run, holdings)
        if warrant_quotes is None:
            warrant_quotes = await self._fetch_warrant_snapshots(
                [position.ticker.isin for position in holdings if position.ticker.isin]
            )
        return build_portfolio_account_snapshot(
            source=source,
            cash_eur=cash_eur,
            total_cash_eur=total_cash_eur,
            holdings=holdings,
            underlying_map=underlying_map,
            warrant_quotes=warrant_quotes,
            sectors_by_underlying_isin=sectors_by_underlying_isin,
            underlying_isins_by_symbol=underlying_isins_by_symbol,
            underlying_names_by_symbol=underlying_names_by_symbol,
            errors=errors,
            now=datetime.now(timezone.utc),
            quote_max_age_hours=settings.portfolio.quote_max_age_hours,
        )

    @staticmethod
    def _parse_eur_amount(value: Any, *, assume_eur: bool = False) -> Decimal | None:
        amount = value
        if isinstance(value, dict):
            unit = value.get("unit")
            if unit and unit.upper() != "EUR":
                return None
            amount = value.get("value")
        elif not assume_eur:
            return None
        if amount in (None, ""):
            return None
        try:
            parsed = Decimal(str(amount))
        except (InvalidOperation, TypeError, ValueError):
            return None
        return parsed if parsed.is_finite() else None

    async def _fetch_holdings(self, run: dict) -> list[Position]:
        """Return current holdings from the depot linked to the QuantSystem."""
        return await fetch_holdings(run)

    async def _run_risk(self, run: dict) -> RiskAssessment:
        proposal = PortfolioProposal.model_validate(run["stages"]["portfolio"]["result"])
        snapshot = proposal.account_snapshot
        if snapshot and snapshot.source == "real":
            state, error = await self._read_order_sync(run)
            if (
                state is None
                or state.run_id != snapshot.order_sync_run_id
            ):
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
        warnings: list[str] = []
        if snapshot_data.get("source") not in {"real", "virtual"}:
            warnings.append("Account source is unavailable; BUY orders are blocked")
            assessment.approved_positions = []
            assessment.approved_roll_trades = []
        elif snapshot_data["source"] == "real":
            state, error = await self._read_order_sync(run)
            if (
                state is None
                or state.run_id != snapshot_data.get("order_sync_run_id")
            ):
                warnings.append(error or "Broker order sync changed; restart Monitoring before BUY orders")
                assessment.approved_positions = []
                assessment.approved_roll_trades = []
            else:
                blocked_underlyings = {order.underlying_isin for order in state.orders}
                old_count = len(assessment.approved_positions) + len(assessment.approved_roll_trades)
                assessment.approved_positions = [
                    position for position in assessment.approved_positions
                    if position.underlying_isin and position.underlying_isin not in blocked_underlyings
                ]
                assessment.approved_roll_trades = [
                    roll for roll in assessment.approved_roll_trades
                    if roll.replacement.underlying_isin
                    and roll.replacement.underlying_isin not in blocked_underlyings
                ]
                if len(assessment.approved_positions) + len(assessment.approved_roll_trades) != old_count:
                    warnings.append("BUY orders were blocked because of active orders or unresolved underlyings")
                active_isins = {order.isin for order in state.orders}
                if any(position.ticker.isin in active_isins for position in assessment.close_positions):
                    assessment.close_positions = [
                        position for position in assessment.close_positions
                        if position.ticker.isin not in active_isins
                    ]
                    warnings.append("An order was suppressed because an order is already active for that warrant")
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
