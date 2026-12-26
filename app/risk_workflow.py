from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.agents.risk import RiskAgent
from app.config import settings
from app.models.signals import PortfolioProposal, RiskAssessment
from app.order_sync import order_sync_matches_run
from app.pipeline_policies import portfolio_max_positions

if TYPE_CHECKING:
    from app.orchestrator import Pipeline


async def run_risk(pipeline: Pipeline, run: dict[str, Any]) -> RiskAssessment:
    proposal = PortfolioProposal.model_validate(run["stages"]["portfolio"]["result"])
    snapshot = proposal.account_snapshot
    if snapshot and snapshot.source == "real":
        state, error = await pipeline._read_order_sync(run)
        if not order_sync_matches_run(state, snapshot.order_sync_run_id):
            snapshot.valuation_errors.append(
                error or "Broker order sync changed; restart Monitoring"
            )
    risk_overrides = run.get("config_overrides", {}).get("risk", {})
    risk_config = settings.risk.model_dump() | risk_overrides
    return await RiskAgent(
        max_position_multiple=risk_config["max_position_multiple"],
        max_sector_weight=risk_config["max_sector_weight"],
        max_positions=portfolio_max_positions(run),
        quote_max_age_hours=settings.portfolio.quote_max_age_hours,
    ).run(proposal)
