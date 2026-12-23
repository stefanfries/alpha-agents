"""
Comprehensive tests for monitoring enhancements (Step 2-6).

Tests cover:
- _monitoring_score() method with various snapshot states
- PositionReview field population from warrant snapshots
- decision_reason setting for SELL/ROLL/KEEP actions
- Orchestrator metadata collection and wiring
"""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader
from starlette.requests import Request
from starlette.templating import Jinja2Templates

from app.agents.monitoring import MonitoringAgent, MonitoringInput, WarrantSnapshot
from app.config import MonitoringSettings
from app.formatting import format_eur, format_percentage, register_currency_filters
from app.models.market import Position, Ticker
from app.models.signals import (
    MonitoringResult,
    PositionReview,
    SelectionResult,
    WarrantSelectionResult,
)


@pytest.fixture
def monitoring_environment():
    environment = Environment(
        loader=ChoiceLoader([
            DictLoader({
                "base.html": "{% block content %}{% endblock %}",
                "partials/action_bar.html": "",
            }),
            FileSystemLoader(Path(__file__).parents[1] / "app" / "templates"),
        ]),
        autoescape=True,
    )
    register_currency_filters(environment)
    return environment


@pytest.mark.parametrize(
    ("overrides", "day_total", "day_pct", "buy_total", "buy_pct"),
    [
        ({}, 7.91, 5.7, -3, -2.0),
        ({"pct_change_from_prev_close": -20}, -33, -18.3, -3, -2.0),
        ({"pct_change_from_prev_close": 0}, -3, -2.0, -3, -2.0),
        ({"pct_change_from_prev_close": None}, None, None, -3, -2.0),
        ({"pct_change_from_prev_close": -100}, None, None, -3, -2.0),
        ({"buy_price": None}, 7.91, 5.7, None, None),
        ({"buy_price": 8}, 7.91, 5.7, 17, 13.1),
        ({"quantity": None}, None, None, None, None),
        ({"current_price": None}, None, None, None, None),
        ({"quote_currency": None}, None, None, None, None),
        ({"quote_currency": "USD"}, None, None, None, None),
    ],
)
def test_monitoring_held_position_changes(
    monitoring_environment, overrides, day_total, day_pct, buy_total, buy_pct,
):
    result = MonitoringResult(
        positions_to_keep=[PositionReview(
            underlying_symbol="KEEP", warrant_isin="KEEP", warrant_wkn="KEEP",
            quantity=10, current_price=12, buy_price=10, quote_currency="EUR",
            pct_change_from_prev_close=10,
        ).model_copy(update=overrides)],
        positions_to_sell=[PositionReview(
            underlying_symbol="SELL", warrant_isin="SELL", warrant_wkn="SELL",
            quantity=2, current_price=8, buy_price=20, quote_currency="EUR",
            pct_change_from_prev_close=-20,
        )],
        positions_to_roll=[PositionReview(
            underlying_symbol="ROLL", warrant_isin="ROLL", warrant_wkn="ROLL",
            quantity=1, current_price=11, buy_price=10, quote_currency="EUR",
            pct_change_from_prev_close=10,
        )],
        entry_candidates=[], free_positions=0, excluded_symbols=[],
    )

    html = monitoring_environment.get_template("stages/monitoring.html").render(
        execution={"execution_id": "test"}, stage_status="awaiting_review",
        stage_result=result.model_dump(mode="json"),
    )

    held_card = html.split('Held positions &middot;', 1)[1].split('<div class="card ', 1)[0]
    for label, total, relative in [
        ("Previous close", day_total, day_pct),
        ("Since buy", buy_total, buy_pct),
    ]:
        row = held_card.split(f'<span class="text-muted">{label}:</span>', 1)[1].split("</div>", 1)[0]
        if total is None:
            assert '<span class="text-muted" title="Required EUR position data is unavailable">\u2014</span>' in row
        else:
            sign = "+" if total > 0 else ""
            amount = format_eur(abs(total))
            percentage = format_percentage(relative / 100)
            direction_color = "text-success" if total >= 0 else "text-danger"
            arrow = "⬈" if total >= 0 else "⬊"
            assert f'<span class="{direction_color}">' in row
            assert f'{sign}{amount} <span class="fw-bold" style="font-size: 1.15em; line-height: 1" aria-hidden="true">{arrow}</span> {percentage}' in row
    assert "Previous day:" not in held_card


@pytest.mark.parametrize(
    "nav_eur, cash_eur, invested_weight, portfolio_weight",
    [(1000, 400, 0.2, 0.12), (Decimal("64.38"), Decimal("-55.62"), 1.0, 120 / 64.38)],
)
def test_monitoring_tables_show_invested_and_total_portfolio_weight(
    monitoring_environment, nav_eur, cash_eur, invested_weight, portfolio_weight,
):
    result = MonitoringResult(
        positions_to_keep=[PositionReview(
            underlying_symbol="KEEP", warrant_isin="KEEP", warrant_wkn="KEEP",
            quantity=10, current_price=12, bid_price=12, buy_price=10,
            quote_currency="EUR", pct_change_from_prev_close=0,
        )],
        positions_to_sell=[], entry_candidates=[], free_positions=0, excluded_symbols=[],
        nav_eur=nav_eur, total_cash_eur=cash_eur, available_cash_eur=cash_eur,
    )

    html = monitoring_environment.get_template("stages/monitoring.html").render(
        execution={"execution_id": "test"}, stage_status="awaiting_review",
        stage_result=result.model_dump(mode="json"),
    )

    assert html.count(">Invested<br>Weight</th>") == 1
    assert html.count(">Portfolio<br>Weight</th>") == 1
    assert format_percentage(invested_weight) in html
    assert format_percentage(portfolio_weight) in html
    assert format_eur(cash_eur) in html
    assert format_percentage(float(cash_eur) / float(nav_eur)) in html


