from app.models.market import Ticker
from app.models.signals import (
    MonitoringResult,
    PositionReview,
    ResearchResult,
    SelectionResult,
)
from app.warrant_selection_context import build_warrant_selection_context


def test_build_warrant_selection_context_prepares_candidates_prices_and_rolls():
    screening = SelectionResult(
        selected=[
            Ticker(symbol="A", isin="UNDERLYING-A"),
            Ticker(symbol="B", isin="UNDERLYING-B"),
        ],
        all_tickers=[
            Ticker(symbol="A", isin="UNDERLYING-A"),
            Ticker(symbol="ROLL", isin="UNDERLYING-ROLL"),
        ],
        scores={},
        policy_results={},
        rationale={},
    )
    monitoring = MonitoringResult(
        positions_to_sell=[],
        positions_to_keep=[],
        positions_to_roll=[
            PositionReview(
                underlying_symbol="ROLL",
                warrant_isin="ROLL-WARRANT",
                warrant_wkn="ROLL-WKN",
                spread_pct=0.8,
                leverage=4.0,
            ),
            PositionReview(
                underlying_symbol="MISSING",
                warrant_isin="MISSING-WARRANT",
                warrant_wkn="MISSING-WKN",
            ),
        ],
        entry_candidates=[Ticker(symbol="A"), Ticker(symbol="B")],
        free_positions=0,
        excluded_symbols=["B"],
    )
    run = {
        "stages": {
            "research": {
                "result": ResearchResult(
                    tickers=[],
                    bars={},
                    fundamentals={
                        "A": {"currentPrice": 25.0},
                        "B": {"currentPrice": 0.0},
                    },
                ).model_dump(mode="json")
            }
        }
    }

    context = build_warrant_selection_context(
        run,
        screening,
        monitoring,
        blocked=True,
        ranking_metric="tq60",
    )

    assert [ticker.symbol for ticker in context.candidates] == ["A"]
    assert context.prices == {"A": 25.0}
    assert context.roll_candidates[0].underlying.symbol == "ROLL"
    assert context.roll_candidates[0].warrant_isin == "ROLL-WARRANT"
    assert context.unresolved_roll_symbols == ["MISSING"]
