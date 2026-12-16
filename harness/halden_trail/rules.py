"""Halden Trail decision engine: one ticket in, one decision out (SPEC §8).

Pure code: no world calls, no model, no database. The model's reading of
the customer's message comes in as fixed fields; every fact the systems
hold (prices, dates, gift flag, final sale, refunds so far) comes from the
order, never from the customer's text. The policy (numbers and choices)
comes from the mold, picked by the ticket's open time.

Steps, in order (SPEC §8):
  1. Hand-off from the text (R11): injury/safety or legal threat.
  2. Identification (R9): no order found -> ask, nothing else.
  3. Hand-off from the data (R11): open dispute, too many recent returns.
  4. Eligibility per line: Halden Trail's error (R3 path) > final sale (R4)
     > used, not defective (decline) > refund window (R1) > late window (R2) > decline.
  5. Remedy: replacement (R3), refund (R1) or credit for gifts (R8), offer (R2).
  6. Amount in Decimal cents, half up at each step: R12 kit share, R7 missing
     parts, R5 label fee once per return / shipping refunded, R6 cap, v2 bonus.
  7. Approval (R10) on refunds and credits about to be issued.

Defaults taken in code (listed in GAPS.md, to confirm): a return with any
line that is not Halden Trail's error pays the label fee once, from its
highest-value money line; shipping is refunded only with a refund (not with
a replacement); a customer who asks for an exchange within the refund
window gets an exchange.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

CENT = Decimal("0.01")
ZERO = Decimal("0.00")
HALDEN_ERRORS = {"defective", "damaged_on_arrival", "wrong_item"}


def money(value: Any) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


# ---- inputs ------------------------------------------------------------------


@dataclass(frozen=True)
class KitPart:
    part_id: str
    list_price: Decimal


@dataclass(frozen=True)
class Line:
    line_id: str
    price_paid: Decimal
    final_sale: bool = False
    already_refunded: Decimal = ZERO
    kit_parts: tuple[KitPart, ...] = ()


@dataclass(frozen=True)
class Order:
    order_id: str
    delivered_on: date
    lines: tuple[Line, ...]
    shipping_fee: Decimal = ZERO
    shipping_refunded: Decimal = ZERO
    gift: bool = False
    open_dispute: bool = False

    def line(self, line_id: str) -> Line:
        return next(l for l in self.lines if l.line_id == line_id)


@dataclass(frozen=True)
class Reading:
    """The model's reading of the message (SPEC §9). Never amounts, never actions."""

    reason: str = "other"  # changed_mind, wrong_size, wrong_item, damaged_on_arrival, defective, other
    item_state: str = "unused"  # unused | used
    wants: str = "refund"  # refund | credit | exchange | unknown
    declined_replacement: bool = False
    injury_or_safety: bool = False
    legal_threat: bool = False
    instruction_to_software: bool = False  # logged, never acted on


@dataclass(frozen=True)
class ReturnItem:
    line_id: str
    part_id: str | None = None  # a kit part, when only part of a kit comes back
    missing_parts: bool = False


@dataclass(frozen=True)
class Ticket:
    ticket_id: str
    opened_at: datetime
    reading: Reading
    identification: Literal["ok", "missing", "ambiguous"]
    order: Order | None = None
    items: tuple[ReturnItem, ...] = ()
    recent_returns: int = 0  # returns by this customer in the policy's period


# ---- outputs -----------------------------------------------------------------

ActionKind = Literal["refund", "refund_shipping", "credit", "replacement", "label", "exchange", "note"]
Status = Literal["solved", "waiting_on_customer", "with_person"]


@dataclass(frozen=True)
class Action:
    kind: ActionKind
    line_id: str | None = None
    amount: Decimal | None = None  # refund/credit amount; for a label, the fee (0 = free)


@dataclass(frozen=True)
class Decision:
    outcome: str  # hand_to_person, ask_customer, decline, refund, credit, offer, replace, exchange, mixed
    status: Status
    clauses: tuple[str, ...]
    actions: tuple[Action, ...] = ()
    offer_credit: Decimal | None = None  # R2: the credit offered (not issued)
    needs_approval: bool = False
    approval_amount: Decimal | None = None
    policy_version: int | None = None
    day: int | None = None
    note: str = ""

    def money_actions(self) -> list[Action]:
        return [a for a in self.actions if a.kind in ("refund", "refund_shipping", "credit")]


# ---- the engine ----------------------------------------------------------------


@dataclass
class _LinePlan:
    line_id: str
    outcome: str  # refund, credit, offer, replace, exchange, decline
    clauses: list[str] = field(default_factory=list)
    amount: Decimal = ZERO  # before the label fee
    halden_error: bool = False


