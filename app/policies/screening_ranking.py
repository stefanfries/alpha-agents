from dataclasses import dataclass
from math import isfinite
from typing import TypedDict

from app.models.market import Ticker
from app.models.signals import SelectionResult


class ScreeningRank(TypedDict):
    rank: int
    value: float


@dataclass(frozen=True)
class ChallengerRanking:
    symbols: list[str]
    benchmark_symbol: str | None
    benchmark_rank: int | None
    unranked_incumbents: list[str]


def build_screening_ranks(
    screening: SelectionResult, ranking_metric: str,
) -> dict[str, ScreeningRank]:
    metric_values = {
        "tq60": screening.scores,
        "tq20": screening.tq_short,
        "tsi": screening.tsi,
    }[ranking_metric]
    ranked_symbols = sorted(
        (symbol for symbol in screening.policy_results
         if symbol in metric_values and isfinite(metric_values[symbol])),
        key=lambda symbol: (-metric_values[symbol], symbol),
    )
    ranks: dict[str, ScreeningRank] = {}
    rank = 0
    previous_value = None
    for index, symbol in enumerate(ranked_symbols, start=1):
        value = metric_values[symbol]
        if value != previous_value:
            rank = index
        ranks[symbol] = {"rank": rank, "value": value}
        previous_value = value
    return ranks


def build_challenger_ranking(
    screening: SelectionResult,
    candidates: list[Ticker],
    retained_symbols: set[str],
    ranking_metric: str,
) -> ChallengerRanking:
    ranks = build_screening_ranks(screening, ranking_metric)
    unranked_incumbents = sorted(retained_symbols - ranks.keys())
    benchmark_symbol = max(
        retained_symbols & ranks.keys(),
        key=lambda symbol: (ranks[symbol]["rank"], symbol),
        default=None,
    )
    benchmark_rank = (
        ranks[benchmark_symbol]["rank"] if benchmark_symbol is not None else None
    )
    screened_symbols = {ticker.symbol for ticker in screening.selected}
    challenger_symbols = [
        ticker.symbol
        for ticker in candidates
        if ticker.symbol in screened_symbols
        and ticker.symbol in ranks
        and benchmark_rank is not None
        and ranks[ticker.symbol]["rank"] < benchmark_rank
    ]
    return ChallengerRanking(
        symbols=challenger_symbols,
        benchmark_symbol=benchmark_symbol,
        benchmark_rank=benchmark_rank,
        unranked_incumbents=unranked_incumbents,
    )
