from dataclasses import dataclass
from typing import Any

from app.models.market import Ticker
from app.models.signals import (
    MonitoringResult,
    SelectionResult,
    WarrantSelectionResult,
)


@dataclass
class PortfolioContext:
    selection: SelectionResult
    roll_incumbent_isins: dict[str, str]
    underlying_isins_by_symbol: dict[str, str]
    underlying_names_by_symbol: dict[str, str]
    sectors_by_underlying_isin: dict[str, str]
    kept_warrant_isins: set[str]
    planned_metadata_by_isin: dict[str, dict[str, Any]]


def build_portfolio_context(
    run: dict[str, Any],
    warrant_result: WarrantSelectionResult,
) -> PortfolioContext:
    warrant_tickers = [
        Ticker(
            symbol=warrant.warrant_wkn or warrant.warrant_isin,
            isin=warrant.warrant_isin,
            name=warrant.underlying.name,
        )
        for warrant in warrant_result.selected
    ]
    scores = {
        warrant.warrant_wkn or warrant.warrant_isin: warrant.score
        for warrant in warrant_result.selected
    }
    selection = SelectionResult(
        selected=warrant_tickers,
        scores=scores,
        rationale={},
    )
    roll_incumbent_isins = {
        replacement.underlying.symbol: incumbent.warrant_isin
        for replacement in warrant_result.roll_selected
        if (
            incumbent := warrant_result.roll_incumbents.get(
                replacement.underlying.symbol
            )
        )
    }

    research_data = run.get("stages", {}).get("research", {}).get("result", {}) or {}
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
        for symbol, fundamentals in research_data.get("fundamentals", {}).items()
        if (
            symbol in underlying_isins_by_symbol
            and isinstance(fundamentals, dict)
            and fundamentals.get("sector")
        )
    }

    kept_warrant_isins: set[str] = set()
    monitoring_data = run.get("stages", {}).get("monitoring", {}).get("result")
    if monitoring_data:
        monitoring = MonitoringResult.model_validate(monitoring_data)
        kept_warrant_isins = {
            position.warrant_isin
            for position in monitoring.positions_to_keep
            if position.warrant_isin
        }

    planned_metadata_by_isin = {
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
    }

    return PortfolioContext(
        selection=selection,
        roll_incumbent_isins=roll_incumbent_isins,
        underlying_isins_by_symbol=underlying_isins_by_symbol,
        underlying_names_by_symbol=underlying_names_by_symbol,
        sectors_by_underlying_isin=sectors_by_underlying_isin,
        kept_warrant_isins=kept_warrant_isins,
        planned_metadata_by_isin=planned_metadata_by_isin,
    )