@pytest.mark.parametrize(
    "cash_eur, expected_color",
    [(Decimal("-55.62"), "text-danger"), (Decimal("-0.01"), "text-danger"),
     (Decimal("0"), "text-muted"),
     (Decimal("55.62"), "text-muted"), (None, "text-muted")],
)
def test_monitoring_free_cash_color(monitoring_environment, cash_eur, expected_color):
    result = MonitoringResult(
        positions_to_keep=[], positions_to_sell=[], entry_candidates=[],
        free_positions=0, excluded_symbols=[], nav_eur=1000, total_cash_eur=cash_eur, available_cash_eur=cash_eur,
    )

    html = monitoring_environment.get_template("stages/monitoring.html").render(
        execution={"execution_id": "test"}, stage_status="awaiting_review",
        stage_result=result.model_dump(mode="json"),
    )

    cash_card = html.split("Free cash (EUR)", 1)[0].rsplit('<div class="card ', 1)[1]
    assert "border-info" in cash_card
    if cash_eur is not None:
        assert format_eur(cash_eur) in cash_card
    percentage_row = html.split("Free cash (EUR)", 1)[1].split("</div>", 1)[0]
    percentage = format_percentage(float(cash_eur) / 1000) if cash_eur is not None else "\u2014"
    assert f'{percentage} of NAV' in percentage_row
    assert f'class="small {expected_color}"' in html


def test_monitoring_displays_total_and_available_cash_separately(monitoring_environment):
    result = MonitoringResult(
        positions_to_keep=[], positions_to_sell=[], entry_candidates=[],
        free_positions=0, excluded_symbols=[],
        total_cash_eur=Decimal("346393.83"), available_cash_eur=Decimal("303493.83"),
        unavailable_cash_eur=Decimal("42900.00"), nav_eur=Decimal("446393.83"),
    )
    html = monitoring_environment.get_template("stages/monitoring.html").render(
        execution={"execution_id": "test"}, stage_status="awaiting_review",
        stage_result=result.model_dump(mode="json"),
    )
    for value in ("346393.83", "303493.83", "42900.00", "100000.00", "446393.83"):
        assert format_eur(Decimal(value)) in html
    assert "Unavailable due to open orders" in html


def test_monitoring_warns_about_legacy_cash_valuation(monitoring_environment):
    result = MonitoringResult(
        positions_to_keep=[], positions_to_sell=[], entry_candidates=[],
        free_positions=0, excluded_symbols=[], nav_eur=Decimal("1000"),
        available_cash_eur=Decimal("900"),
    )
    html = monitoring_environment.get_template("stages/monitoring.html").render(
        execution={"execution_id": "test"}, stage_status="awaiting_review",
        stage_result=result.model_dump(mode="json"),
    )
    assert "predates total cash valuation" in html


@pytest.mark.asyncio
@pytest.mark.parametrize("ranking_metric", [None, "tq60", "tq20", "tsi"])
@pytest.mark.parametrize("has_screening", [True, False])
async def test_monitoring_universe_ranks(monkeypatch, monitoring_environment, ranking_metric, has_screening):
    from app.routes import pipeline as pipeline_module

    monkeypatch.setattr(pipeline_module.settings.screening, "ranking_metric", "tsi")
    metric_field, metric_label = {
        "tq60": ("scores", "TQ-60"), "tq20": ("tq_short", "TQ-20"), "tsi": ("tsi", "TSI"),
    }[ranking_metric or "tsi"]
    values = {"KEEP": 1.0, "SELL": 2.0, "ROLL": 2.0, "ENTRY": 4.0, "OUTSIDE": 3.0,
              "ZERO": 0.0, "NEGATIVE": -1.0, "NAN": float("nan"), "INF": float("inf")}
    screening = {
        field: {symbol: -value for symbol, value in values.items()}
        for field in ("scores", "tq_short", "tsi")
    }
    screening[metric_field] = {**values, "SKIPPED": 0.0}
    screening["policy_results"] = {symbol: {} for symbol in [*values, "MISSING"]}
    screening["selected"] = [{"symbol": "ENTRY"}]
    result = MonitoringResult(
        positions_to_keep=[PositionReview(
            underlying_symbol=symbol, warrant_isin=symbol, warrant_wkn=symbol,
            underlying_name=f"{symbol} company",
        ) for symbol in ("KEEP", "SKIPPED", "UNSCREENED", "NAN", "INF", "MISSING", "ZERO", "NEGATIVE")],
        positions_to_sell=[PositionReview(
            underlying_symbol=symbol, warrant_isin=symbol, warrant_wkn=symbol,
            underlying_name=f"{symbol} company",
        ) for symbol in ("SELL", "SKIPPED", "ROLL", "ZERO", "NEGATIVE")],
        positions_to_roll=[PositionReview(
            underlying_symbol=symbol, warrant_isin=symbol, warrant_wkn=symbol,
            underlying_name=f"{symbol} company",
        ) for symbol in ("ROLL", "SKIPPED", "SELL", "NEGATIVE", "ZERO")],
        entry_candidates=[Ticker(symbol=symbol, name=f"{symbol} company") for symbol in ("ENTRY", "OUTSIDE")],
        free_positions=1, excluded_symbols=[],
    )
    execution = {
        "execution_id": "test", "quant_system_id": "qs",
        "config_overrides": {"screening": {"ranking_metric": ranking_metric} if ranking_metric else {}},
        "stages": {
            "screening": {"result": screening if has_screening else None},
            "monitoring": {"status": "awaiting_review", "result": result.model_dump(mode="json")},
        },
    }

    class FakeExecutions:
        async def find_one(self, *_args):
            return execution

    table_fields = ("positions_to_sell", "positions_to_roll", "positions_to_keep", "entry_candidates")
    original_orders = {
        field: [position.get("underlying_symbol", position.get("symbol"))
                for position in execution["stages"]["monitoring"]["result"][field]]
        for field in table_fields
    }
    monkeypatch.setattr(pipeline_module, "executions_collection", lambda: FakeExecutions())
    monkeypatch.setattr(pipeline_module, "templates", Jinja2Templates(env=monitoring_environment))
    response = await pipeline_module.stage_review(
        Request({"type": "http", "method": "GET", "path": "/", "headers": []}), "qs", "test", "monitoring",
    )

    expected_ranks = {"ENTRY": 1, "OUTSIDE": 2, "ROLL": 3, "SELL": 3, "KEEP": 5, "ZERO": 6, "NEGATIVE": 7}
    expected = {symbol: {"rank": rank, "value": values[symbol]} for symbol, rank in expected_ranks.items()}
    assert response.context["monitoring_rank_label"] == metric_label
    assert response.context["monitoring_ranks"] == (expected if has_screening else {})
    html = response.body.decode()
    assert html.count(f'<th>Underlying name</th><th class="text-end pe-3">{metric_label} rank</th>') == 4
    column_groups = [section.split("</colgroup>", 1)[0] for section in html.split("<colgroup>")[1:]]
    assert len(column_groups) == 4
    assert len(set(column_groups)) == 1
    assert column_groups[0].count("<col ") == 21
    assert '<th colspan="18"></th>' in html
    assert '<td colspan="18"></td>' in html
    for field, body in zip(table_fields, html.split("<tbody>")[1:], strict=True):
        original_order = original_orders[field]
        expected_order = sorted(
            original_order, key=lambda symbol: expected_ranks.get(symbol, float("inf")),
        ) if has_screening and field != "entry_candidates" else original_order
        rendered_symbols = [row.split("<code>", 1)[1].split("</code>", 1)[0]
                    for row in body.split("</tbody>", 1)[0].split("<tr>")[1:]]
        assert rendered_symbols == expected_order
        assert [position.get("underlying_symbol", position.get("symbol"))
                for position in execution["stages"]["monitoring"]["result"][field]] == original_order
    for symbol in ("KEEP", "SELL", "ROLL", "ENTRY", "SKIPPED", "UNSCREENED", "NAN", "INF", "MISSING"):
        cells = html.split(f"<code>{symbol}</code>", 1)[1].split("</tr>", 1)[0].split("</td>")
        assert f"{symbol} company" in cells[1]
        assert 'class="text-end pe-3"' in cells[2]
        assert 'data-bs-toggle="tooltip" tabindex="0"' in cells[2]
        if has_screening and symbol in expected:
            assert f'title="{metric_label}: {values[symbol]:.3f}"' in cells[2]
            assert " ".join(cells[2].split()).endswith(f'> {expected_ranks[symbol]}')
        else:
            assert 'title="No valid screening metric in this execution"' in cells[2]
            assert '<span class="text-muted">\u2014</span>' in cells[2]


