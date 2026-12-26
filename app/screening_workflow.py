from typing import Any

from app.agents.screening import SecuritySelectionAgent
from app.config import settings
from app.models.signals import ResearchResult, SelectionResult
from app.tools.yfinance import YFinanceTool


async def run_screening(run: dict[str, Any]) -> SelectionResult:
    research = ResearchResult.model_validate(run["stages"]["research"]["result"])
    async with YFinanceTool() as yfinance:
        bars = await yfinance.fetch_ohlcv_batch(
            research.tickers,
            settings.research.lookback_days,
        )
    research_with_bars = ResearchResult(
        tickers=research.tickers,
        bars=bars,
        fundamentals=research.fundamentals,
        benchmark_symbol=research.benchmark_symbol,
        benchmark_bars=research.benchmark_bars,
        market_regime=research.market_regime,
    )
    overrides = run.get("config_overrides", {}).get("screening", {})
    screening_settings = settings.screening.model_copy(update=overrides)
    return await SecuritySelectionAgent(settings=screening_settings).run(
        research_with_bars
    )
