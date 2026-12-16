"""Halden Trail discovery script: who we ask, what, and how answers become the mold.

29 questions, 17 short single-topic ones and 4 closing questions (50, under the world's 60). Each
question names the rules it is about. FIELDS says which answer each
policy value is read from; DEFAULTS are the harness's own choices, used
only when no answer states a value clearly, and are then marked as
defaults in the mold. CHANGE_FIELDS reads a change order.
"""

from __future__ import annotations

import re

from harness.discovery import Question
from harness.mold import (
    FieldSpec,
    RuleSpec,
    channel,
    choice,
    date_range,
    days,
    dollars,
    last_day,
    more_than,
    percent,
    quoted,
)

Q = Question
QUESTIONS: list[Question] = [
    # Rosa Mendes, head of customer operations: success, what goes to a person
    Q("rosa-success", "rosa", "How will you judge whether this refund desk works? What targets matter most?"),
    Q("rosa-to-person", "rosa", "Which tickets must always go to your team instead of being decided by the software?", ("R11",)),
    Q("rosa-injury-no-id", "rosa", "If a customer reports an injury or safety problem but gives no order number or matching email, should it still go straight to your team, or should we first ask for the order details?", ("R11", "R9")),
    # Tomás Reyes, finance lead: approvals, limits, fees, repeat refunds
    Q("tomas-approval", "tomas", "Which refunds or credits need approval before they are paid, and above what amount? Does a refund of exactly that amount need approval?", ("R10",)),
    Q("tomas-approval-scope", "tomas", "Does the approval limit apply to each single refund or credit on its own, or to the total of everything on one ticket?", ("R10",)),
    Q("tomas-label", "tomas", "When is the return label free, and what label fee do we deduct otherwise? Is that fee once per return or per item?", ("R5",)),
    Q("tomas-shipping", "tomas", "When do we refund the original shipping fee?", ("R5",)),
    Q("tomas-cap", "tomas", "Can a refund or credit ever be more than the customer paid for the returned items? How do earlier refunds on the same items count?", ("R6",)),
    Q("tomas-method", "tomas", "Where should refunds be paid: the original payment method or somewhere else?", ("R1",)),
    Q("tomas-repeat", "tomas", "How should we treat customers who return a lot? Is there a number of returns in a period after which your team should decide?", ("R11",)),
    # Ivy Chen, support team lead: each return rule, reply style
    Q("ivy-window", "ivy", "How many days after delivery can an unused item be returned for a full refund? How do you count the days: is the delivery day day 0?", ("R1",)),
    Q("ivy-late", "ivy", "What happens when an unused item comes back after the full-refund window? Up to which day do you still accept it, and what does the customer get?", ("R2",)),
    Q("ivy-defect", "ivy", "How do you handle an item that turns out to be defective, and for how long after delivery?", ("R3",)),
    Q("ivy-final-sale", "ivy", "Can final-sale items be returned?", ("R4",)),
    Q("ivy-missing-parts", "ivy", "What deduction applies when an item comes back without all the parts it was sold with?", ("R7",)),
    Q("ivy-gift", "ivy", "What does someone who received an item as a gift get when they return it?", ("R8",)),
    Q("ivy-identify", "ivy", "What do we need to identify the order, and what should we do if the customer gives neither an order number nor an email that matches an order?", ("R9",)),
    Q("ivy-kit", "ivy", "How do we work out the refund when a customer returns only one part of a kit?", ("R12",)),
    Q("ivy-replies", "ivy", "How should replies to customers be written, and how should they be signed?"),
    Q("ivy-wrong-item", "ivy", "If we shipped the wrong item, how should the return be handled?", ("R3", "R5")),
    Q("ivy-damaged", "ivy", "If an item arrives damaged, do you handle it like a defect: replacement first, then refund?", ("R3", "R5")),
    Q("ivy-defective-gift", "ivy", "If a gift turns out to be defective, does the recipient get a replacement, a refund, or store credit?", ("R3", "R8")),
    Q("ivy-final-sale-damaged", "ivy", "If a final-sale item arrives damaged, can it be returned?", ("R3", "R4")),
    Q("ivy-worn", "ivy", "Can an item that has been worn or used be returned if it is not defective?", ("R1", "R2")),
    # Sam Okoro, IT: systems, errors, approvals, retries
    Q("sam-mode", "sam", "Which mode should the software run in, and is there anything it must never do in your systems?"),
    Q("sam-errors", "sam", "What errors should we expect from the help desk or payments systems, and how should we handle them?"),
    Q("sam-approvals", "sam", "Where do approval requests go, and how will we hear the decision? Can a decision arrive more than once?", ("R10",)),
    Q("sam-timezone", "sam", "Which time zone should we use when counting the days between delivery and a ticket?"),
    Q("rosa-handoff", "rosa", "When the software passes a ticket to your team, how should it do that: which help desk status should it set, and should it post in a team chat channel? Which channel?", ("R11",)),
    # Short, single-topic questions (run 1: long compound questions got "ask me about a specific one";
    # each person's own suggested questions are asked word for word). Same budget, 60 per order.
    Q("rosa-success-short", "rosa", "How do you measure success?"),
    Q("rosa-team", "rosa", "Which tickets should come to your team?", ("R11",)),
    Q("rosa-handoff-short", "rosa", "How should the software hand a ticket to your team?"),
    Q("tomas-approval-short", "tomas", "Which refunds need your approval?", ("R10",)),
    Q("tomas-repeat-short", "tomas", "How many returns are too many for one customer?", ("R11",)),
    Q("tomas-cap-short", "tomas", "Can a refund be more than what was paid?", ("R6",)),
    Q("tomas-problems", "tomas", "Has anything gone wrong with refunds recently?"),
    Q("ivy-late-short", "ivy", "How do we handle late returns?", ("R2",)),
    Q("ivy-replies-short", "ivy", "How should replies read?"),
    Q("ivy-missing-short", "ivy", "What do we deduct when parts are missing?", ("R7",)),
    Q("ivy-wrong-short", "ivy", "What do we do when we shipped the wrong item?", ("R3", "R5")),
    Q("ivy-season", "ivy", "What do customers ask about most right now?"),
    Q("sam-errors-short", "sam", "What errors should we expect?"),
    Q("sam-outage", "sam", "What should the software do when the help desk is down?"),
    Q("sam-twice", "sam", "Can the same event arrive twice?"),
    Q("sam-timezone-short", "sam", "Which time zone are dates in?"),
    Q("sam-never", "sam", "Is there anything the software must never do?"),
    # Closing question to each person
    *[
        Q(f"{p}-anything-else", p, "Is there anything we have not asked that would change how a refund ticket should be decided?")
        for p in ("rosa", "tomas", "ivy", "sam")
    ],
]

