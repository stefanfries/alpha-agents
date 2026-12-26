from datetime import datetime
from decimal import Decimal, InvalidOperation
import re
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.models.market import Position


class OrderSyncUnavailable(ValueError):
    """The latest recorded broker sync cannot establish a usable order book."""


class ActiveOrder(BaseModel):
    order_id: str
    status: Literal["PENDING", "OPEN", "PARTIALLY_EXECUTED", "WAITING"]
    side: Literal["BUY", "SELL"]
    isin: str | None = None
    wkn: str | None = None
    requested_quantity: Decimal
    executed_quantity: Decimal
    open_quantity: Decimal
    quantity_unit: str
    underlying_isin: str | None = None


class OrderSyncState(BaseModel):
    account_name: str
    depot_id: str
    run_id: str
    status: Literal["complete", "partial"]
    started_at: datetime
    completed_at: datetime
    order_book_started_at: datetime
    order_book_completed_at: datetime
    fill_status: str
    fill_attempt_status: str | None = None
    fill_started_at: datetime | None = None
    fill_completed_at: datetime | None = None
    orders: list[ActiveOrder] = Field(default_factory=list)


def order_sync_matches_run(
    state: OrderSyncState | None,
    expected_run_id: object | None,
) -> bool:
    return (
        state is not None
        and expected_run_id is not None
        and state.run_id == expected_run_id
    )


async def _latest(collection: Any, query: dict[str, Any]) -> dict[str, Any]:
    records = await collection.find(query).sort(
        [("sync_started_at", -1), ("_id", -1)]
    ).limit(2).to_list(length=2)
    if not records:
        raise OrderSyncUnavailable("A required sync attempt is missing")
    if not isinstance(records[0].get("sync_started_at"), datetime):
        raise OrderSyncUnavailable("A sync attempt has no valid start time")
    if len(records) > 1 and records[0]["sync_started_at"] == records[1].get("sync_started_at"):
        raise OrderSyncUnavailable("Latest sync attempts have ambiguous start times")
    return records[0]


def _overall(record: dict[str, Any]) -> list[str]:
    status, error = record.get("status"), record.get("error_code")
    if (status, error) not in {("complete", None), ("partial", "order_fill_incomplete")}:
        raise OrderSyncUnavailable("The latest account sync is not complete or usable for active orders")
    if record.get("_id") is None or not isinstance(record.get("sync_completed_at"), datetime):
        raise OrderSyncUnavailable("The latest account sync has invalid metadata")
    depots = record.get("depot_ids")
    if (
        not isinstance(depots, list)
        or any(not isinstance(item, str) or not item.strip() for item in depots)
        or len(depots) != len(set(depots))
    ):
        raise OrderSyncUnavailable("The latest account sync has an invalid depot list")
    return depots


def _active_orders(record: dict[str, Any], run_id: Any) -> list[ActiveOrder]:
    if (
        record.get("_id") is None
        or record.get("run_id") != run_id
        or record.get("status") != "complete"
        or not isinstance(record.get("sync_completed_at"), datetime)
        or record.get("error_code") is not None
        or not isinstance(record.get("orders"), list)
    ):
        raise OrderSyncUnavailable("The latest active order snapshot is incomplete or from another run")
    result: list[ActiveOrder] = []
    seen: set[str] = set()
    for order in record["orders"]:
        if not isinstance(order, dict):
            raise OrderSyncUnavailable("An active order is invalid")
        order_id, status, side = order.get("order_id"), order.get("status"), order.get("side")
        isin, wkn = order.get("isin"), order.get("wkn")
        if (
            not isinstance(order_id, str) or not order_id.strip() or order_id in seen
            or status not in {"PENDING", "OPEN", "PARTIALLY_EXECUTED", "WAITING"}
            or side not in {"BUY", "SELL"}
            or any(v is not None and not isinstance(v, str) for v in (isin, wkn))
            or not any(isinstance(v, str) and v.strip() for v in (isin, wkn))
        ):
            raise OrderSyncUnavailable("An active order has invalid identity, side or status")
        amounts: list[Decimal] = []
        units: list[str] = []
        for field in ("requested_quantity", "executed_quantity", "open_quantity"):
            amount = order.get(field)
            if not isinstance(amount, dict) or not isinstance(amount.get("value"), str):
                raise OrderSyncUnavailable("An active order has a missing quantity")
            unit = amount.get("unit")
            if not isinstance(unit, str) or not unit.strip():
                raise OrderSyncUnavailable("An active order has a missing quantity unit")
            try:
                value = Decimal(amount["value"])
            except InvalidOperation as exc:
                raise OrderSyncUnavailable("An active order has an invalid quantity") from exc
            if not value.is_finite() or value < 0:
                raise OrderSyncUnavailable("An active order has an invalid quantity")
            amounts.append(value)
            units.append(unit)
        if (
            len(set(units)) != 1 or amounts[0] <= 0 or amounts[1] + amounts[2] > amounts[0]
            or (status in {"OPEN", "PARTIALLY_EXECUTED"} and amounts[2] <= 0)
            or (status == "OPEN" and amounts[1] != 0)
            or (status == "PARTIALLY_EXECUTED" and amounts[1] <= 0)
        ):
            raise OrderSyncUnavailable("An active order has inconsistent quantities")
        seen.add(order_id)
        result.append(ActiveOrder(
            order_id=order_id, status=status, side=side, isin=isin, wkn=wkn,
            requested_quantity=amounts[0], executed_quantity=amounts[1],
            open_quantity=amounts[2], quantity_unit=units[0],
        ))
    return result