@pytest.mark.asyncio
async def test_monitoring_blocks_recently_sold_underlying_from_reentry():
    agent = MonitoringAgent(settings=MonitoringSettings(), max_positions=5)

    result = await agent.run(MonitoringInput(
        candidates=[Ticker(symbol="RECENT"), Ticker(symbol="AVAILABLE")],
        scores={"RECENT": 1.0, "AVAILABLE": 0.9},
        trend_signals={"RECENT": "NEW", "AVAILABLE": "NEW"},
        current_holdings=[],
        warrant_underlying_map={},
        held_since_map={},
        reentry_blocked_symbols={"RECENT"},
        max_positions=5,
    ))

    assert [ticker.symbol for ticker in result.entry_candidates] == ["AVAILABLE"]
    assert result.excluded_symbols == ["RECENT"]


class TestMonitoringScore:
    """Tests for _monitoring_score() method."""

    def test_monitoring_score_returns_none_for_none_snapshot(self):
        """Test that _monitoring_score returns None when snapshot is None."""
        settings = MonitoringSettings()
        agent = MonitoringAgent(settings=settings)
        result = agent._monitoring_score(None)
        assert result is None

    def test_monitoring_score_returns_valid_float_for_full_snapshot(self):
        """Test that _monitoring_score returns 0-1 float for complete snapshot."""
        settings = MonitoringSettings()
        agent = MonitoringAgent(settings=settings)
        snapshot = WarrantSnapshot(
            warrant_isin="TEST_ISIN",
            spread_pct=1.5,
            leverage=5.0,
            delta=0.5,
            days_to_maturity=90,
        )
        score = agent._monitoring_score(snapshot)
        assert score is not None
        assert isinstance(score, float)
        assert 0.0 <= score <= 1.0

    def test_monitoring_score_penalizes_high_spread(self):
        """Test that higher spread lowers score."""
        settings = MonitoringSettings()
        agent = MonitoringAgent(settings=settings)
        snapshot_good = WarrantSnapshot(
            warrant_isin="GOOD",
            spread_pct=1.0,  # low spread
            leverage=5.0,
            delta=0.5,
            days_to_maturity=90,
        )
        snapshot_bad = WarrantSnapshot(
            warrant_isin="BAD",
            spread_pct=4.0,  # high spread
            leverage=5.0,
            delta=0.5,
            days_to_maturity=90,
        )
        score_good = agent._monitoring_score(snapshot_good)
        score_bad = agent._monitoring_score(snapshot_bad)
        assert score_good is not None
        assert score_bad is not None
        assert score_good > score_bad, "Higher spread should result in lower score"

    def test_monitoring_score_penalizes_extreme_leverage(self):
        """Test that leverage outside 3-8x range lowers score."""
        settings = MonitoringSettings()
        agent = MonitoringAgent(settings=settings)
        snapshot_optimal = WarrantSnapshot(
            warrant_isin="OPT",
            spread_pct=1.5,
            leverage=5.5,  # middle of optimal range
            delta=0.5,
            days_to_maturity=90,
        )
        snapshot_low_lev = WarrantSnapshot(
            warrant_isin="LOW",
            spread_pct=1.5,
            leverage=2.0,  # too low
            delta=0.5,
            days_to_maturity=90,
        )
        score_opt = agent._monitoring_score(snapshot_optimal)
        score_low = agent._monitoring_score(snapshot_low_lev)
        assert score_opt is not None
        assert score_low is not None
        assert score_opt > score_low, "Leverage outside range should lower score"

    def test_monitoring_score_penalizes_short_maturity(self):
        """Test that short maturity (< 60 days) lowers score."""
        settings = MonitoringSettings()
        agent = MonitoringAgent(settings=settings)
        snapshot_good = WarrantSnapshot(
            warrant_isin="GOOD",
            spread_pct=1.5,
            leverage=5.0,
            delta=0.5,
            days_to_maturity=90,  # good maturity
        )
        snapshot_short = WarrantSnapshot(
            warrant_isin="SHORT",
            spread_pct=1.5,
            leverage=5.0,
            delta=0.5,
            days_to_maturity=30,  # short maturity
        )
        score_good = agent._monitoring_score(snapshot_good)
        score_short = agent._monitoring_score(snapshot_short)
        assert score_good is not None
        assert score_short is not None
        assert score_good > score_short, "Short maturity should lower score"

    def test_monitoring_score_penalizes_extreme_delta(self):
        """Test that delta outside 0.3-0.7 range lowers score."""
        settings = MonitoringSettings()
        agent = MonitoringAgent(settings=settings)
        snapshot_optimal = WarrantSnapshot(
            warrant_isin="OPT",
            spread_pct=1.5,
            leverage=5.0,
            delta=0.5,  # middle of optimal range
            days_to_maturity=90,
        )
        snapshot_high_delta = WarrantSnapshot(
            warrant_isin="HIGH",
            spread_pct=1.5,
            leverage=5.0,
            delta=0.9,  # too high
            days_to_maturity=90,
        )
        score_opt = agent._monitoring_score(snapshot_optimal)
        score_high = agent._monitoring_score(snapshot_high_delta)
        assert score_opt is not None
        assert score_high is not None
        assert score_opt > score_high, "Delta outside range should lower score"


