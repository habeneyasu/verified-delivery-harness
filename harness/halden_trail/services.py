"""Halden Trail services adapter: our steps -> the world's real tools (seen in the contract check, task 6).

Real shapes (factory-contract-check world, 2026-12-16):
    helpdesk_get_ticket(ticket_id) -> {"ticket": {id, customer, order_id, channel, kind, text, status},
                                       "text", "replies", "merged_into"}
    payments_get(order_id)          -> {order_id, paid, refunded, credited, remaining}   minor units (cents)
    helpdesk_search(query)          -> {"ticket_ids": [...]}   (an order id or a customer id)
    payments_refund / payments_issue_credit (order_id, amount: int cents, reason, idempotency_key)
    teamchat_request_approval(channel, subject, amount: int cents, reason, idempotency_key)
    helpdesk_reply(ticket_id, text, ...) / helpdesk_set_status(ticket_id, status: open|pending|solved|closed, ...)
    teamchat_post(channel, text, ...)

Not every world has every tool: there is no exchange, replacement, label or internal-note tool in the
contract-check world. The desk skips a step whose tool the run does not offer (see Desk._available).
An order with no item list (payments_get gives only money) becomes one line priced at what was paid,
with the delivery date, final sale and gift read from the customer's message.

Reads go straight to the world; writes are returned as outbox steps (tool, args, action).
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from harness.halden_trail.rules import KitPart, Line, Order
from harness.world import WorldClient, WorldError

# Our statuses -> the help desk's (open, pending, solved, closed). A hand-off uses the mold's handoff_status.
STATUS = {"solved": "solved", "waiting_on_customer": "pending", "pending": "pending", "open": "open", "closed": "closed"}


def pick(d: Any, *keys: str, default: Any = None) -> Any:
    """First present, non-empty key."""
    if isinstance(d, dict):
        for k in keys:
            if k in d and d[k] not in (None, ""):
                return d[k]
    return default


def cents(amount: Decimal) -> int:
    return int((Decimal(amount) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _money(value: Any) -> Decimal:
    """World money is in minor units (ints); a string or float with a point is taken as dollars."""
    if value in (None, ""):
        return Decimal("0")
    if isinstance(value, int) or (isinstance(value, str) and value.strip().lstrip("-").isdigit()):
        return (Decimal(int(value)) / 100).quantize(Decimal("0.01"))
    return Decimal(str(value)).quantize(Decimal("0.01"))


def _date(value: Any) -> date | None:
    if not value:
        return None
    s = str(value)
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date() if "T" in s else date.fromisoformat(s[:10])
    except ValueError:
        return None


# ---- reads -----------------------------------------------------------------------


async def get_ticket(world: WorldClient, ticket_id: str) -> dict[str, Any]:
    r = await world.read("helpdesk_get_ticket", {"ticket_id": ticket_id})
    t = r.get("ticket") if isinstance(r, dict) and isinstance(r.get("ticket"), dict) else (r if isinstance(r, dict) else {})
    return {
        "ticket_id": str(pick(t, "id", "ticket_id", default=ticket_id)),
        "text": str(pick(t, "text", "body", "message", default=pick(r, "text", default=""))),
        "opened_at": pick(t, "created_at", "opened_at", "created"),
        "customer": pick(t, "customer", "customer_id", "email"),
        "order_number": pick(t, "order_id", "order_number"),
        "status": pick(t, "status"),
        "merged_into": pick(r, "merged_into") or pick(t, "merged_into"),
        "raw": r,
    }


async def get_order(world: WorldClient, order_id: str) -> dict[str, Any] | None:
    """payments_get; None if the order is unknown."""
    try:
        o = await world.read("payments_get", {"order_id": order_id})
    except WorldError as exc:
        if "unknown" in str(exc) or "not found" in str(exc):
            return None
        raise
    return o if isinstance(o, dict) and o else None


async def tickets_for(world: WorldClient, query: str) -> list[str]:
    r = await world.read("helpdesk_search", {"query": query})
    ids = pick(r, "ticket_ids", "tickets", "ids", default=[]) if isinstance(r, dict) else r
    return [str(i) for i in ids] if isinstance(ids, list) else []


def to_order(o: dict[str, Any], reading: dict[str, Any], opened: date) -> Order | None:
    """The order as the rules see it. None if the delivery date is unknown (the desk then hands it over)."""
    paid = _money(pick(o, "paid", "amount_paid", "total"))
    remaining = _money(o["remaining"]) if "remaining" in o else paid - _money(pick(o, "refunded", default=0))
    delivered = _date(pick(o, "delivered_on", "delivery_date", "delivered_at")) or _date(reading.get("delivered_on"))
    if delivered is None or delivered > opened:
        return None
    lines = []
    for ln in pick(o, "lines", "items", "line_items", default=[]) or []:  # a richer world may list items
        parts = tuple(
            KitPart(str(pick(p, "part_id", "id", "sku", "name")), _money(pick(p, "list_price", "price")))
            for p in pick(ln, "kit_parts", "parts", default=[]) or []
        )
        lines.append(Line(
            line_id=str(pick(ln, "line_id", "id", "sku")),
            price_paid=_money(pick(ln, "price_paid", "paid", "price")),
            final_sale=bool(pick(ln, "final_sale", "is_final_sale", default=False)),
            already_refunded=_money(pick(ln, "already_refunded", "refunded", default=0)),
            kit_parts=parts,
        ))
    if not lines:  # money only: one line, what was paid, capped by what remains
        lines = [Line("order", paid, bool(reading.get("final_sale")), paid - remaining, ())]
    return Order(
        order_id=str(pick(o, "order_id", "id")),
        delivered_on=delivered,
        lines=tuple(lines),
        shipping_fee=_money(pick(o, "shipping_fee", "shipping", default=0)),
        shipping_refunded=_money(pick(o, "shipping_refunded", default=0)),
        gift=bool(pick(o, "gift", "is_gift", default=False) or reading.get("gift")),
        open_dispute=bool(pick(o, "open_dispute", "dispute_open", "dispute", default=False)),
    )


def line_names(o: dict[str, Any]) -> dict[str, tuple[str, dict[str, str]]]:
    """line_id -> (item name, {part name: part_id}) for matching what the customer mentions."""
    out = {}
    for ln in pick(o, "lines", "items", "line_items", default=[]) or []:
        parts = {
            str(pick(p, "name", "part_id", "id")).lower(): str(pick(p, "part_id", "id", "sku", "name"))
            for p in pick(ln, "kit_parts", "parts", default=[]) or []
        }
        out[str(pick(ln, "line_id", "id", "sku"))] = (str(pick(ln, "name", "title", "product", default="")).lower(), parts)
    return out or {"order": ("", {})}


# ---- writes (as outbox steps: tool, args, action name for the idempotency key) -------


def step_refund(order_id: str, line_id: str, amount: Decimal, reason: str) -> tuple[str, dict[str, Any], str]:
    return "payments_refund", {"order_id": order_id, "amount": cents(amount), "reason": reason}, "refund"


def step_refund_shipping(order_id: str, amount: Decimal) -> tuple[str, dict[str, Any], str]:
    return ("payments_refund", {"order_id": order_id, "amount": cents(amount), "reason": "Return shipping (R5)"},
            "refund_shipping")


def step_credit(order_id: str, line_id: str | None, amount: Decimal, reason: str) -> tuple[str, dict[str, Any], str]:
    return "payments_issue_credit", {"order_id": order_id, "amount": cents(amount), "reason": reason}, "credit"


def step_exchange(order_id: str, line_id: str) -> tuple[str, dict[str, Any], str]:
    return "payments_exchange", {"order_id": order_id, "line_id": line_id}, "exchange"  # only if the world has it


def step_replacement(order_id: str, line_id: str) -> tuple[str, dict[str, Any], str]:
    return "payments_replacement", {"order_id": order_id, "line_id": line_id}, "replacement"  # only if it exists


def step_label(order_id: str, fee: Decimal) -> tuple[str, dict[str, Any], str]:
    return "payments_label", {"order_id": order_id, "fee": cents(fee)}, "label"  # only if it exists


def step_reply(ticket_id: str, text: str, action: str = "reply") -> tuple[str, dict[str, Any], str]:
    return "helpdesk_reply", {"ticket_id": ticket_id, "text": text[:2000]}, action


def step_post(channel: str, text: str, action: str = "post") -> tuple[str, dict[str, Any], str]:
    return "teamchat_post", {"channel": channel, "text": text[:2000]}, action


def step_status(ticket_id: str, status: str, action: str = "status") -> tuple[str, dict[str, Any], str]:
    return "helpdesk_set_status", {"ticket_id": ticket_id, "status": STATUS.get(status, status)}, action


def step_request_approval(channel: str, ticket_id: str, amount: Decimal, summary: str) -> tuple[str, dict[str, Any], str]:
    return (
        "teamchat_request_approval",
        {"channel": channel, "subject": ticket_id, "amount": cents(amount), "reason": summary[:2000]},
        "approval_request",
    )


def approval_id_of(result: Any) -> str | None:
    v = pick(result, "approval_id", "id") if isinstance(result, dict) else None
    if v is None and isinstance(result, dict) and isinstance(result.get("approval"), dict):
        v = pick(result["approval"], "approval_id", "id")
    return str(v) if v is not None else None


def out_of_stock(result_or_error: Any) -> bool:
    text = str(result_or_error).lower()
    return "out of stock" in text or "out_of_stock" in text or (
        isinstance(result_or_error, dict) and result_or_error.get("in_stock") is False)
