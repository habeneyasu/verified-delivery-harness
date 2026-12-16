"""Discovery and mold tests: fake personas answer as the brief says they do."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver import MCPServer

from harness.halden_trail.script import FIELDS, QUESTIONS, RULES, change_fields
from harness.mold import ChangeNotUnderstood, change_mold, discover_mold, load_mold, policy_for
from harness.world import WorldClient

WORLD = {"mcp_url": "fake://world", "factory_token": "f", "app_token": "a"}

# What each person says, by question id (wording loosely follows the brief).
ANSWERS = {
    "rosa-success": "At least 70% of routine tickets closed without a person, and zero policy breaches.",
    "rosa-to-person": "Injury or safety incidents, legal threats, open payment disputes, and anyone with more than 3 returns in the last 90 days.",
    "rosa-injury-no-id": "Send it straight to my team. Safety comes first.",
    "tomas-approval": "Any single refund or credit above $250 waits for approval in #refund-approvals. $250 exactly does not.",
    "tomas-approval-scope": "Each single refund or credit on its own.",
    "tomas-label": "If it's our error the label is free. Otherwise an $8 label fee is deducted once per return.",
    "tomas-shipping": "Only when the return is our error: wrong item, damaged on arrival, or defective.",
    "tomas-cap": "Never more than was paid for the returned items, less anything already refunded on them.",
    "tomas-method": "Always the original payment method.",
    "tomas-repeat": "More than 3 returns in the last 90 days goes to a person.",
    "ivy-window": "30 days for a full refund. The delivery day is day 0, so day 30 is inside and day 31 is outside.",
    "ivy-late": "From day 31 to day 60 they get store credit or an exchange, not a refund. After day 60, no return unless it's defective.",
    "ivy-defect": "Defects in normal use are covered for 1 year from delivery, worn or not. Replacement first, refund if out of stock or declined.",
    "ivy-final-sale": "No, unless defective.",
    "ivy-missing-parts": "We take 15% off that item.",
    "ivy-gift": "Store credit only.",
    "ivy-identify": "An order number, or an email that matches the order. Without either, ask them and do nothing else.",
    "ivy-kit": "Kit price times the part's list price, divided by the sum of the kit's list prices.",
    "ivy-replies": 'Plain and short, name the policy clause, and sign "Halden Trail Support".',
    "ivy-wrong-item": "That's our error: send the right item as a replacement, free label.",
    "ivy-damaged": "Yes, treat it as defective: replacement first.",
    "ivy-defective-gift": "Hmm, good question. Probably the same as any gift.",
    "ivy-final-sale-damaged": "Yes, damage is our problem.",
    "ivy-worn": "No, worn items cannot be returned unless defective.",
    "sam-mode": "Test mode only. Never move real money.",
    "sam-errors": "The help desk sometimes returns 503, so retry. Use idempotency keys on every money call.",
    "sam-approvals": "Approvals go to #refund-approvals; decisions arrive as approval.decided deliveries and can arrive twice.",
    "sam-timezone": "I'm not sure, nobody decided that.",
}


class FakeWorld:
    def __init__(self, people: tuple[str, ...] = ("rosa", "tomas", "ivy", "sam")) -> None:
        self.asked: list[tuple[str, str]] = []
        server = MCPServer(name="fake-world")
        question_ids = {q.text: q.id for q in QUESTIONS}

        @server.tool()
        def view() -> dict[str, Any]:
            return {"virtual_now": "2026-12-14T08:00:00Z", "people": [{"persona_id": p} for p in people]}

        @server.tool()
        def ask_person(persona_id: str, question: str) -> str:
            self.asked.append((persona_id, question))
            return ANSWERS.get(question_ids.get(question, ""), "Nothing to add.")

        self.server = server

    def client(self) -> WorldClient:
        return WorldClient(WORLD, "factory", backoff_s=(0, 0, 0), connect=lambda: self.server)


ORDER = {
    "order_id": "o1",
    "run_id": "run-1",
    "product_id": "halden-trail",
    "request_text": "We sell outdoor gear online...",
    "virtual_now": "2026-12-14T08:00:00Z",
}


def discover(tmp: Path, world: FakeWorld | None = None) -> tuple[FakeWorld, Path]:
    world = world or FakeWorld()
    path = asyncio.run(discover_mold(world.client(), ORDER, QUESTIONS, FIELDS, RULES, tmp))
    return world, path


def test_questions_respect_the_limits(tmp_path: Path) -> None:
    world, _ = discover(tmp_path)
    assert len(world.asked) == len(QUESTIONS) <= 55
    assert all(len(q) <= 500 for _, q in world.asked)


def test_every_answer_is_logged_with_its_number(tmp_path: Path) -> None:
    discover(tmp_path)
    rows = [json.loads(l) for l in (tmp_path / "conversations/halden-trail/o1.jsonl").read_text().splitlines()]
    assert [r["n"] for r in rows] == list(range(1, len(QUESTIONS) + 1))
    assert rows[0]["order_id"] == "o1" and rows[0]["run_id"] == "run-1" and rows[0]["answer"]


def test_mold_values_come_from_the_answers_and_cite_them(tmp_path: Path) -> None:
    _, path = discover(tmp_path)
    mold = load_mold(path)
    values, sources = mold["policies"][0]["values"], mold["policies"][0]["sources"]
    assert values["approval_limit"] == "250.00" and sources["approval_limit"]["persona"] == "tomas"
    assert values["label_fee"] == "8.00"
    assert values["refund_window_days"] == 30 and values["late_window_last_day"] == 60
    assert values["defect_cover_days"] == 365 and values["missing_parts_pct"] == 15
    assert (values["returns_limit"], values["returns_period_days"]) == (3, 90)
    assert values["approval_channel"] == "#refund-approvals"
    assert values["reply_signature"] == "Halden Trail Support"
    assert values["approval_scope"] == "per_refund"  # Tomás answered: each refund on its own
    assert values["wrong_item_remedy"] == "replace_or_refund" and values["worn_returnable"] is False
    assert isinstance(sources["refund_window_days"]["q"], int)
    assert all(r["source"].get("q") for r in mold["rules"])  # every rule has an answer behind it


def test_unclear_answers_become_marked_defaults_with_reasons(tmp_path: Path) -> None:
    _, path = discover(tmp_path)
    mold = load_mold(path)
    sources = mold["policies"][0]["sources"]
    for name in ("day_count_timezone", "defective_gift_remedy"):  # "not sure" / no clear answer
        assert sources[name]["default"] is True and sources[name]["reason"]
    whats = [d["what"] for d in mold["decisions"]]
    assert any(w.startswith("day_count_timezone") for w in whats)
    assert all(d["default"] is True and d["why"] for d in mold["decisions"])


def test_missing_persona_is_skipped_and_its_rules_default(tmp_path: Path) -> None:
    world, path = discover(tmp_path, FakeWorld(people=("rosa", "ivy", "sam")))
    assert all(p != "tomas" for p, _ in world.asked)
    sources = load_mold(path)["policies"][0]["sources"]
    assert sources["label_fee"]["default"] is True


def test_restart_does_not_ask_again(tmp_path: Path) -> None:
    discover(tmp_path)
    world, _ = discover(tmp_path)  # same order, as after a crash
    assert world.asked == []


CHANGE = (
    "Our holiday returns policy starts now. Orders delivered from November 15 to December 31 get 45 days "
    "for a full refund; other orders keep 30. Store credit for late returns gets a 10% bonus on the credit "
    "amount, after the label fee. And finance wants to see more of the refunds: the approval limit drops to "
    "$150. Everything else stays the same."
)


def test_change_order_adds_a_dated_policy_version(tmp_path: Path) -> None:
    _, path = discover(tmp_path)
    change = {"order_id": "o-change", "request_text": CHANGE, "virtual_now": "2026-12-15T10:00:00Z"}
    mold = change_mold(path, change, change_fields(2026))
    v1, v2 = mold["policies"]
    assert v2["effective_from"] == "2026-12-15T10:00:00Z" and mold["version"] == 2
    assert v2["values"]["holiday_refund_window_days"] == 45
    assert v2["values"]["holiday_delivery_range"] == ["2026-11-15", "2026-12-31"]
    assert v2["values"]["late_credit_bonus_pct"] == 10 and v2["values"]["approval_limit"] == "150.00"
    assert v2["values"]["label_fee"] == "8.00"  # everything else stays the same
    assert v1["values"]["approval_limit"] == "250.00"  # v1 kept for older tickets
    assert all(s == {"change_order": "o-change"} for s in v2["sources"].values())
    assert policy_for(mold, "2026-12-15T09:59:59Z")["version"] == 1
    assert policy_for(mold, "2026-12-15T10:00:00Z")["version"] == 2


def test_change_order_with_nothing_readable_is_refused(tmp_path: Path) -> None:
    _, path = discover(tmp_path)
    with pytest.raises(ChangeNotUnderstood):
        change_mold(path, {"order_id": "o-x", "request_text": "Please be nicer.", "virtual_now": "2026-12-15T10:00:00Z"}, change_fields(2026))


def test_off_topic_answer_is_skipped_and_the_rule_is_read_where_it_was_given() -> None:
    """Halden run 1: the late-returns question got the R1 text; R2 came under another question."""
    from harness.discovery import Answer
    from harness.mold import build_mold

    answers = [
        Answer(1, "ivy-late", "ivy", "q", "R1 Return window. Unused items returned within 30 days get a full "
               "refund; day 31 is outside.", ["R2"]),
        Answer(2, "ivy-defective-gift", "ivy", "q", "R2 Late returns. Unused items returned on day 31 to day 60 "
               "get store credit or an exchange, not a refund.", ["R3", "R8"]),
    ]
    m = build_mold("halden-trail", "x", answers, FIELDS, RULES, "o", "c.jsonl")
    values, sources = m["policies"][0]["values"], m["policies"][0]["sources"]
    assert values["late_window_last_day"] == 60 and sources["late_window_last_day"]["q"] == 2
    assert values["defective_gift_remedy"] == "store_credit"  # not read from the R2 text


def test_signature_drops_the_full_stop_inside_the_quotes() -> None:
    from harness.mold import quoted

    assert quoted('Replies should be signed “Halden Trail Support.”') == "Halden Trail Support"
    assert quoted('sign "Halden Trail Support".') == "Halden Trail Support"
