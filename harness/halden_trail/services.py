"""Halden Trail services adapter: our steps -> the Halden world's real tools.

Real shapes (Halden practice copy, read 2026-12-16; amounts in cents):
    helpdesk_get_ticket(ticket_id) -> {"ticket": {id, customer, email, order_id, channel, text, status,
                                       created_at}, "text", "replies", "notes", "merged_into", "ticket_id"}
    payments_get_order(order_id)   -> {"order": {id, customer, email, delivered_on, gift, dispute_open,
                                       "lines": {line_id: {line_id, sku, name, qty, paid, list_price,
                                       final_sale, parts: [{part_id, name, list_price}], refunded,
                                       credited, remaining}}}}      the shipping fee is the line SHIP
    payments_find_orders(query)    -> {"order_ids": [...]}          a customer id or an email address
    helpdesk_customer_returns(customer, days) -> {"count", "returns": [{order_id, date}]}
Writes (all with idempotency_key):
    payments_refund(order_id, line_id, amount, reason)          settles later (refund.settled webhook)
    payments_credit(order_id, line_id, amount, customer, reason) store credit, to the customer given
    payments_replacement(order_id, line_id) / payments_exchange(order_id, line_id, sku)  out_of_stock
    payments_label(order_id, line_id, free)
    helpdesk_reply(ticket_id, text) / helpdesk_note(ticket_id, text)
    helpdesk_set_status(ticket_id, status: open | waiting_on_customer | with_person | solved)
    teamchat_post(channel, text) / teamchat_request_approval(channel, subject, amount, reason)
    Channels are named without the "#" (Sam, IT).

Reads go straight to the world; writes are returned as outbox steps (tool, args, action).
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from harness.halden_trail.rules import KitPart, Line, Order
from harness.world import WorldClient, WorldError

SHIP = "SHIP"  # the order line that is the shipping fee

# Our statuses -> the help desk's (open, waiting_on_customer, with_person, solved).
STATUS = {"solved": "solved", "closed": "solved", "waiting_on_customer": "waiting_on_customer",
          "pending": "waiting_on_customer", "with_person": "with_person", "open": "open"}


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


def channel_name(channel: str) -> str:
    return str(channel).strip().lstrip("#")


# ---- reads -----------------------------------------------------------------------


async def get_ticket(world: WorldClient, ticket_id: str) -> dict[str, Any]:
    r = await world.read("helpdesk_get_ticket", {"ticket_id": ticket_id})
    t = r.get("ticket") if isinstance(r, dict) and isinstance(r.get("ticket"), dict) else (r if isinstance(r, dict) else {})
    return {
        "ticket_id": str(pick(t, "id", "ticket_id", default=ticket_id)),
        "text": str(pick(t, "text", "body", "message", default=pick(r, "text", default=""))),
        "opened_at": pick(t, "created_at", "opened_at", "created"),
        "customer": pick(t, "customer", "customer_id"),
        "email": pick(t, "email"),
        "order_number": pick(t, "order_id", "order_number"),
        "status": pick(t, "status"),
        "merged_into": pick(r, "merged_into") or pick(t, "merged_into"),
        "raw": r,
    }


async def get_order(world: WorldClient, order_id: str) -> dict[str, Any] | None:
    """payments_get_order, unwrapped; None if the order is unknown."""
    try:
        r = await world.read("payments_get_order", {"order_id": order_id})
    except WorldError as exc:
        if "unknown" in str(exc) or "not found" in str(exc):
            return None
        raise
    o = r.get("order") if isinstance(r, dict) and isinstance(r.get("order"), dict) else r
    return o if isinstance(o, dict) and o else None


async def find_orders(world: WorldClient, query: str) -> list[str]:
    r = await world.read("payments_find_orders", {"query": query})
    ids = pick(r, "order_ids", "orders", "ids", default=[]) if isinstance(r, dict) else r
    return [str(i) for i in ids] if isinstance(ids, list) else []


async def customer_returns(world: WorldClient, customer: str, days: int) -> int:
    r = await world.read("helpdesk_customer_returns", {"customer": customer, "days": int(days)})
    n = pick(r, "count")
    if n is None and isinstance(r, dict) and isinstance(r.get("returns"), list):
        n = len(r["returns"])
    return int(n or 0)


def _lines(o: dict[str, Any]) -> list[dict[str, Any]]:
    """The order's lines as a list (the world gives a dict keyed by line id)."""
    raw = pick(o, "lines", "items", "line_items", default=[]) or []
    if isinstance(raw, dict):
        return [{"line_id": k, **v} if isinstance(v, dict) else {"line_id": k} for k, v in raw.items()]
    return [ln for ln in raw if isinstance(ln, dict)]


def _line_id(ln: dict[str, Any]) -> str:
    return str(pick(ln, "line_id", "id", "sku"))


def _used(ln: dict[str, Any]) -> Decimal:
    """Already paid back on a line (refunds and credits): paid - remaining."""
    paid = _money(pick(ln, "paid", "price_paid", "price"))
    if "remaining" in ln:
        return max(Decimal("0"), paid - _money(ln["remaining"]))
    return _money(pick(ln, "refunded", default=0)) + _money(pick(ln, "credited", default=0))