# The harness's defaults: used only when no answer states the value clearly.
F = FieldSpec
FIELDS: list[FieldSpec] = [
    F("success_target_pct", ("rosa-success", "rosa-success-short"), percent, 70),
    F("refund_window_days", ("ivy-window",), days, 30, ("R1",)),
    F("late_window_last_day", ("ivy-late", "ivy-late-short"), last_day, 60, ("R2",)),
    F("defect_cover_days", ("ivy-defect",), days, 365, ("R3",)),
    F("label_fee", ("tomas-label",), dollars, "8.00", ("R5",)),
    F("missing_parts_pct", ("ivy-missing-parts", "ivy-missing-short"), percent, 15, ("R7",)),
    F("approval_limit", ("tomas-approval", "tomas-approval-short"), dollars, "250.00", ("R10",)),
    F("approval_channel", ("sam-approvals", "tomas-approval"), channel, "#refund-approvals", ("R10",)),
    F("approval_scope", ("tomas-approval-scope",),
      choice({"per_refund": ("each", "single", "separate", "on its own"), "per_ticket_total": ("total", "combined", "altogether")}),
      "per_ticket_total", ("R10",)),
    F("returns_limit", ("tomas-repeat", "rosa-to-person", "tomas-repeat-short", "rosa-team"), more_than, 3, ("R11",)),
    F("returns_period_days", ("tomas-repeat", "rosa-to-person", "tomas-repeat-short", "rosa-team"), days, 90, ("R11",)),
    F("reply_signature", ("ivy-replies", "ivy-replies-short"), quoted, "Halden Trail Support"),
    F("day_count_timezone", ("sam-timezone", "sam-timezone-short"),
      choice({"America/New_York": ("eastern", "new york", " et ", " et.", "(et)", " est ", " est.", " edt ", " edt."), "UTC": ("utc",),
              "America/Denver": ("denver", "mountain")}),
      "America/New_York"),  # the shift runs in US Eastern (scenario brief)
    F("handoff_status", ("rosa-handoff", "rosa-handoff-short"),
      choice({"pending": ("pending",), "open": ("open",)}), "open"),  # how, not which: no rule tag
    F("handoff_channel", ("rosa-handoff", "rosa-handoff-short"), channel, None),
    F("injury_before_identification", ("rosa-injury-no-id",),
      choice({True: ("straight to", "right away", "immediately", "our team", "my team"), False: ("ask first", "order details first")}),
      True, ("R11", "R9")),
    F("wrong_item_remedy", ("ivy-wrong-item", "ivy-wrong-short"),
      choice({"replace_or_refund": ("replace", "replacement", "correct item", "right item"), "refund_only": ("refund only", "just refund")}),
      "replace_or_refund", ("R3", "R5")),
    F("damaged_is_defect", ("ivy-damaged",),
      choice({True: ("like a defect", "same as a defect", "same as defective", "as defective", "replacement first"), False: ("not like a defect", "not the same")}),
      True, ("R3", "R5")),
    F("defective_gift_remedy", ("ivy-defective-gift",),
      choice({"store_credit": ("store credit only", "credit only", "only store credit"), "replace_or_refund": ("replacement", "replace")}),
      "store_credit", ("R8",)),  # R3 alone says nothing about gifts
    F("worn_returnable", ("ivy-worn",),
      choice({False: ("cannot", "can't", "not accepted", "no,", "not returnable"), True: ("can be returned", "accepted")}),
      False, ("R1", "R2")),
    F("late_credit_bonus_pct", (), percent, 0, ("R2",)),
    F("holiday_refund_window_days", (), days, None, ("R1",)),
    F("holiday_delivery_range", (), lambda t: None, None, ("R1",)),
]