class TestPositionReviewFieldPopulation:
    """Tests for populating PositionReview fields from warrant snapshots."""

    def test_position_review_has_all_new_fields(self):
        """Test that PositionReview model has all new health fields."""
        review = PositionReview(
            underlying_symbol="A",
            warrant_isin="ISIN1",
            warrant_wkn="WKN1",
        )
        assert hasattr(review, "buy_price")
        assert hasattr(review, "current_price")
        assert hasattr(review, "performance_pct")
        assert hasattr(review, "spread_pct")
        assert hasattr(review, "leverage")
        assert hasattr(review, "delta")
        assert hasattr(review, "days_to_maturity")
        assert hasattr(review, "monitoring_score")
        assert hasattr(review, "decision_reason")
        # Fields should be None by default
        assert review.buy_price is None
        assert review.current_price is None
        assert review.performance_pct is None
        assert review.spread_pct is None
        assert review.leverage is None
        assert review.delta is None
        assert review.days_to_maturity is None
        assert review.monitoring_score is None
        assert review.decision_reason is None

    def test_position_review_with_all_health_fields_set(self):
        """Test PositionReview can be created with all health fields."""
        review = PositionReview(
            underlying_symbol="A",
            warrant_isin="ISIN1",
            warrant_wkn="WKN1",
            buy_price=6.89,
            current_price=8.2,
            performance_pct=19.013,
            spread_pct=1.5,
            leverage=5.0,
            delta=0.5,
            days_to_maturity=90,
            monitoring_score=0.85,
            decision_reason="warrant healthy, trend intact",
        )
        assert review.buy_price == 6.89
        assert review.current_price == 8.2
        assert review.performance_pct == 19.013
        assert review.spread_pct == 1.5
        assert review.leverage == 5.0
        assert review.delta == 0.5
        assert review.days_to_maturity == 90
        assert review.monitoring_score == 0.85
        assert review.decision_reason == "warrant healthy, trend intact"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mapped", [True, False])
    @pytest.mark.parametrize(
        ("bid", "ask", "midprice"),
        [(8.1, 8.3, 8.2), (8.1, None, None), (None, 8.3, 8.2)],
    )
    async def test_monitoring_populates_buy_current_and_performance_fields(self, mapped, bid, ask, midprice):
        settings = MonitoringSettings()
        agent = MonitoringAgent(settings=settings, max_positions=5)

        result = await agent.run(
            MonitoringInput(
                candidates=[],
                scores={"PALO": 1.0},
                trend_signals={"PALO": "HOLD"},
                policy_results={"PALO": {}},
                underlying_names={"PALO": "Palo Alto Networks"},
                current_holdings=[
                    Position(
                        ticker=Ticker(symbol="UG7LBL", isin="DE000UG7LBL4"),
                        quantity=Decimal("17500"),
                        avg_cost=Decimal("6.89"),
                    )
                ],
                warrant_underlying_map={"DE000UG7LBL4": "PALO"} if mapped else {},
                held_since_map={"UG7LBL": date.today() - timedelta(days=20)},
                warrant_snapshots={
                    "DE000UG7LBL4": WarrantSnapshot(
                        warrant_isin="DE000UG7LBL4",
                        bid=bid,
                        ask=ask,
                        bid_ask_midprice=midprice,
                        prev_close=7.5,
                        spread_pct=1.2,
                    )
                },
                max_positions=5,
            )
        )

        assert len(result.positions_to_keep) == 1
        review = result.positions_to_keep[0]
        assert review.buy_price == pytest.approx(6.89)
        if bid is None:
            assert review.current_price is None
            assert review.pct_change_from_prev_close is None
            assert review.performance_pct is None
        else:
            assert review.current_price == pytest.approx(bid)
            assert review.pct_change_from_prev_close == pytest.approx((bid - 7.5) / 7.5 * 100.0)
            assert review.performance_pct == pytest.approx((bid - 6.89) / 6.89 * 100.0)


