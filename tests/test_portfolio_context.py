from app.models.market import Ticker
from app.models.signals import (
    MonitoringResult,
    PositionReview,
    RollReplacement,
    SelectedWarrant,
    WarrantSelectionResult,
)
from app.portfolio_context import build_portfolio_context


def test_build_portfolio_context_collects_selection_research_and_monitoring_data():
    selected = SelectedWarrant(
        underlying=Ticker(symbol="A", isin="UNDERLYING-A", name="Alpha"),
        warrant_isin="WARRANT-A",
        warrant_wkn="WKN-A",
        ask=1.25,
        score=0.9,
        rationale="selected entry",
        issuer_action=True,
    )
    replacement = SelectedWarrant(
        underlying=Ticker(symbol="B", isin="UNDERLYING-B", name="Beta"),
        warrant_isin="WARRANT-B",
        warrant_wkn="WKN-B",
        ask=2.5,
        score=0.8,
        rationale="roll replacement",
    )
    warrant_result = WarrantSelectionResult(
        selected=[selected],
        skipped=[],
        roll_selected=[replacement],
        roll_incumbents={
            "B": RollReplacement(warrant_isin="OLD-WARRANT", warrant_wkn="OLD")
        },
    )
    monitoring = MonitoringResult(
        positions_to_sell=[],
        positions_to_keep=[
            PositionReview(
                underlying_symbol="KEPT",
                warrant_isin="KEPT-WARRANT",
                warrant_wkn="KEPT",
            )
        ],
        entry_candidates=[],
        free_positions=1,
        excluded_symbols=[],
    )
    run = {
        "stages": {
            "research": {
                "result": {
                    "tickers": [
                        {"symbol": "A", "isin": "UNDERLYING-A", "name": "Alpha"},
                        {"symbol": "B", "isin": "UNDERLYING-B", "name": "Beta"},
                    ],
                    "fundamentals": {
                        "A": {"sector": "Technology"},
                        "B": {"sector": "Healthcare"},
                    },
                }
            },
            "monitoring": {"result": monitoring.model_dump(mode="json")},
        }
    }

    context = build_portfolio_context(run, warrant_result)

    assert context.selection.selected == [
        Ticker(symbol="WKN-A", isin="WARRANT-A", name="Alpha")
    ]
    assert context.selection.scores == {"WKN-A": 0.9}
    assert context.roll_incumbent_isins == {"B": "OLD-WARRANT"}
    assert context.underlying_isins_by_symbol == {
        "A": "UNDERLYING-A",
        "B": "UNDERLYING-B",
    }
    assert context.underlying_names_by_symbol == {"A": "Alpha", "B": "Beta"}
    assert context.sectors_by_underlying_isin == {
        "UNDERLYING-A": "Technology",
        "UNDERLYING-B": "Healthcare",
    }
    assert context.kept_warrant_isins == {"KEPT-WARRANT"}
    assert context.planned_metadata_by_isin == {
        "WARRANT-A": {
            "underlying_isin": "UNDERLYING-A",
            "underlying_symbol": "A",
            "ask": 1.25,
            "reason": "selected entry",
            "sector": "Technology",
            "issuer_action": True,
            "issuer_no_fee_action": False,
        },
        "WARRANT-B": {
            "underlying_isin": "UNDERLYING-B",
            "underlying_symbol": "B",
            "ask": 2.5,
            "reason": "roll replacement",
            "sector": "Healthcare",
            "issuer_action": False,
            "issuer_no_fee_action": False,
        },
    }
