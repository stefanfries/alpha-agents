from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable

from app.accounting import sum_latest_cash_balances_eur
from app.agents.monitoring import WarrantSnapshot
from app.config import settings
from app.db import (
    finance_db,
    quant_systems_collection,
    virtual_depot_snapshots_collection,
    virtual_depots_collection,
)
from app.models.market import Position
from app.models.signals import PortfolioAccountSnapshot
from app.portfolio_valuation import build_portfolio_account_snapshot


async def fetch_portfolio_account_snapshot(
    run: dict,
    holdings: list[Position],
    sectors_by_underlying_isin: dict[str, str],
    underlying_isins_by_symbol: dict[str, str],
    underlying_names_by_symbol: dict[str, str] | None = None,
    *,
    underlying_map: dict[str, str] | None = None,
    warrant_quotes: dict[str, WarrantSnapshot] | None = None,
    fetch_underlying_map: Callable[[dict, list[Position]], Awaitable[dict[str, str]]],
    fetch_warrant_snapshots: Callable[
        [list[str]], Awaitable[dict[str, WarrantSnapshot]]
    ],
) -> PortfolioAccountSnapshot:
    qs_id = run.get("quant_system_id")
    qs = (
        await quant_systems_collection().find_one({"quant_system_id": qs_id})
        if qs_id
        else None
    )
    depot_id = qs.get("depot_id") if qs else None
    source = (qs or {}).get("depot_type", "virtual")
    errors: list[str] = []
    cash_eur: Decimal | None = None
    total_cash_eur: Decimal | None = None

    if not depot_id:
        errors.append("No depot is linked to this Quant System")
    elif source == "real":
        depot_snapshot = await finance_db()["depot_snapshots"].find_one(
            {"depot_id": depot_id}, sort=[("recorded_at", -1)]
        )
        if depot_snapshot:
            account_name = depot_snapshot.get("account_name")
            if account_name:
                balance_records = (
                    await finance_db()["account_balances"]
                    .find(
                        {"account_name": account_name},
                        {
                            "account_type": 1,
                            "balance": 1,
                            "available_cash_amount": 1,
                            "recorded_at": 1,
                            "_id": 0,
                        },
                    )
                    .sort("recorded_at", -1)
                    .to_list(length=None)
                )
                cash_eur, cash_errors = sum_latest_cash_balances_eur(
                    balance_records,
                    use_available_cash_for_verrechnungskonto=True,
                )
                errors.extend(cash_errors)
                total_cash_eur, total_cash_errors = sum_latest_cash_balances_eur(
                    balance_records
                )
                errors.extend(total_cash_errors)
        else:
            errors.append("No real-depot snapshot is available")
        if cash_eur is None:
            errors.append("Current EUR cash balance is unavailable")
        if total_cash_eur is None:
            errors.append("Total EUR cash balance is unavailable")
    else:
        depot_snapshot = (
            await virtual_depot_snapshots_collection().find_one(
                {"depot_id": depot_id}, sort=[("recorded_at", -1)]
            )
            if depot_id
            else None
        )
        if depot_snapshot and depot_snapshot.get("current_cash") is not None:
            cash_eur = parse_eur_amount(depot_snapshot["current_cash"], assume_eur=True)
        elif depot_id:
            virtual_depot = await virtual_depots_collection().find_one(
                {"depot_id": depot_id}
            )
            starting_capital = (virtual_depot or {}).get("starting_capital")
            if starting_capital is not None:
                cash_eur = parse_eur_amount(starting_capital, assume_eur=True)
        if cash_eur is None:
            errors.append("Current virtual-depot EUR cash is unavailable")
        total_cash_eur = cash_eur

    if underlying_map is None:
        underlying_map = await fetch_underlying_map(run, holdings)
    if warrant_quotes is None:
        warrant_quotes = await fetch_warrant_snapshots(
            [position.ticker.isin for position in holdings if position.ticker.isin]
        )
    return build_portfolio_account_snapshot(
        source=source,
        cash_eur=cash_eur,
        total_cash_eur=total_cash_eur,
        holdings=holdings,
        underlying_map=underlying_map,
        warrant_quotes=warrant_quotes,
        sectors_by_underlying_isin=sectors_by_underlying_isin,
        underlying_isins_by_symbol=underlying_isins_by_symbol,
        underlying_names_by_symbol=underlying_names_by_symbol,
        errors=errors,
        now=datetime.now(timezone.utc),
        quote_max_age_hours=settings.portfolio.quote_max_age_hours,
    )


def parse_eur_amount(value: Any, *, assume_eur: bool = False) -> Decimal | None:
    amount = value
    if isinstance(value, dict):
        unit = value.get("unit")
        if unit and unit.upper() != "EUR":
            return None
        amount = value.get("value")
    elif not assume_eur:
        return None
    if amount in (None, ""):
        return None
    try:
        parsed = Decimal(str(amount))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() else None