class TestDecisionReason:
    """Tests for decision_reason field being set correctly."""

    def test_monitoring_result_has_decision_reason_field(self):
        """Test that PositionReview has decision_reason field in MonitoringResult."""
        review = PositionReview(
            underlying_symbol="A",
            warrant_isin="ISIN1",
            warrant_wkn="WKN1",
            decision_reason="test reason",
        )
        result = MonitoringResult(
            positions_to_sell=[review],
            positions_to_keep=[],
            positions_to_roll=[],
            entry_candidates=[],
            free_positions=5,
            excluded_symbols=[],
        )
        assert result.positions_to_sell[0].decision_reason == "test reason"


class TestTrendStatusTooltipDetails:
    """Tests for detailed trend tooltip text in monitoring results."""

    @pytest.mark.asyncio
    async def test_break_trend_status_detail_includes_all_reasons(self):
        settings = MonitoringSettings()
        agent = MonitoringAgent(settings=settings)

        holding = Position(
            ticker=Ticker(symbol="AXONWKN", isin="AXONISIN"),
            quantity=Decimal("1"),
            avg_cost=Decimal("0"),
        )

        result = await agent.run(
            MonitoringInput(
                candidates=[],
                scores={"AXON": 1.0},
                trend_signals={"AXON": "BREAK"},
                policy_results={
                    "AXON": {
                        "supertrend_bearish": True,
                        "ema20_falling": True,
                        "adx_below": True,
                    }
                },
                underlying_names={"AXON": "AXON Enterprise"},
                current_holdings=[holding],
                warrant_underlying_map={"AXONISIN": "AXON", "AXONWKN": "AXON"},
                held_since_map={"AXONWKN": date.today() - timedelta(days=30)},
                warrant_snapshots={},
                max_positions=15,
            )
        )

        assert len(result.positions_to_sell) == 1
        review = result.positions_to_sell[0]
        assert review.trend_status == "trend degraded: SuperTrend bearish (+2)"
        assert review.trend_status_detail is not None
        assert "SuperTrend bearish" in review.trend_status_detail
        assert "EMA20 falling" in review.trend_status_detail
        assert "ADX below threshold" in review.trend_status_detail

    @pytest.mark.asyncio
    @pytest.mark.parametrize("has_break_event", [True, False])
    async def test_recent_break_uses_event_conditions_in_rendered_tooltip(
        self, monitoring_environment, has_break_event,
    ):
        agent = MonitoringAgent(settings=MonitoringSettings())
        result = await agent.run(MonitoringInput(
            candidates=[],
            scores={},
            trend_signals={"AXON": "BREAK"},
            last_break_age_bars={"AXON": 2},
            policy_results={"AXON": {
                "tsi_falling": not has_break_event, "adx_below": has_break_event,
            }},
            break_policy_results={"AXON": {
                "tsi_falling": True, "adx_below": False, "price_below_ema50": True,
            }} if has_break_event else {},
            enabled_break_rules={
                "tsi_falling": True, "adx_below": True, "price_below_ema50": False,
            },
            current_holdings=[Position(
                ticker=Ticker(symbol="WKN", isin="ISIN"),
                quantity=Decimal("1"), avg_cost=Decimal("0"),
            )],
            warrant_underlying_map={"ISIN": "AXON"},
            held_since_map={},
        ))

        review = result.positions_to_sell[0]
        assert review.trend_status == "trend degraded: TSI falling"
        detail = "trend degraded:\n- TSI falling"
        if not has_break_event:
            detail += "\nLatest screening conditions; BREAK-event details were not saved."
        assert review.trend_status_detail == detail
        html = monitoring_environment.get_template("stages/monitoring.html").render(
            execution={"execution_id": "test"}, stage_status="awaiting_review",
            stage_result=result.model_dump(mode="json"),
        )
        assert f'title="{detail}"' in html
        assert "BREAK reasons unavailable" not in html
        assert "ADX below threshold" not in html
        assert "Price below EMA50" not in html

    @pytest.mark.asyncio
    async def test_old_break_without_event_conditions_uses_latest_selected_conditions(self):
        agent = MonitoringAgent(settings=MonitoringSettings())
        result = await agent.run(MonitoringInput(
            candidates=[], scores={}, trend_signals={"AXON": "BREAK"},
            last_break_age_bars={"AXON": 2},
            policy_results={"AXON": {"tsi_falling": True, "adx_below": True}},
            enabled_break_rules={"tsi_falling": True, "adx_below": False},
            current_holdings=[Position(
                ticker=Ticker(symbol="WKN", isin="ISIN"),
                quantity=Decimal("1"), avg_cost=Decimal("0"),
            )],
            warrant_underlying_map={"ISIN": "AXON"}, held_since_map={},
        ))
        assert result.positions_to_sell[0].trend_status == "trend degraded: TSI falling"
        assert result.positions_to_sell[0].trend_status_detail == (
            "trend degraded:\n- TSI falling"
            "\nLatest screening conditions; BREAK-event details were not saved."
        )


