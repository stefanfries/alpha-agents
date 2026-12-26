from dataclasses import dataclass
from typing import Any

from app.models.market import Ticker
from app.models.signals import (
    MonitoringResult,
    ResearchResult,
    RollCandidate,
    SelectionResult,
)
from app.policies.screening_ranking import (
    ChallengerRanking,
    build_challenger_ranking,
)


@dataclass
class WarrantSelectionContext:
    candidates: list[Ticker]
    prices: dict[str, float]
    challenger_ranking: ChallengerRanking
    roll_candidates: list[RollCandidate]
    unresolved_roll_symbols: list[str]


def build_warrant_selection_context(
    run: dict[str, Any],
    screening: SelectionResult,
    monitoring: MonitoringResult,
    *,
    blocked: bool,
    ranking_metric: str,
) -> WarrantSelectionContext:
    if blocked:
        excluded_symbols = set(monitoring.excluded_symbols)
        candidates = [
            ticker
            for ticker in screening.selected
            if ticker.symbol not in excluded_symbols
        ]
    else:
        candidates = monitoring.entry_candidates

    research = ResearchResult.model_validate(run["stages"]["research"]["result"])
    prices = {
        symbol: float(fundamentals["currentPrice"])
        for symbol, fundamentals in research.fundamentals.items()
        if fundamentals.get("currentPrice")
    }

    retained_symbols = {
        review.underlying_symbol
        for review in [*monitoring.positions_to_keep, *monitoring.positions_to_roll]
    }
    challenger_ranking = build_challenger_ranking(
        screening, candidates, retained_symbols, ranking_metric
    )

    underlying_by_symbol = {
        ticker.symbol: ticker
        for ticker in (screening.all_tickers or screening.selected)
        if ticker.isin
    }
    roll_candidates: list[RollCandidate] = []
    unresolved_roll_symbols: list[str] = []
    for review in monitoring.positions_to_roll:
        underlying = underlying_by_symbol.get(review.underlying_symbol)
        if underlying is None:
            unresolved_roll_symbols.append(review.underlying_symbol)
            continue
        roll_candidates.append(
            RollCandidate(
                underlying=underlying,
                warrant_isin=review.warrant_isin,
                warrant_wkn=review.warrant_wkn,
                spread_pct=review.spread_pct,
                leverage=review.leverage,
                delta=review.delta,
                days_to_maturity=review.days_to_maturity,
                strike=review.strike,
                maturity_date=review.maturity_date,
            )
        )

    return WarrantSelectionContext(
        candidates=candidates,
        prices=prices,
        challenger_ranking=challenger_ranking,
        roll_candidates=roll_candidates,
        unresolved_roll_symbols=unresolved_roll_symbols,
    )
