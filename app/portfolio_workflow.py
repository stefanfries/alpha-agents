from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.agents.portfolio import PortfolioConstructionAgent
from app.config import settings
from app.models.signals import PortfolioProposal, WarrantSelectionResult
from app.order_sync import OrderSyncState
from app.pipeline_policies import portfolio_max_positions
from app.portfolio_context import build_portfolio_context
from app.portfolio_order_safety import (
    apply_portfolio_proposal_safeguards,
    prepare_portfolio_order_safety,
)

if TYPE_CHECKING:
    from app.orchestrator import Pipeline


async def run_portfolio(
    pipeline: Pipeline,
    run: dict[str, Any],
) -> PortfolioProposal:
    warrant_result = WarrantSelectionResult.model_validate(
        run["stages"]["warrant_selection"]["result"]
    )
    portfolio_context = build_portfolio_context(run, warrant_result)
    selection = portfolio_context.selection
    current_holdings = await pipeline._fetch_holdings(run)
    account_snapshot = await pipeline._fetch_portfolio_account_snapshot(
        run,
        current_holdings,
        portfolio_context.sectors_by_underlying_isin,
        portfolio_context.underlying_isins_by_symbol,
        portfolio_context.underlying_names_by_symbol,
    )
    order_state: OrderSyncState | None = None
    order_error: str | None = None
    if account_snapshot.source == "real":
        order_state, order_error = await pipeline._read_order_sync(run)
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
        max_positions=portfolio_max_positions(run),
        slippage_bps=portfolio_overrides.get(
            "slippage_bps",
            settings.portfolio.slippage_bps,
        ),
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