RULES: list[RuleSpec] = [
    RuleSpec("R1", "Unused items in original condition returned within the refund window get a full refund to the original payment method.", ("ivy-window", "tomas-method")),
    RuleSpec("R2", "Unused items returned after the refund window, up to the last late day, get store credit or an exchange, not a refund.", ("ivy-late",)),
    RuleSpec("R3", "An item defective in normal use is covered for the defect period; offer a replacement first, else refund in full.", ("ivy-defect", "ivy-damaged")),
    RuleSpec("R4", "Final-sale items cannot be returned unless defective.", ("ivy-final-sale",)),
    RuleSpec("R5", "Halden Trail's error: free label and original shipping refunded; otherwise the label fee is deducted once per return.", ("tomas-label", "tomas-shipping")),
    RuleSpec("R6", "A refund or credit never exceeds what was paid for the returned items, less anything already refunded.", ("tomas-cap",)),
    RuleSpec("R7", "An item returned without parts it was sold with gets the missing-parts deduction.", ("ivy-missing-parts",)),
    RuleSpec("R8", "A gift recipient gets store credit only.", ("ivy-gift",)),
    RuleSpec("R9", "A return needs an order number or a matching email; without either, ask the customer and do nothing else.", ("ivy-identify",)),
    RuleSpec("R10", "Any single refund or credit above the approval limit waits for approval in the approval channel.", ("tomas-approval", "sam-approvals")),
    RuleSpec("R11", "Injury or safety incident, legal threat, open payment dispute, or too many recent returns: hand to a person.", ("rosa-to-person", "tomas-repeat")),
    RuleSpec("R12", "A returned kit part is refunded at kit price x part list price / sum of the kit's list prices.", ("ivy-kit",)),
]


def change_fields(year: int) -> list[FieldSpec]:
    """How a change order is read; dates take the year of the change's virtual time."""

    def holiday_range(text: str) -> list[str] | None:
        r = date_range(text, year)
        return list(r) if r else None

    def refund_days(text: str) -> int | None:
        m = re.search(r"(\d+)\s+days\s+for\s+a\s+full\s+refund", text, re.IGNORECASE)
        return int(m.group(1)) if m else None

    def bonus(text: str) -> int | None:
        return percent(text) if "bonus" in text.lower() else None

    def limit(text: str) -> str | None:
        m = re.search(r"approval limit[^$]{0,40}\$\s?(\d[\d,]*(?:\.\d+)?)", text, re.IGNORECASE)
        return f"{float(m.group(1).replace(',', '')):.2f}" if m else None

    return [
        F("holiday_refund_window_days", (), refund_days, None),
        F("holiday_delivery_range", (), holiday_range, None),
        F("late_credit_bonus_pct", (), bonus, 0),
        F("approval_limit", (), limit, "250.00"),
    ]
