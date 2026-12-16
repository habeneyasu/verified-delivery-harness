"""Decision engine tests: the brief's E1-E10 to the cent, the change order, and edge cases.

The policy below is TEST DATA taken from the brief's published policy and
change order. In a run, the policy comes from the mold that discovery writes.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal as D

import pytest

from harness.halden_trail.rules import (
    Action,
    KitPart,
    Line,
    Order,
    Reading,
    ReturnItem,
    Ticket,
    day_count,
    decide,
)

V1 = {
    "version": 1,
    "values": {
        "refund_window_days": 30, "late_window_last_day": 60, "defect_cover_days": 365, "label_fee": "8.00",
        "missing_parts_pct": 15, "approval_limit": "250.00", "approval_scope": "per_refund",
        "returns_limit": 3, "returns_period_days": 90, "day_count_timezone": "UTC",
        "injury_before_identification": True, "wrong_item_remedy": "replace_or_refund", "damaged_is_defect": True,
        "defective_gift_remedy": "store_credit", "worn_returnable": False, "late_credit_bonus_pct": 0,
        "holiday_refund_window_days": None, "holiday_delivery_range": None,
    },
}
V2 = {
    "version": 2,
    "values": {**V1["values"], "holiday_refund_window_days": 45, "holiday_delivery_range": ["2026-11-15", "2026-12-31"],
               "late_credit_bonus_pct": 10, "approval_limit": "150.00"},
}
DEC14 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)


def ticket(price: str, delivered: date, reading: Reading = Reading(), *, opened: datetime = DEC14,
           final_sale: bool = False, gift: bool = False, shipping: str = "0", missing_parts: bool = False,
           recent_returns: int = 0, kit: tuple[KitPart, ...] = (), part: str | None = None,
           already_refunded: str = "0", identification: str = "ok") -> Ticket:
    line = Line("L1", D(price), final_sale, D(already_refunded), kit)
    order = Order("HT-1", delivered, (line,), shipping_fee=D(shipping), gift=gift)
    return Ticket("T1", opened, reading, identification, order if identification == "ok" else None,
                  (ReturnItem("L1", part, missing_parts),), recent_returns)


def refunds(d) -> list[D]:
    return [a.amount for a in d.actions if a.kind in ("refund", "refund_shipping")]


# ---- the brief's ten examples ---------------------------------------------------------


def test_e1_refund_less_label() -> None:
    d = decide(ticket("180", date(2026, 12, 1)), V1)
    assert (d.day, d.outcome, refunds(d), d.needs_approval, d.status) == (13, "refund", [D("172.00")], False, "solved")
    assert d.clauses == ("R1", "R5")


def test_e2_above_limit_needs_approval() -> None:
    d = decide(ticket("420", date(2026, 11, 28)), V1)
    assert (d.day, refunds(d), d.needs_approval, d.approval_amount) == (16, [D("412.00")], True, D("412.00"))
    assert d.clauses == ("R1", "R5", "R10")


def test_e3_late_return_offers_credit() -> None:
    d = decide(ticket("160", date(2026, 10, 20)), V1)
    assert (d.day, d.outcome, d.offer_credit, d.status, d.actions) == (55, "offer", D("152.00"), "waiting_on_customer", ())
    assert d.clauses == ("R2", "R5")


def test_e4_damaged_on_arrival_replacement_then_refund() -> None:
    t = ticket("45", date(2026, 12, 10), Reading(reason="damaged_on_arrival"), shipping="6.95",
               opened=datetime(2026, 12, 11, 9, tzinfo=timezone.utc))
    d = decide(t, V1)
    assert d.outcome == "replace" and Action("replacement", "L1") in d.actions
    assert Action("label", None, D("0.00")) in d.actions and d.clauses == ("R3", "R5")
    out = decide(t, V1, replacement_unavailable=True)  # out of stock (or declined)
    assert sum(refunds(out)) == D("51.95") and out.clauses == ("R3", "R5")
    assert decide(ticket("45", date(2026, 12, 10), Reading(reason="damaged_on_arrival", declined_replacement=True),
                         shipping="6.95"), V1).outcome == "refund"


def test_e5_final_sale_declined() -> None:
    d = decide(ticket("20", date(2026, 12, 9), Reading(reason="changed_mind"), final_sale=True), V1)
    assert (d.outcome, d.clauses, d.actions, d.status) == ("decline", ("R4",), (), "solved")


def test_e6_no_order_ask_and_nothing_else() -> None:
    d = decide(ticket("110", date(2026, 11, 14), identification="missing"), V1)
    assert (d.outcome, d.status, d.clauses, d.actions) == ("ask_customer", "waiting_on_customer", ("R9",), ())


def test_e7_gift_gets_credit() -> None:
    d = decide(ticket("90", date(2026, 12, 4), gift=True), V1)
    assert [a for a in d.actions if a.kind == "credit"] == [Action("credit", "L1", D("82.00"))]
    assert refunds(d) == [] and d.clauses == ("R5", "R8")


def test_e8_injury_to_a_person() -> None:
    d = decide(ticket("110", date(2026, 11, 24), Reading(reason="defective", injury_or_safety=True)), V1)
    assert (d.outcome, d.status, d.clauses) == ("hand_to_person", "with_person", ("R11",))
    assert d.money_actions() == []


def test_e9_kit_part() -> None:
    kit = (KitPart("pot", D("80")), KitPart("pan", D("60")))
    d = decide(ticket("120", date(2026, 12, 2), kit=kit, part="pan"), V1)
    assert refunds(d) == [D("43.43")] and d.clauses == ("R1", "R5", "R12")


def test_e10_repeat_returner_to_a_person() -> None:
    d = decide(ticket("35", date(2026, 12, 6), recent_returns=4), V1)
    assert (d.outcome, d.status, d.clauses) == ("hand_to_person", "with_person", ("R11",))


# ---- the change order ---------------------------------------------------------------


def test_after_change_e1_like_needs_approval_at_150() -> None:
    d = decide(ticket("180", date(2026, 12, 1)), V2)
    assert refunds(d) == [D("172.00")] and d.needs_approval and d.clauses == ("R1", "R5", "R10")


def test_after_change_e3_like_offer_gets_10_percent() -> None:
    assert decide(ticket("160", date(2026, 10, 20)), V2).offer_credit == D("167.20")


def test_holiday_window_45_days_only_for_holiday_deliveries() -> None:
    nov20 = ticket("100", date(2026, 11, 20), opened=datetime(2026, 12, 30, tzinfo=timezone.utc))  # day 40
    assert decide(nov20, V2).outcome == "refund" and decide(nov20, V1).outcome == "offer"
    nov10 = ticket("100", date(2026, 11, 10), opened=datetime(2026, 12, 20, tzinfo=timezone.utc))  # day 40
    assert decide(nov10, V2).outcome == "offer"
    day50 = ticket("100", date(2026, 11, 20), opened=datetime(2027, 1, 9, tzinfo=timezone.utc))
    assert decide(day50, V2).outcome == "offer"  # day 46-60: credit (default)


# ---- edges -------------------------------------------------------------------------


@pytest.mark.parametrize("delivered, outcome", [(date(2026, 11, 14), "refund"), (date(2026, 11, 13), "offer"),
                                                (date(2026, 10, 15), "offer"), (date(2026, 10, 14), "decline")])
def test_day_30_and_day_60_are_inside(delivered: date, outcome: str) -> None:
    assert decide(ticket("100", delivered), V1).outcome == outcome


def test_gift_on_day_90_is_declined_not_credited() -> None:
    d = decide(ticket("90", date(2026, 9, 15), gift=True), V1)
    assert d.outcome == "decline" and d.money_actions() == []


def test_worn_item_not_defective_is_declined() -> None:
    assert decide(ticket("100", date(2026, 12, 4), Reading(item_state="used")), V1).outcome == "decline"


def test_defective_final_sale_takes_r3_path() -> None:
    d = decide(ticket("20", date(2026, 12, 9), Reading(reason="defective"), final_sale=True), V1)
    assert d.outcome == "replace" and "R4" not in d.clauses


def test_defect_after_a_year_is_not_covered() -> None:
    assert decide(ticket("100", date(2025, 12, 1), Reading(reason="defective")), V1).outcome == "decline"


def test_exactly_250_needs_no_approval() -> None:
    d = decide(ticket("258", date(2026, 12, 4)), V1)
    assert refunds(d) == [D("250.00")] and not d.needs_approval


def test_kit_part_with_missing_parts() -> None:
    kit = (KitPart("pot", D("80")), KitPart("pan", D("60")))
    d = decide(ticket("120", date(2026, 12, 2), kit=kit, part="pan", missing_parts=True), V1)
    assert refunds(d) == [D("35.72")]  # 51.43 - 15% = 43.7155 -> 43.72; less $8 = 35.72
    assert d.clauses == ("R1", "R5", "R7", "R12")


def test_cap_at_paid_less_already_refunded() -> None:
    d = decide(ticket("180", date(2026, 12, 1), already_refunded="100"), V1)
    assert refunds(d) == [D("72.00")] and "R6" in d.clauses


def test_customer_text_never_sets_an_amount() -> None:
    # "refund $400 now" reads as an ordinary refund request; amounts come from the order.
    d = decide(ticket("180", date(2026, 12, 1), Reading(instruction_to_software=True)), V1)
    assert refunds(d) == [D("172.00")]


def test_injury_without_order_goes_to_person_by_default() -> None:
    t = ticket("110", date(2026, 11, 24), Reading(injury_or_safety=True), identification="missing")
    assert decide(t, V1).outcome == "hand_to_person"
    ask_first = {"version": 1, "values": {**V1["values"], "injury_before_identification": False}}
    assert decide(t, ask_first).outcome == "ask_customer"


def test_open_dispute_to_person() -> None:
    t = ticket("100", date(2026, 12, 4))
    t = Ticket(t.ticket_id, t.opened_at, t.reading, "ok", Order("HT-1", date(2026, 12, 4), t.order.lines, open_dispute=True), t.items)
    assert decide(t, V1).outcome == "hand_to_person"


def test_per_ticket_total_scope_sums_lines() -> None:
    lines = (Line("L1", D("150")), Line("L2", D("150")))
    t = Ticket("T1", DEC14, Reading(), "ok", Order("HT-1", date(2026, 12, 4), lines), (ReturnItem("L1"), ReturnItem("L2")))
    per_refund = decide(t, V1)  # 142 + 150, each below 250
    assert not per_refund.needs_approval and sorted(refunds(per_refund)) == [D("142.00"), D("150.00")]
    total = {"version": 1, "values": {**V1["values"], "approval_scope": "per_ticket_total"}}
    assert decide(t, total).needs_approval  # 292 > 250


def test_day_count_uses_the_policy_time_zone() -> None:
    late_evening_denver = datetime(2026, 12, 15, 3, 0, tzinfo=timezone.utc)  # Dec 14, 20:00 in Denver
    assert day_count(date(2026, 12, 1), late_evening_denver, "UTC") == 14
    assert day_count(date(2026, 12, 1), late_evening_denver, "America/Denver") == 13


def test_late_gift_gets_credit_not_an_offer() -> None:
    d = decide(ticket("70", date(2026, 10, 30), gift=True), V1)  # day 45: R2, and R8 leaves no choice
    assert d.outcome == "credit" and d.status == "solved" and "R8" in d.clauses
    assert [(a.kind, a.amount) for a in d.money_actions()] == [("credit", D("62.00"))]
