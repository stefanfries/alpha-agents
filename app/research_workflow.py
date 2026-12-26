import asyncio
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from app import warrant_availability
from app.agents.research import ResearchAgent, ResearchInput
from app.agents.universe import UniverseAgent, UniverseInput
from app.config import settings
from app.db import update_stage_progress
from app.models.signals import ResearchResult, UniverseResult
from app.tools.finhub import FinHubTool
from app.tools.wikipedia import WikipediaIndexTool
from app.tools.yfinance import YFinanceTool

WakeFinHub = Callable[[str, FinHubTool, str], Awaitable[None]]


async def run_universe(run: dict[str, Any], wake_finhub: WakeFinHub) -> UniverseResult:
    execution_id = run["execution_id"]
    async with FinHubTool() as finhub, WikipediaIndexTool() as wikipedia:
        await wake_finhub(execution_id, finhub, "universe")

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
        adr_tickers = [ticker for ticker in result.tickers if ticker.isin in adr_set]

        async def on_avail_progress(done: int, total: int) -> None:
            await update_stage_progress(execution_id, "universe", {
                "step": "warrants", "done": done, "total": total,
            })

        await warrant_availability.scan(finhub, adr_tickers, on_avail_progress)
        await update_stage_progress(execution_id, "universe", None)
        return result


async def wake_finhub(execution_id: str, finhub: FinHubTool, stage: str) -> None:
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


async def run_research(run: dict[str, Any]) -> ResearchResult:
    execution_id = run["execution_id"]
    universe = UniverseResult.model_validate(run["stages"]["universe"]["result"])
    total = len(universe.tickers)
    last_progress: list[int] = [0]
    batch = max(1, total // 20)

    async def on_progress(step: str, done: int, total: int) -> None:
        if step == "ohlcv" or done - last_progress[0] >= batch or done == total:
            last_progress[0] = done
            await update_stage_progress(
                execution_id,
                "research",
                {"step": step, "done": done, "total": total},
            )

    async with YFinanceTool() as yfinance:
        result = await ResearchAgent(tool=yfinance, on_progress=on_progress).run(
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