class TestOrchestrationMetadataFields:
    """Tests for metadata fields on MonitoringResult and WarrantSelectionResult."""

    def test_monitoring_result_has_metadata_fields(self):
        """Test that MonitoringResult has metadata fields."""
        result = MonitoringResult(
            positions_to_sell=[],
            positions_to_keep=[],
            positions_to_roll=[],
            entry_candidates=[],
            free_positions=5,
            excluded_symbols=[],
            keep_existing_isins=["ISIN1"],
            roll_underlyings=["A"],
            roll_keep_underlyings=["B"],
        )
        assert result.keep_existing_isins == ["ISIN1"]
        assert result.roll_underlyings == ["A"]
        assert result.roll_keep_underlyings == ["B"]

    def test_monitoring_result_metadata_fields_default_to_empty(self):
        """Test that metadata fields default to empty lists."""
        result = MonitoringResult(
            positions_to_sell=[],
            positions_to_keep=[],
            positions_to_roll=[],
            entry_candidates=[],
            free_positions=5,
            excluded_symbols=[],
        )
        assert result.keep_existing_isins == []
        assert result.roll_underlyings == []
        assert result.roll_keep_underlyings == []

    def test_warrant_selection_result_has_metadata_fields(self):
        """Test that WarrantSelectionResult has metadata fields."""
        result = WarrantSelectionResult(
            selected=[],
            top3={},
            analyzed_count={},
            skipped=[],
            skipped_reasons={"A": "no candidates"},
            sell_existing_isins=["ISIN1"],
            roll_underlyings=["A"],
            roll_sell_underlyings=["B"],
        )
        assert result.sell_existing_isins == ["ISIN1"]
        assert result.roll_underlyings == ["A"]
        assert result.roll_sell_underlyings == ["B"]
        assert result.skipped_reasons == {"A": "no candidates"}

    def test_warrant_selection_result_metadata_fields_default_to_empty(self):
        """Test that WarrantSelectionResult metadata fields default to empty lists."""
        result = WarrantSelectionResult(
            selected=[],
            top3={},
            analyzed_count={},
            skipped=[],
        )
        assert result.sell_existing_isins == []
        assert result.roll_underlyings == []
        assert result.roll_sell_underlyings == []
        assert result.skipped_reasons == {}


@pytest.mark.asyncio
async def test_position_review_captures_snapshot_data(monkeypatch):
    """Test that monitoring agent populates PositionReview with snapshot data."""
    from app.orchestrator import Pipeline

    pipeline = Pipeline()

    async def fake_fetch_holdings(_run: dict):
        return [
            Position(
                ticker=Ticker(symbol="WKN1", isin="ISIN1"),
                quantity=Decimal("1"),
                avg_cost=Decimal("0"),
            )
        ]

    async def fake_warrant_underlying_map(_run: dict, _current_holdings=None):
        return {"ISIN1": "A"}

    async def fake_held_since(_run: dict):
        return {"WKN1": date.today() - timedelta(days=30)}

    async def fake_snapshots(isins: list[str]):
        return {
            "ISIN1": WarrantSnapshot(
                warrant_isin="ISIN1",
                spread_pct=1.8,
                leverage=5.5,
                delta=0.5,
                days_to_maturity=100,
                bid=2.0,
                currency="EUR",
                timestamp_utc=datetime(2026, 10, 2, 20, tzinfo=timezone.utc),
            )
        }

    monkeypatch.setattr(pipeline, "_fetch_holdings", fake_fetch_holdings)
    monkeypatch.setattr(pipeline, "_fetch_warrant_underlying_map", fake_warrant_underlying_map)
    monkeypatch.setattr(pipeline, "_fetch_held_since", fake_held_since)
    monkeypatch.setattr(pipeline, "_fetch_warrant_snapshots", fake_snapshots)

    screening = SelectionResult(
        selected=[Ticker(symbol="A")],
        scores={"A": 1.0},
        rationale={},
        trend_signals={"A": "HOLD"},
    )
    run = {
        "stages": {"screening": {"result": screening.model_dump(mode="json")}},
        "config_overrides": {"portfolio": {"max_positions": 5}},
    }

    result = await pipeline._run_monitoring(run)

    # Should be in keep since trend is HOLD and warrant is not degraded
    assert len(result.positions_to_keep) > 0
    position = result.positions_to_keep[0]

    # Verify snapshot data was copied to PositionReview
    assert position.spread_pct == 1.8
    assert position.leverage == 5.5
    assert position.delta == 0.5
    assert position.days_to_maturity == 100
    assert position.quantity == Decimal("1")
    assert position.bid_price == 2.0
    assert position.quote_currency == "EUR"
    assert position.quote_timestamp_utc == datetime(2026, 10, 2, 20, tzinfo=timezone.utc)
    assert position.monitoring_score is not None
    assert position.monitoring_score > 0.0
    assert position.decision_reason == "warrant healthy, trend intact"


@pytest.mark.asyncio
async def test_decision_reason_set_on_sell(monkeypatch):
    """BREAK signal alone triggers immediate SELL without confirmation."""
    from app.orchestrator import Pipeline

    pipeline = Pipeline()

    async def fake_fetch_holdings(_run: dict):
        return [
            Position(
                ticker=Ticker(symbol="WKN1", isin="ISIN1"),
                quantity=Decimal("1"),
                avg_cost=Decimal("0"),
            )
        ]

    async def fake_warrant_underlying_map(_run: dict, _current_holdings=None):
        return {"ISIN1": "A"}

    async def fake_held_since(_run: dict):
        return {"WKN1": date.today() - timedelta(days=180)}

    async def fake_snapshots(isins: list[str]):
        return {
            "ISIN1": WarrantSnapshot(
                warrant_isin="ISIN1",
                spread_pct=1.5,
                leverage=5.0,
                delta=0.5,
                days_to_maturity=100,
            )
        }

    monkeypatch.setattr(pipeline, "_fetch_holdings", fake_fetch_holdings)
    monkeypatch.setattr(pipeline, "_fetch_warrant_underlying_map", fake_warrant_underlying_map)
    monkeypatch.setattr(pipeline, "_fetch_held_since", fake_held_since)
    monkeypatch.setattr(pipeline, "_fetch_warrant_snapshots", fake_snapshots)

    screening = SelectionResult(
        selected=[Ticker(symbol="A")],
        scores={"A": 1.0},
        rationale={},
        trend_signals={"A": "BREAK"},
    )
    run = {
        "stages": {"screening": {"result": screening.model_dump(mode="json")}},
        "config_overrides": {"portfolio": {"max_positions": 5}},
    }

    result = await pipeline._run_monitoring(run)

    assert len(result.positions_to_sell) == 1
    assert result.positions_to_sell[0].decision_reason == "trend break"


