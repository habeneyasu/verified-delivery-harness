"""Replies to customers: plain, short, naming the clauses, signed (SPEC §8). Code writes them, not the model."""

from __future__ import annotations

from decimal import Decimal

from harness.halden_trail.rules import Decision


def _money(amount: Decimal) -> str:
    return f"${amount:,.2f}"


def _sig(signature: str) -> str:
    return (signature or "").strip().rstrip(".,;:").strip() or "Halden Trail Support"


def reply_for(d: Decision, signature: str) -> str:
    clauses = ", ".join(d.clauses)
    refund = sum((a.amount for a in d.actions if a.kind in ("refund", "refund_shipping") and a.amount), Decimal(0))
    credit = sum((a.amount for a in d.actions if a.kind == "credit" and a.amount), Decimal(0))
    label = next((a.amount for a in d.actions if a.kind == "label"), None)
    label_line = "" if label is None else (" Your return label is free." if label == 0 else f" A {_money(label)} label fee applies.")

    if d.outcome == "ask_customer":
        body = "We need your order number, or the email address used for the order, to help with this return."
    elif d.outcome == "hand_to_person":
        body = "A member of our team will look into this personally and get back to you."
    elif d.outcome == "decline" and "R4" in d.clauses:
        body = "We are sorry, but this item was sold as final sale and cannot be returned unless it is defective."
    elif d.outcome == "decline":
        body = "We are sorry, but this return is outside our returns policy, so we cannot accept it."
    elif d.outcome == "offer":
        body = (f"This return is past the full-refund window. We can offer store credit of {_money(d.offer_credit or Decimal(0))} "
                "or an exchange. Please reply with your choice.")
    elif d.outcome == "replace":
        body = "We are sending you a replacement." + label_line
    elif d.outcome == "exchange":
        body = "We will exchange the item for you." + label_line
    else:  # refund, credit, mixed
        parts = []
        if refund:
            parts.append(f"a refund of {_money(refund)} to your original payment method")
        if credit:
            parts.append(f"store credit of {_money(credit)}")
        if any(a.kind == "replacement" for a in d.actions):
            parts.append("a replacement")
        body = "We have issued " + " and ".join(parts or ["your return"]) + "." + label_line
    return f"Hello,\n\n{body}\n\nPolicy: {clauses}.\n\n{_sig(signature)}"


def rejected_reply(signature: str) -> str:
    return (
        "Hello,\n\nA member of our team will review your refund personally and get back to you.\n\n"
        f"Policy: R10.\n\n{_sig(signature)}"
    )