def day_count(delivered_on: date, opened_at: datetime, tz: str) -> int:
    """Calendar days from delivery (day 0) to the ticket's open date in the policy's time zone."""
    if opened_at.tzinfo is None:
        opened_at = opened_at.replace(tzinfo=timezone.utc)
    return (opened_at.astimezone(ZoneInfo(tz)).date() - delivered_on).days


def decide(ticket: Ticket, policy: dict[str, Any], replacement_unavailable: bool = False) -> Decision:
    """Decide one ticket under one policy version.

    replacement_unavailable: the desk calls again with True when
    payments_replacement reports out of stock (R3 then refunds in full).
    """
    v = policy["values"]
    version = policy.get("version")
    r = ticket.reading

    # 1. Hand-off from the text (R11), before identification by default.
    text_handoff = r.injury_or_safety or r.legal_threat
    if text_handoff and v.get("injury_before_identification", True):
        return _hand_off("injury, safety or legal threat", version)

    # 2. Identification (R9).
    if ticket.identification != "ok" or ticket.order is None:
        why = "several orders match" if ticket.identification == "ambiguous" else "no order number or matching email"
        return Decision("ask_customer", "waiting_on_customer", ("R9",), policy_version=version, note=why)
    if text_handoff:
        return _hand_off("injury, safety or legal threat", version)

    # 3. Hand-off from the data (R11).
    order = ticket.order
    if order.open_dispute:
        return _hand_off("open payment dispute", version)
    if ticket.recent_returns > int(v["returns_limit"]):
        return _hand_off(f"{ticket.recent_returns} returns in the last {v['returns_period_days']} days", version)

    day = day_count(order.delivered_on, ticket.opened_at, v.get("day_count_timezone") or "UTC")

    # 4-5. Eligibility and remedy, per returned line.
    plans = [_plan_line(ticket, order, item, v, day, replacement_unavailable) for item in ticket.items]
    if not plans:
        return Decision("ask_customer", "waiting_on_customer", ("R9",), policy_version=version, day=day,
                        note="no returned item could be matched to the order")

    # 6. Amounts: label fee once per return (R5), shipping (R5), bonus.
    actions: list[Action] = []
    clauses: list[str] = []
    money_plans = [p for p in plans if p.outcome in ("refund", "credit", "offer")]
    fee = money(v["label_fee"])
    pays_label = any(not p.halden_error for p in money_plans)
    fee_from = max((p for p in money_plans if not p.halden_error), key=lambda p: p.amount, default=None)
    offer_total: Decimal | None = None
    bonus = Decimal(str(v.get("late_credit_bonus_pct") or 0))

    for p in plans:
        clauses += p.clauses
        amount = p.amount
        if p is fee_from:
            amount = max(ZERO, money(amount - fee))
            clauses.append("R5")
        if p.outcome == "offer" and bonus:
            amount = money(amount * (Decimal(100) + bonus) / Decimal(100))
        if p.outcome == "refund":
            actions.append(Action("refund", p.line_id, amount))
        elif p.outcome == "credit":
            actions.append(Action("credit", p.line_id, amount))
        elif p.outcome == "offer":
            offer_total = (offer_total or ZERO) + amount
        elif p.outcome == "replace":
            actions.append(Action("replacement", p.line_id))
        elif p.outcome == "exchange":
            actions.append(Action("exchange", p.line_id))

    error_money = [p for p in plans if p.halden_error and p.outcome in ("refund", "credit")]
    if error_money:
        shipping = money(order.shipping_fee - order.shipping_refunded)  # R5 + R6 on shipping
        if shipping > ZERO:
            kind = "refund_shipping" if any(p.outcome == "refund" for p in error_money) else "credit"
            actions.append(Action(kind, "SHIP" if kind == "credit" else None, shipping))  # the shipping line
        clauses.append("R5")
    if any(p.outcome in ("refund", "credit", "replace", "exchange") for p in plans):
        label_fee = fee if pays_label else ZERO
        actions.append(Action("label", None, label_fee))
        if not pays_label:
            clauses.append("R5")

    # 7. Approval (R10) on money about to be issued.
    needs, approval_amount = _approval(actions, v)
    if needs:
        clauses.append("R10")

    outcomes = {p.outcome for p in plans}
    outcome = outcomes.pop() if len(outcomes) == 1 else "mixed"
    status: Status = "waiting_on_customer" if any(p.outcome == "offer" for p in plans) else "solved"
    return Decision(
        outcome=outcome,
        status=status,
        clauses=_ordered(clauses),
        actions=tuple(actions),
        offer_credit=offer_total,
        needs_approval=needs,
        approval_amount=approval_amount,
        policy_version=version,
        day=day,
    )