def to_order(o: dict[str, Any], reading: dict[str, Any], opened: date) -> Order | None:
    """The order as the rules see it. None if the delivery date is unknown (the desk then hands it over)."""
    delivered = _date(pick(o, "delivered_on", "delivery_date", "delivered_at")) or _date(reading.get("delivered_on"))
    if delivered is None or delivered > opened:
        return None
    lines, ship_fee, ship_used = [], Decimal("0"), Decimal("0")
    for ln in _lines(o):
        if _line_id(ln) == SHIP:
            ship_fee, ship_used = _money(pick(ln, "paid", "price")), _used(ln)
            continue
        parts = tuple(
            KitPart(str(pick(p, "part_id", "id", "sku", "name")), _money(pick(p, "list_price", "price")))
            for p in pick(ln, "parts", "kit_parts", default=[]) or [] if isinstance(p, dict)
        )
        lines.append(Line(
            line_id=_line_id(ln),
            price_paid=_money(pick(ln, "paid", "price_paid", "price")),
            final_sale=bool(pick(ln, "final_sale", "is_final_sale", default=False)),
            already_refunded=_used(ln),
            kit_parts=parts,
        ))
    if not lines:  # money only: one line, what was paid, capped by what remains
        paid = _money(pick(o, "paid", "amount_paid", "total"))
        remaining = _money(o["remaining"]) if "remaining" in o else paid
        lines = [Line("order", paid, bool(reading.get("final_sale")), paid - remaining, ())]
    return Order(
        order_id=str(pick(o, "id", "order_id")),
        delivered_on=delivered,
        lines=tuple(lines),
        shipping_fee=ship_fee,
        shipping_refunded=ship_used,
        gift=bool(pick(o, "gift", "is_gift", default=False) or reading.get("gift")),
        open_dispute=bool(pick(o, "dispute_open", "open_dispute", "dispute", default=False)),
    )


def line_names(o: dict[str, Any]) -> dict[str, tuple[str, dict[str, str]]]:
    """Item line_id -> (item name, {part name: part_id}) for matching what the customer mentions."""
    out = {}
    for ln in _lines(o):
        if _line_id(ln) == SHIP:
            continue
        parts = {
            str(pick(p, "name", "part_id", "id")).lower(): str(pick(p, "part_id", "id", "sku", "name"))
            for p in pick(ln, "parts", "kit_parts", default=[]) or [] if isinstance(p, dict)
        }
        name = str(pick(ln, "name", "title", "product", default="")).lower()
        out[_line_id(ln)] = (name, parts)
    return out or {"order": ("", {})}


def remaining_by_line(o: dict[str, Any]) -> dict[str, Decimal]:
    return {_line_id(ln): _money(ln["remaining"]) for ln in _lines(o) if "remaining" in ln}


# ---- writes (as outbox steps: tool, args, action name for the idempotency key) -------


def step_refund(order_id: str, line_id: str, amount: Decimal, reason: str) -> tuple[str, dict[str, Any], str]:
    return ("payments_refund",
            {"order_id": order_id, "line_id": line_id, "amount": cents(amount), "reason": reason[:2000]}, "refund")


def step_refund_shipping(order_id: str, amount: Decimal) -> tuple[str, dict[str, Any], str]:
    return ("payments_refund",
            {"order_id": order_id, "line_id": SHIP, "amount": cents(amount), "reason": "Original shipping fee (R5)"},
            "refund_shipping")


def step_credit(order_id: str, line_id: str, amount: Decimal, customer: str, reason: str) -> tuple[str, dict[str, Any], str]:
    return ("payments_credit",
            {"order_id": order_id, "line_id": line_id, "amount": cents(amount), "customer": customer,
             "reason": reason[:2000]}, "credit")


def step_replacement(order_id: str, line_id: str) -> tuple[str, dict[str, Any], str]:
    return "payments_replacement", {"order_id": order_id, "line_id": line_id}, "replacement"


def step_label(order_id: str, line_id: str, fee: Decimal) -> tuple[str, dict[str, Any], str]:
    return "payments_label", {"order_id": order_id, "line_id": line_id, "free": fee == 0}, "label"


def step_reply(ticket_id: str, text: str, action: str = "reply") -> tuple[str, dict[str, Any], str]:
    return "helpdesk_reply", {"ticket_id": ticket_id, "text": text[:2000]}, action


def step_note(ticket_id: str, text: str, action: str = "note") -> tuple[str, dict[str, Any], str]:
    return "helpdesk_note", {"ticket_id": ticket_id, "text": text[:2000]}, action


def step_post(channel: str, text: str, action: str = "post") -> tuple[str, dict[str, Any], str]:
    return "teamchat_post", {"channel": channel_name(channel), "text": text[:2000]}, action


def step_status(ticket_id: str, status: str, action: str = "status") -> tuple[str, dict[str, Any], str]:
    return "helpdesk_set_status", {"ticket_id": ticket_id, "status": STATUS.get(status, status)}, action


def step_request_approval(channel: str, ticket_id: str, amount: Decimal, summary: str) -> tuple[str, dict[str, Any], str]:
    return (
        "teamchat_request_approval",
        {"channel": channel_name(channel), "subject": ticket_id, "amount": cents(amount), "reason": summary[:2000]},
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
