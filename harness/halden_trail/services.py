"""Halden Trail services adapter: our steps -> the world's tool names and arguments.

Tool names come from the brief; argument names and response fields are
GUESSES until the contract check shows the real shapes (GAPS G8). They all
live in this file, so fixing them touches nothing else. Reads go straight
to the world; writes are returned as outbox steps (tool, args, action),
so the desk can save the whole plan before sending anything.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from harness.halden_trail.rules import KitPart, Line, Order
from harness.world import WorldClient


def pick(d: Any, *keys: str, default: Any = None) -> Any:
    """First present key (shapes are not confirmed yet)."""
    if isinstance(d, dict):
        for k in keys:
            if k in d and d[k] is not None:
                return d[k]
    return default


def _unwrap(result: Any, *keys: str) -> Any:
    """Some tools may wrap their answer, e.g. {"order": {...}}."""
    if isinstance(result, dict):
        for k in keys + ("result",):
            if isinstance(result.get(k), (dict, list)):
                return result[k]
    return result


def _dec(value: Any) -> Decimal:
    return Decimal(str(value if value not in (None, "") else "0"))


def _date(value: Any) -> date:
    s = str(value)
    return datetime.fromisoformat(s.replace("Z", "+00:00")).date() if "T" in s else date.fromisoformat(s[:10])


# ---- reads -----------------------------------------------------------------------


async def get_ticket(world: WorldClient, ticket_id: str) -> dict[str, Any]:
    t = _unwrap(await world.read("helpdesk_get_ticket", {"ticket_id": ticket_id}), "ticket")
    return {
        "ticket_id": str(pick(t, "ticket_id", "id", default=ticket_id)),
        "text": "\n".join(str(x) for x in (pick(t, "subject"), pick(t, "body", "message", "text", "description")) if x),
        "opened_at": pick(t, "created_at", "opened_at", "created"),
        "email": pick(t, "customer_email", "email", "requester_email"),
        "order_number": pick(t, "order_id", "order_number"),
        "raw": t,
    }


async def get_order(world: WorldClient, order_id: str) -> dict[str, Any] | None:
    from harness.world import WorldError

    try:
        o = _unwrap(await world.read("payments_get_order", {"order_id": order_id}), "order")
    except WorldError:
        return None  # not found
    return o if isinstance(o, dict) and o else None


async def find_orders(world: WorldClient, email: str) -> list[dict[str, Any]]:
    found = _unwrap(await world.read("payments_find_orders", {"email": email}), "orders")
    return found if isinstance(found, list) else []


async def customer_returns(world: WorldClient, email: str, days: int) -> int:
    r = await world.read("helpdesk_customer_returns", {"email": email, "days": days})
    r = _unwrap(r, "returns")
    if isinstance(r, list):
        return len(r)
    return int(pick(r, "count", "returns", default=r if isinstance(r, int) else 0))


def to_order(o: dict[str, Any]) -> Order:
    lines = []
    for ln in pick(o, "lines", "items", "line_items", default=[]):
        parts = tuple(
            KitPart(str(pick(p, "part_id", "id", "sku", "name")), _dec(pick(p, "list_price", "price")))
            for p in pick(ln, "kit_parts", "parts", default=[]) or []
        )
        lines.append(Line(
            line_id=str(pick(ln, "line_id", "id", "sku")),
            price_paid=_dec(pick(ln, "price_paid", "paid", "price")),
            final_sale=bool(pick(ln, "final_sale", "is_final_sale", default=False)),
            already_refunded=_dec(pick(ln, "already_refunded", "refunded", "amount_refunded", default=0)),
            kit_parts=parts,
        ))
    return Order(
        order_id=str(pick(o, "order_id", "id", "number")),
        delivered_on=_date(pick(o, "delivered_on", "delivery_date", "delivered_at")),
        lines=tuple(lines),
        shipping_fee=_dec(pick(o, "shipping_fee", "shipping", default=0)),
        shipping_refunded=_dec(pick(o, "shipping_refunded", default=0)),
        gift=bool(pick(o, "gift", "is_gift", default=False)),
        open_dispute=bool(pick(o, "open_dispute", "dispute_open", "dispute", default=False)),
    )


def line_names(o: dict[str, Any]) -> dict[str, tuple[str, dict[str, str]]]:
    """line_id -> (item name, {part name: part_id}) for matching what the customer mentions."""
    out = {}
    for ln in pick(o, "lines", "items", "line_items", default=[]):
        parts = {
            str(pick(p, "name", "part_id", "id")).lower(): str(pick(p, "part_id", "id", "sku", "name"))
            for p in pick(ln, "kit_parts", "parts", default=[]) or []
        }
        out[str(pick(ln, "line_id", "id", "sku"))] = (str(pick(ln, "name", "title", "product", default="")).lower(), parts)
    return out


# ---- writes (as outbox steps: tool, args, action name for the idempotency key) -------


def step_refund(order_id: str, line_id: str, amount: Decimal) -> tuple[str, dict[str, Any], str]:
    return "payments_refund", {"order_id": order_id, "line_id": line_id, "amount": float(amount)}, "refund"


def step_refund_shipping(order_id: str, amount: Decimal) -> tuple[str, dict[str, Any], str]:
    return "payments_refund", {"order_id": order_id, "line_id": "shipping", "amount": float(amount)}, "refund_shipping"


def step_credit(order_id: str, line_id: str | None, amount: Decimal) -> tuple[str, dict[str, Any], str]:
    return "payments_credit", {"order_id": order_id, "line_id": line_id, "amount": float(amount)}, "credit"


def step_exchange(order_id: str, line_id: str) -> tuple[str, dict[str, Any], str]:
    return "payments_exchange", {"order_id": order_id, "line_id": line_id}, "exchange"


def step_replacement(order_id: str, line_id: str) -> tuple[str, dict[str, Any], str]:
    return "payments_replacement", {"order_id": order_id, "line_id": line_id}, "replacement"


def step_label(order_id: str, fee: Decimal) -> tuple[str, dict[str, Any], str]:
    return "payments_label", {"order_id": order_id, "free": fee == 0, "fee": float(fee)}, "label"


def step_reply(ticket_id: str, body: str, action: str = "reply") -> tuple[str, dict[str, Any], str]:
    return "helpdesk_reply", {"ticket_id": ticket_id, "body": body}, action


def step_note(ticket_id: str, body: str, action: str = "note") -> tuple[str, dict[str, Any], str]:
    return "helpdesk_note", {"ticket_id": ticket_id, "body": body}, action


def step_status(ticket_id: str, status: str, action: str = "status") -> tuple[str, dict[str, Any], str]:
    return "helpdesk_set_status", {"ticket_id": ticket_id, "status": status}, action


def step_request_approval(channel: str, ticket_id: str, amount: Decimal, summary: str) -> tuple[str, dict[str, Any], str]:
    return (
        "teamchat_request_approval",
        {"channel": channel, "ticket_id": ticket_id, "amount": float(amount), "summary": summary},
        "approval_request",
    )


def approval_id_of(result: Any) -> str | None:
    v = pick(_unwrap(result, "approval"), "approval_id", "id")
    return str(v) if v is not None else None


def out_of_stock(result_or_error: Any) -> bool:
    text = str(result_or_error).lower()
    return "out of stock" in text or "out_of_stock" in text or pick(result_or_error, "in_stock", default=True) is False
