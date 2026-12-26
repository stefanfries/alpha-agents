import logging
from typing import Any

from app.config import settings
from app.models.signals import MarketGate, SelectionResult

logger = logging.getLogger(__name__)


def screening_market_gate(run: dict[str, Any], screening: SelectionResult) -> MarketGate:
    if screening.market_gate is not None:
        return screening.market_gate
    overrides = run.get("config_overrides", {}).get("screening", {})
    config = settings.screening.model_copy(update=overrides)
    enabled = config.market_gate_supertrend or config.market_gate_red_regime
    if enabled:
        logger.warning(
            "Market gate not evaluated; blocking entries until Research and Screening are rerun"
        )
    return MarketGate(
        status="blocked" if enabled else "disabled",
        reasons=["Market gate not evaluated; restart Research"] if enabled else [],
    )


def portfolio_max_positions(run: dict[str, Any]) -> int:
    portfolio_config = run.get("config_overrides", {}).get("portfolio", {})
    raw = portfolio_config.get("max_positions")
    if raw is None:
        return settings.portfolio.max_positions
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return settings.portfolio.max_positions
    return value if value > 0 else settings.portfolio.max_positions