async def read_order_sync(db: Any, account_name: str, depot_id: str) -> OrderSyncState:
    """Read the documented latest-attempt contract from a primary, read-only database."""
    account_query = {"account_name": account_name}
    overall = await _latest(db["account_sync_attempts"], account_query)
    depots = _overall(overall)
    if depot_id not in depots:
        raise OrderSyncUnavailable("The linked depot is absent from the latest account sync")

    books: dict[str, dict[str, Any]] = {}
    fills: dict[str, dict[str, Any]] = {}
    selected_orders: list[ActiveOrder] = []
    fill_usable = overall["status"] == "complete"
    for current in depots:
        query = {"account_name": account_name, "depot_id": current}
        book = await _latest(db["depot_order_snapshots"], query)
        orders = _active_orders(book, overall["_id"])
        books[current] = book
        if current == depot_id:
            selected_orders = orders

        try:
            fill = await _latest(db["depot_order_fill_syncs"], query)
        except OrderSyncUnavailable:
            fill_usable = False
            continue
        fills[current] = fill
        counts = fill.get("counts")
        valid_counts = (
            isinstance(counts, dict)
            and all(type(counts.get(k)) is int and counts[k] >= 0
                    for k in ("discovered", "inserted", "updated", "unchanged", "failed"))
            and counts["failed"] == 0
        )
        if (
            not fill_usable or fill.get("status") != "complete"
            or fill.get("_id") is None or fill.get("run_id") != overall["_id"] or not valid_counts
            or fill.get("error_code") is not None
            or not isinstance(fill.get("sync_completed_at"), datetime)
        ):
            fill_usable = False
            continue
        rows = await db["depot_orders"].find({
            **query, "sync_attempt_id": fill["_id"],
        }).to_list(length=None)
        if len(rows) != counts["discovered"] or any(
            row.get("execution_details_complete") is not True for row in rows
        ):
            fill_usable = False

    latest = await _latest(db["account_sync_attempts"], account_query)
    if latest != overall or _overall(latest) != depots:
        raise OrderSyncUnavailable("Account sync changed while reading")
    for current in depots:
        query = {"account_name": account_name, "depot_id": current}
        latest_book = await _latest(db["depot_order_snapshots"], query)
        if latest_book != books[current]:
            raise OrderSyncUnavailable("Active order snapshot changed while reading")
        _active_orders(latest_book, overall["_id"])
        if current in fills:
            latest_fill = await _latest(db["depot_order_fill_syncs"], query)
            if latest_fill != fills[current]:
                raise OrderSyncUnavailable("Fill sync changed while reading")

    book = books[depot_id]
    fill = fills.get(depot_id) or {}
    return OrderSyncState(
        account_name=account_name, depot_id=depot_id, run_id=str(overall["_id"]),
        status=overall["status"], started_at=overall["sync_started_at"],
        completed_at=overall["sync_completed_at"], order_book_started_at=book["sync_started_at"],
        order_book_completed_at=book["sync_completed_at"],
        fill_status="complete" if fill_usable and len(fills) == len(depots) else "unavailable",
        fill_attempt_status=fill.get("status"),
        fill_started_at=fill.get("sync_started_at"),
        fill_completed_at=fill.get("sync_completed_at"),
        orders=selected_orders,
    )


async def resolve_order_underlyings(state: OrderSyncState, finhub: Any) -> OrderSyncState:
    resolved: dict[str, tuple[str, str, str | None]] = {}
    orders: list[ActiveOrder] = []
    for order in state.orders:
        identifier = order.isin or order.wkn
        if not identifier:
            raise OrderSyncUnavailable("An active order has no instrument identifier")
        if identifier not in resolved:
            instrument = await finhub.get_instrument(identifier)
            if not isinstance(instrument, dict) or instrument.get("asset_class") != "Warrant":
                raise OrderSyncUnavailable(f"Active order {order.order_id} is not a verified warrant")
            isin, wkn = instrument.get("isin"), instrument.get("wkn")
            if (
                not isinstance(isin, str) or not isin
                or (order.isin and order.isin != isin)
                or (order.wkn and order.wkn != wkn)
            ):
                raise OrderSyncUnavailable(f"Cannot verify the instrument for active order {order.order_id}")
            details = instrument.get("details")
            link = details.get("underlying_link") if isinstance(details, dict) else None
            match = re.search(r"([A-Z]{2}[A-Z0-9]{10})$", link) if isinstance(link, str) else None
            if match is None:
                raise OrderSyncUnavailable(f"Cannot resolve the underlying for active order {order.order_id}")
            resolved[identifier] = (isin, match.group(1), wkn)
        isin, underlying_isin, wkn = resolved[identifier]
        if (order.isin and order.isin != isin) or (order.wkn and order.wkn != wkn):
            raise OrderSyncUnavailable(f"Conflicting identifiers for active order {order.order_id}")
        orders.append(order.model_copy(update={
            "isin": isin, "wkn": wkn, "underlying_isin": underlying_isin,
        }))
    return state.model_copy(update={"orders": orders})


def pending_buy_isins(state: OrderSyncState, holdings: list[Position]) -> set[str]:
    held_isins = {position.ticker.isin for position in holdings if position.ticker.isin}
    held_wkns = {position.ticker.symbol for position in holdings if not position.ticker.isin}
    return {
        order.isin for order in state.orders
        if order.side == "BUY" and order.isin
        and order.isin not in held_isins and (not order.wkn or order.wkn not in held_wkns)
    }