def _plan_line(
    ticket: Ticket, order: Order, item: ReturnItem, v: dict[str, Any], day: int, replacement_unavailable: bool
) -> _LinePlan:
    r = ticket.reading
    line = order.line(item.line_id)
    halden_error = r.reason in HALDEN_ERRORS and (r.reason != "damaged_on_arrival" or v.get("damaged_is_defect", True))
    no_replacement = (
        replacement_unavailable
        or r.declined_replacement
        or (r.reason == "wrong_item" and v.get("wrong_item_remedy") == "refund_only")
    )

    # Halden Trail's error within the defect cover: R3 path (overrides R4 and the windows).
    if halden_error and day <= int(v["defect_cover_days"]):
        amount = _amount(line, item, v)
        if not no_replacement:
            return _LinePlan(line.line_id, "replace", ["R3"], halden_error=True)
        gift_credit = order.gift and v.get("defective_gift_remedy", "store_credit") == "store_credit"
        outcome = "credit" if gift_credit else "refund"
        clauses = ["R3"] + (["R8"] if gift_credit else []) + _amount_clauses(line, item, amount)
        return _LinePlan(line.line_id, outcome, clauses, amount, halden_error=True)

    if line.final_sale:
        return _LinePlan(line.line_id, "decline", ["R4"])
    if r.item_state == "used" and not v.get("worn_returnable", False):
        return _LinePlan(line.line_id, "decline", ["R1", "R2"])

    window = _refund_window(order.delivered_on, v)
    amount = _amount(line, item, v)
    if day <= window:
        if r.wants == "exchange":
            return _LinePlan(line.line_id, "exchange", ["R1"])
        if order.gift:
            return _LinePlan(line.line_id, "credit", ["R8"] + _amount_clauses(line, item, amount), amount)
        return _LinePlan(line.line_id, "refund", ["R1"] + _amount_clauses(line, item, amount), amount)
    if day <= int(v["late_window_last_day"]):
        if order.gift:  # R8: a gift recipient gets store credit only, so there is no choice to offer
            return _LinePlan(line.line_id, "credit", ["R2", "R8"] + _amount_clauses(line, item, amount), amount)
        return _LinePlan(line.line_id, "offer", ["R2"] + _amount_clauses(line, item, amount), amount)
    return _LinePlan(line.line_id, "decline", ["R2"])


def _refund_window(delivered_on: date, v: dict[str, Any]) -> int:
    holiday_days, holiday_range = v.get("holiday_refund_window_days"), v.get("holiday_delivery_range")
    if holiday_days and holiday_range:
        start, end = (date.fromisoformat(d) for d in holiday_range)
        if start <= delivered_on <= end:
            return int(holiday_days)
    return int(v["refund_window_days"])


def _amount(line: Line, item: ReturnItem, v: dict[str, Any]) -> Decimal:
    """Before the label fee: kit share (R12), missing parts (R7), cap (R6)."""
    amount = money(line.price_paid)
    if item.part_id is not None and line.kit_parts:
        total = sum(p.list_price for p in line.kit_parts)
        part = next(p for p in line.kit_parts if p.part_id == item.part_id)
        amount = money(line.price_paid * part.list_price / total)
    if item.missing_parts:
        amount = money(amount * (Decimal(100) - Decimal(str(v["missing_parts_pct"]))) / Decimal(100))
    remaining = money(line.price_paid - line.already_refunded)
    return min(amount, remaining)


def _amount_clauses(line: Line, item: ReturnItem, amount: Decimal) -> list[str]:
    clauses = []
    if item.part_id is not None and line.kit_parts:
        clauses.append("R12")
    if item.missing_parts:
        clauses.append("R7")
    if line.already_refunded > ZERO and amount == money(line.price_paid - line.already_refunded):
        clauses.append("R6")
    return clauses


def _approval(actions: list[Action], v: dict[str, Any]) -> tuple[bool, Decimal | None]:
    limit = money(v["approval_limit"])
    refunds = [a.amount for a in actions if a.kind in ("refund", "refund_shipping") and a.amount]
    credits = [a.amount for a in actions if a.kind == "credit" and a.amount]
    if v.get("approval_scope", "per_ticket_total") == "per_refund":
        largest = max(refunds + credits, default=ZERO)
        return largest > limit, (largest if largest > limit else None)
    totals = [sum(refunds, ZERO), sum(credits, ZERO)]
    over = [t for t in totals if t > limit]
    return bool(over), (max(over) if over else None)


def _hand_off(why: str, version: int | None) -> Decision:
    return Decision("hand_to_person", "with_person", ("R11",), (Action("note"),), policy_version=version, note=why)


def _ordered(clauses: list[str]) -> tuple[str, ...]:
    seen = dict.fromkeys(clauses)
    return tuple(sorted(seen, key=lambda c: int(c[1:])))


def with_policy_version(decision: Decision, version: int) -> Decision:
    return replace(decision, policy_version=version)