@pytest.mark.asyncio
async def test_orchestrator_collects_keep_existing_metadata(monkeypatch):
    """Monitoring metadata should expose roll underlyings without replacement resolution."""
    from app.orchestrator import Pipeline

    pipeline = Pipeline()

    async def fake_fetch_holdings(_run: dict):
        return [
            Position(
                ticker=Ticker(symbol="WKN1", isin="ISIN_A"),
                quantity=Decimal("1"),
                avg_cost=Decimal("0"),
            )
        ]

    async def fake_warrant_underlying_map(_run: dict, _current_holdings=None):
        return {"ISIN_A": "A"}

    async def fake_held_since(_run: dict):
        return {"WKN1": date.today() - timedelta(days=30)}

    async def fake_snapshots(isins: list[str]):
        return {
            "ISIN_A": WarrantSnapshot(
                warrant_isin="ISIN_A",
                spread_pct=3.5,  # degraded
                leverage=5.0,
                delta=0.5,
                days_to_maturity=100,
            )
        }

    monkeypatch.setattr(pipeline, "_fetch_holdings", fake_fetch_holdings)
    monkeypatch.setattr(pipeline, "_fetch_warrant_underlying_map", fake_warrant_underlying_map)
    monkeypatch.setattr(pipeline, "_fetch_held_since", fake_held_since)
    monkeypatch.setattr(pipeline, "_fetch_warrant_snapshots", fake_snapshots)

    screening = SelectionResult(
        selected=[Ticker(symbol="A")],
        scores={"A": 1.0},
        rationale={},
        trend_signals={"A": "HOLD"},
    )
    run = {
        "stages": {"screening": {"result": screening.model_dump(mode="json")}},
        "config_overrides": {"portfolio": {"max_positions": 5}},
    }

    result = await pipeline._run_monitoring(run)

    # Monitoring is classification-only: roll symbols are exposed, keep/replacement metadata is empty.
    assert result.keep_existing_isins == []
    assert "A" in result.roll_underlyings
    assert result.roll_keep_underlyings == []


@pytest.mark.asyncio
async def test_missing_trend_signal_key_does_not_sell():
    """If symbol is absent from trend_signals, monitoring must not sell."""
    agent = MonitoringAgent(settings=MonitoringSettings(), max_positions=5)
    position = Position(
        ticker=Ticker(symbol="WKN1", isin="ISIN1"),
        quantity=Decimal("1"),
        avg_cost=Decimal("0"),
    )
    result = await agent.run(
        MonitoringInput(
            candidates=[],
            scores={},
            trend_signals={},
            underlying_names={"ASML": "ASML Holding N.V."},
            current_holdings=[position],
            warrant_underlying_map={"ISIN1": "ASML"},
            held_since_map={},
            warrant_snapshots={},
            max_positions=5,
        )
    )

    assert len(result.positions_to_sell) == 0
    assert len(result.positions_to_keep) == 1
    assert result.positions_to_keep[0].decision_reason == "no signal"


@pytest.mark.asyncio
async def test_run_monitoring_normalizes_dotted_symbol_to_screening_symbol(monkeypatch):
    from app.orchestrator import Pipeline

    pipeline = Pipeline()

    async def fake_fetch_holdings(_run: dict):
        return [
            Position(
                ticker=Ticker(symbol="WKN1", isin="ISIN1"),
                quantity=Decimal("1"),
                avg_cost=Decimal("0"),
            )
        ]

    async def fake_warrant_underlying_map(_run: dict, _current_holdings=None):
        return {"ISIN1": "ASML.AS"}

    async def fake_held_since(_run: dict):
        return {"WKN1": date.today() - timedelta(days=30)}

    async def fake_snapshots(_isins: list[str]):
        return {}

    async def fake_names_from_universe(**_kwargs):
        return {}

    monkeypatch.setattr(pipeline, "_fetch_holdings", fake_fetch_holdings)
    monkeypatch.setattr(pipeline, "_fetch_warrant_underlying_map", fake_warrant_underlying_map)
    monkeypatch.setattr(pipeline, "_fetch_held_since", fake_held_since)
    monkeypatch.setattr(pipeline, "_fetch_warrant_snapshots", fake_snapshots)
    monkeypatch.setattr(pipeline, "_resolve_underlying_names_from_universe", fake_names_from_universe)

    screening = SelectionResult(
        selected=[Ticker(symbol="ASML")],
        scores={"ASML": 1.0},
        rationale={},
        trend_signals={"ASML": "HOLD"},
    )
    run = {
        "stages": {"screening": {"result": screening.model_dump(mode="json")}},
        "config_overrides": {"portfolio": {"max_positions": 5}},
    }

    result = await pipeline._run_monitoring(run)
    assert len(result.positions_to_sell) == 0
    assert len(result.positions_to_keep) == 1
    assert result.positions_to_keep[0].underlying_symbol == "ASML"
    assert result.positions_to_keep[0].decision_reason == "warrant healthy, trend intact"


# ---------------------------------------------------------------------------
# New tests: immediate BREAK sell + degradation reason rendering
# ---------------------------------------------------------------------------

