"""The generic client (a client with no script): offline, with a fake world and a fake model."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from harness.discovery import (
    MAX_QUESTIONS, Answer, discover_unknown, load_conversation, parse_questions, suggested_questions,
)
from harness.mold import (
    ChangeNotUnderstood, MoldNotWritten, build_mold_by_model, change_by_model, check_mold,
    discover_unknown_mold, load_mold, policy_for,
)

VIEW = {
    "personas": [
        {"id": "nadia", "display_name": "Nadia · Operations lead", "role": "operations-lead",
         "suggested_questions": ["What counts as urgent?"]},
        {"id": "omar", "display_name": "Omar · Finance", "role": "finance", "suggested_questions": []},
    ],
    "components": [{"id": "billing", "title": "Billing"}],
}
TOOLS = [
    {"name": "view", "description": "The run."},
    {"name": "billing_credit", "description": "Credit an account.\nMore detail."},
]
ORDER = {"order_id": "o1", "run_id": "r1", "product_id": "acme", "client_name": "Acme",
         "request_text": "We want software that handles billing disputes."}
META = {"order_id": "o1", "run_id": "r1", "product_id": "acme"}


class FakeWorld:
    def __init__(self) -> None:
        self.asked: list[tuple[str, str]] = []

    async def read(self, tool: str, args: dict[str, Any] | None = None) -> Any:
        if tool == "view":
            return VIEW
        if tool == "ask_person":
            self.asked.append((args["persona_id"], args["question"]))
            return {"answer": f"answer {len(self.asked)}"}
        raise AssertionError(tool)

    async def list_tools(self) -> list[dict[str, Any]]:
        return TOOLS


class FakeModel:
    """Round 1 answers with `first`, the follow-up round with `follow`; records each prompt."""

    def __init__(self, first: list[dict[str, Any]], follow: list[dict[str, Any]]) -> None:
        self.first, self.follow, self.prompts = first, follow, []

    async def ask_json(self, prompt: str) -> dict[str, Any] | None:
        self.prompts.append(prompt)
        qs = self.follow if "follow-up questions" in prompt else self.first
        return {"questions": qs, "_model": {"model": "fake", "prompt_tokens": 10, "completion_tokens": 5}}


def q(persona: str, text: str, topic: str = "limits") -> dict[str, Any]:
    return {"persona": persona, "topic": topic, "text": text}


def run(world: FakeWorld, model: FakeModel, log: Path, **kw: Any):
    return asyncio.run(discover_unknown(world, model, ORDER, log, META, **kw))


def test_rounds_ask_suggested_then_model_then_follow_ups(tmp_path: Path) -> None:
    world, log = FakeWorld(), tmp_path / "c.jsonl"
    model = FakeModel([q("omar", "Above what amount does a credit need approval?")],
                      [q("nadia", "Who approves when Omar is away?", "approvals")])
    answers, calls = run(world, model, log)

    assert [a.question_id for a in answers] == ["s-nadia-1", "g1-01", "g2-01"]
    assert world.asked[0] == ("nadia", "What counts as urgent?")
    assert [c["round"] for c in calls] == ["g1", "g2"] and calls[0]["model"] == "fake"
    assert load_conversation(log) == answers  # every question and answer is logged
    # the model saw the people, the service tools (not the factory's own) and the answers so far
    assert "omar: Omar · Finance (finance)" in model.prompts[0]
    assert "billing_credit: Credit an account." in model.prompts[0] and "- view:" not in model.prompts[0]
    assert "A2: answer 2" in model.prompts[1]


def test_restart_does_not_ask_again(tmp_path: Path) -> None:
    log = tmp_path / "c.jsonl"
    model = FakeModel([q("omar", "Refund limit?")], [q("nadia", "Weekend rules?")])
    run(FakeWorld(), model, log)
    world2, model2 = FakeWorld(), FakeModel([q("omar", "Another?")], [q("nadia", "More?")])
    answers, calls = run(world2, model2, log)
    assert world2.asked == [] and calls == [] and len(answers) == 3


def test_budget_is_kept(tmp_path: Path) -> None:
    many = [q("omar", f"Question {i}?") for i in range(80)]
    world = FakeWorld()
    answers, _ = run(world, FakeModel(many, many[::-1]), tmp_path / "c.jsonl")
    assert len(world.asked) == len(answers) <= MAX_QUESTIONS


def test_model_questions_are_checked() -> None:
    found = {"questions": [
        q("omar", "Same?"), q("omar", "same?"),  # repeat (case ignored)
        q("ghost", "Who are you?"),  # not a person in this run
        q("omar", "   "),  # empty
        "not a dict",
        q("nadia", "x" * 900),  # cut to the world's 500 characters
    ]}
    out = parse_questions(found, {"omar", "nadia"}, "g1", 10, set())
    assert [(x.id, x.persona) for x in out] == [("g1-01", "omar"), ("g1-02", "nadia")]
    assert len(out[1].text) == 500
    assert parse_questions(None, {"omar"}, "g1", 10, set()) == []


def test_model_failure_still_asks_suggested(tmp_path: Path) -> None:
    class Silent:
        async def ask_json(self, prompt: str) -> None:
            return None

    world = FakeWorld()
    answers, calls = run(world, Silent(), tmp_path / "c.jsonl")
    assert [a.question_id for a in answers] == ["s-nadia-1"] and len(calls) == 2


def test_suggested_questions_from_view() -> None:
    assert [(x.id, x.persona, x.text) for x in suggested_questions(VIEW)] == [("s-nadia-1", "nadia", "What counts as urgent?")]
    assert suggested_questions(None) == []


def test_logged_line_carries_order_ids(tmp_path: Path) -> None:
    log = tmp_path / "c.jsonl"
    run(FakeWorld(), FakeModel([], []), log)
    row = json.loads(log.read_text().splitlines()[0])
    assert row["order_id"] == "o1" and row["product_id"] == "acme"


# ---- the mold written by the model (F2) ------------------------------------------------------------

CONVO = [
    Answer(1, "s-nadia-1", "nadia", "What counts as urgent?", "Anything due within 2 days."),
    Answer(2, "g1-01", "omar", "Above what amount does a credit need approval?",
           "Credits over $300 need my approval in #finance-approvals."),
]
REQ = "We want software that handles billing disputes."


class MoldModel:
    def __init__(self, found: dict[str, Any] | None) -> None:
        self.found, self.prompts = found, []

    async def ask_json(self, prompt: str) -> dict[str, Any] | None:
        self.prompts.append(prompt)
        return None if self.found is None else {**self.found, "_model": {"model": "fake", "prompt_tokens": 1}}


def v(name: str, value: Any, q: list[int], default: bool = False, reason: str = "") -> dict[str, Any]:
    return {"name": name, "value": value, "q": q, "default": default, "reason": reason}


def test_mold_values_are_checked_against_the_answers() -> None:
    found = {"values": [
        v("approval_limit", 300, [2]),  # stated in answer 2
        v("urgent_days", 3, [1]),  # answer 1 says 2, not 3: a default to confirm
        v("reply_signature", "Acme Billing", [], True, "nobody said; plain sign-off"),
        v("approval_channel", "#finance-approvals", [9]),  # answer 9 does not exist
        v("Bad Name", 1, [1]),  # not snake_case: dropped
    ], "rules": [
        {"id": "R1", "text": "Credits over $300 wait for Omar's approval.", "q": [2, 0]},
        {"id": "R2", "text": "Never credit twice for one dispute.", "q": [], "default": True, "reason": "safe default"},
        {"id": "R1", "text": "duplicate id", "q": [1]},
    ]}
    m = check_mold(found, CONVO, REQ)
    assert m["values"] == {"approval_limit": 300, "urgent_days": 3, "reply_signature": "Acme Billing",
                           "approval_channel": "#finance-approvals"}
    assert m["sources"]["approval_limit"] == {"persona": "omar", "q": 2, "question_id": "g1-01"}
    assert m["sources"]["urgent_days"]["default"] and "do not state it" in m["sources"]["urgent_days"]["reason"]
    assert m["sources"]["reply_signature"] == {"default": True, "reason": "nobody said; plain sign-off"}
    assert m["sources"]["approval_channel"]["default"]
    assert [r["id"] for r in m["rules"]] == ["R1", "R2"]
    assert m["rules"][0]["source"] == {"persona": "omar", "q": 2, "question_id": "g1-01", "also": [0]}
    assert len(m["decisions"]) == 4  # every default is recorded as a decision


def test_mold_has_the_halden_shape_and_policy_by_date() -> None:
    found = {"values": [v("approval_limit", 300, [2])], "rules": [{"id": "R1", "text": "Approve over $300.", "q": [2]}]}
    model = MoldModel(found)
    mold, call = asyncio.run(build_mold_by_model(model, "acme", REQ, CONVO, "o1", "conversations/acme/o1.jsonl"))
    assert mold["kind"] == "generic" and mold["version"] == 1 and mold["built_from"]["questions"] == 2
    assert call == {"stage": "mold", "model": "fake", "prompt_tokens": 1}
    assert "n=2 | omar was asked" in model.prompts[0] and "DATA" in model.prompts[0]
    assert policy_for(mold, "2026-12-18T10:00:00Z")["values"]["approval_limit"] == 300


def test_mold_with_no_rules_fails_the_order() -> None:
    with pytest.raises(MoldNotWritten):
        asyncio.run(build_mold_by_model(MoldModel(None), "acme", REQ, CONVO, "o1", "c.jsonl"))


def _v1() -> dict[str, Any]:
    found = {"values": [v("approval_limit", 300, [2])],
             "rules": [{"id": "R1", "text": "Credits over $300 wait for approval.", "q": [2]}]}
    return asyncio.run(build_mold_by_model(MoldModel(found), "acme", REQ, CONVO, "o1", "c.jsonl"))[0]


def test_change_adds_a_dated_policy_and_keeps_the_old_one() -> None:
    change = "From now on the approval limit drops to $150, and urgent disputes go to Nadia."
    found = {"values": [{"name": "approval_limit", "value": 150}, {"name": "bonus_pct", "value": 10}],
             "rules": [{"id": "R1", "text": "Credits over $150 wait for approval."},
                       {"id": "", "text": "Urgent disputes go to Nadia."}]}
    new, call = asyncio.run(change_by_model(MoldModel(found), _v1(), change, "c1", "2026-12-18T12:00:00Z"))
    assert new["version"] == 2 and call["stage"] == "change"
    assert policy_for(new, "2026-12-18T11:59:00Z")["values"]["approval_limit"] == 300  # before: old rule
    after = policy_for(new, "2026-12-18T12:00:00Z")
    assert after["values"]["approval_limit"] == 150
    assert "bonus_pct" not in after["values"]  # 10 is not in the change order: ignored, and recorded
    assert [r["text"] for r in after["rules"]] == ["Credits over $150 wait for approval.", "Urgent disputes go to Nadia."]
    assert new["changes"][0]["fields"] == ["approval_limit"] and new["changes"][0]["ignored"]


def test_change_not_understood() -> None:
    with pytest.raises(ChangeNotUnderstood):
        asyncio.run(change_by_model(MoldModel({"values": [], "rules": []}), _v1(), "Hello", "c1", "2026-12-18T12:00:00Z"))


def test_discovery_then_mold_end_to_end(tmp_path: Path) -> None:
    class Both(FakeModel):
        async def ask_json(self, prompt: str) -> dict[str, Any] | None:
            if "turn a discovery conversation into the mold" in prompt:
                return {"values": [v("approval_limit", 300, [2])],
                        "rules": [{"id": "R1", "text": "Approve over $300.", "q": [2]}], "_model": {"model": "fake"}}
            return await super().ask_json(prompt)

    world = FakeWorld()
    path, calls = asyncio.run(discover_unknown_mold(
        world, Both([q("omar", "Approval limit?")], []), ORDER, tmp_path))
    mold = load_mold(path)
    assert path == tmp_path / "products/acme/mold.yaml"
    assert mold["built_from"]["conversation"] == "conversations/acme/o1.jsonl"
    assert [c.get("round") or c.get("stage") for c in calls] == ["g1", "g2", "mold"]