class TestImmediateBreakSell:
    """BREAK signal triggers immediate SELL without any confirmation step."""

    @pytest.mark.asyncio
    async def test_break_sells_immediately(self):
        agent = MonitoringAgent(settings=MonitoringSettings(), max_positions=5)
        result = await agent.run(
            MonitoringInput(
                candidates=[],
                scores={},
                trend_signals={"ASML": "BREAK"},
                current_holdings=[
                    Position(
                        ticker=Ticker(symbol="WKN1", isin="ISIN1"),
                        quantity=Decimal("1"),
                        avg_cost=Decimal("0"),
                    )
                ],
                warrant_underlying_map={"ISIN1": "ASML"},
                held_since_map={},
                max_positions=5,
            )
        )
        assert len(result.positions_to_sell) == 1
        assert len(result.positions_to_keep) == 0
        assert result.positions_to_sell[0].decision_reason == "trend break"

    @pytest.mark.asyncio
    async def test_hold_does_not_sell(self):
        agent = MonitoringAgent(settings=MonitoringSettings(), max_positions=5)
        result = await agent.run(
            MonitoringInput(
                candidates=[],
                scores={},
                trend_signals={"ASML": "HOLD"},
                current_holdings=[
                    Position(
                        ticker=Ticker(symbol="WKN1", isin="ISIN1"),
                        quantity=Decimal("1"),
                        avg_cost=Decimal("0"),
                    )
                ],
                warrant_underlying_map={"ISIN1": "ASML"},
                held_since_map={},
                max_positions=5,
            )
        )
        assert len(result.positions_to_sell) == 0
        assert len(result.positions_to_keep) == 1

    @pytest.mark.asyncio
    async def test_none_signal_does_not_sell(self):
        """Aged-out BREAK (None) must NOT trigger a sell in the new design."""
        agent = MonitoringAgent(settings=MonitoringSettings(), max_positions=5)
        result = await agent.run(
            MonitoringInput(
                candidates=[],
                scores={},
                trend_signals={"ASML": None},
                current_holdings=[
                    Position(
                        ticker=Ticker(symbol="WKN1", isin="ISIN1"),
                        quantity=Decimal("1"),
                        avg_cost=Decimal("0"),
                    )
                ],
                warrant_underlying_map={"ISIN1": "ASML"},
                held_since_map={},
                max_positions=5,
            )
        )
        assert len(result.positions_to_sell) == 0
        assert len(result.positions_to_keep) == 1

    @pytest.mark.asyncio
    async def test_aged_out_break_with_known_age_sells(self):
        """None signal WITH a known last_break_age means the state already settled
        OUT — this is an aged-out BREAK, not a healthy trend, so it must sell."""
        agent = MonitoringAgent(settings=MonitoringSettings(), max_positions=5)
        result = await agent.run(
            MonitoringInput(
                candidates=[],
                scores={},
                trend_signals={"ASML": None},
                last_break_age_bars={"ASML": 8},
                current_holdings=[
                    Position(
                        ticker=Ticker(symbol="WKN1", isin="ISIN1"),
                        quantity=Decimal("1"),
                        avg_cost=Decimal("0"),
                    )
                ],
                warrant_underlying_map={"ISIN1": "ASML"},
                held_since_map={},
                max_positions=5,
            )
        )
        assert len(result.positions_to_sell) == 1
        assert len(result.positions_to_keep) == 0
        assert result.positions_to_sell[0].decision_reason == "trend break"


class TestTrendStatus:
    """Unit tests for _trend_status and _break_reasons."""

    def test_intact_for_hold(self):
        assert MonitoringAgent._trend_status(
            has_trend_signal=True, trend_signal="HOLD", break_reasons=[]
        ) == "trend intact"

    def test_intact_for_new(self):
        assert MonitoringAgent._trend_status(
            has_trend_signal=True, trend_signal="NEW", break_reasons=[]
        ) == "trend intact"

    def test_intact_for_none_with_signal(self):
        assert MonitoringAgent._trend_status(
            has_trend_signal=True, trend_signal=None, break_reasons=[]
        ) == "trend intact"

    def test_no_screening_signal_when_absent(self):
        assert MonitoringAgent._trend_status(
            has_trend_signal=False, trend_signal=None, break_reasons=[]
        ) == "no screening signal"

    def test_degraded_single_reason(self):
        status = MonitoringAgent._trend_status(
            has_trend_signal=True,
            trend_signal="BREAK",
            break_reasons=["SuperTrend bearish"],
        )
        assert status == "trend degraded: SuperTrend bearish"

    def test_degraded_multiple_reasons(self):
        status = MonitoringAgent._trend_status(
            has_trend_signal=True,
            trend_signal="BREAK",
            break_reasons=["Price below EMA50", "SuperTrend bearish", "EMA20 falling"],
        )
        assert status == "trend degraded: Price below EMA50 (+2)"

    def test_degraded_no_reasons_fallback(self):
        status = MonitoringAgent._trend_status(
            has_trend_signal=True, trend_signal="BREAK", break_reasons=[]
        )
        assert status == "trend degraded"

    def test_break_reasons_priority_order(self):
        """Price below EMA50 must rank first per plan §B priority."""
        policy = {
            "supertrend_bearish": True,
            "ema20_falling": True,
            "adx_falling": True,
            "adx_below": True,
            "price_below_ema50": True,
        }
        reasons = MonitoringAgent._break_reasons(policy)
        assert reasons[0] == "Price below EMA50"
        assert len(reasons) == 5

    def test_break_reasons_filters_false(self):
        policy = {
            "supertrend_bearish": True,
            "ema20_falling": False,
            "price_below_ema50": False,
        }
        reasons = MonitoringAgent._break_reasons(policy)
        assert reasons == ["SuperTrend bearish"]

    def test_break_reasons_excludes_unselected_rules(self):
        """Rules not selected as BREAK criteria must not appear as reasons."""
        policy = {"adx_falling": True, "adx_below": True}
        enabled = {"adx_falling": False, "adx_below": True}
        assert MonitoringAgent._break_reasons(policy, enabled) == ["ADX below threshold"]

    def test_every_enabled_break_rule_has_a_reason(self):
        from app.policies.trend_detection import TrendDetectionPolicyConfig

        rules = TrendDetectionPolicyConfig().exit_enabled_rules()
        for key in rules:
            assert MonitoringAgent._break_reasons({key: True}, {key: True})
            assert not MonitoringAgent._break_reasons({key: True}, {key: False})
            assert not MonitoringAgent._break_reasons({key: False}, {key: True})

    def test_break_reasons_from_policy_results_wired_to_trend_status(self):
        """End-to-end: policy_results → break_reasons → trend_status string."""
        policy = {"price_below_ema50": True, "adx_below": True}
        reasons = MonitoringAgent._break_reasons(policy)
        status = MonitoringAgent._trend_status(
            has_trend_signal=True, trend_signal="BREAK", break_reasons=reasons
        )
        assert status == "trend degraded: Price below EMA50 (+1)"
