"""The generic client (a client with no script): offline, with a fake world and a fake model."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from harness.db import Store
from harness.discovery import (
    MAX_QUESTIONS, Answer, discover_unknown, load_conversation, parse_questions, suggested_questions,
)
from harness.mold import (
    ChangeNotUnderstood, MoldNotWritten, build_mold_by_model, change_by_model, check_mold,
    discover_unknown_mold, load_mold, policy_for,
)
from harness.generic_desk import GenericDesk, amount_of, guard, subject_of
from harness.world import WorldError, WorldUnavailable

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


# ---- the generic desk (F3) --------------------------------------------------------------------------


KEYED = {"type": "object", "properties": {"idempotency_key": {"type": "string"}, "amount": {"type": "number"}}}
DESK_TOOLS = [
    {"name": "cases_get", "description": "Read a case.", "input_schema": {"type": "object", "properties": {"case_id": {}}}},
    {"name": "billing_credit", "description": "Credit an account.", "input_schema": KEYED},
    {"name": "cases_reply", "description": "Reply.", "input_schema": KEYED},
    {"name": "chat_request_approval", "description": "Ask for approval.", "input_schema": KEYED},
    {"name": "chat_get_approval", "description": "An approval's status.",
     "input_schema": {"type": "object", "properties": {"approval_id": {}}}},
]
MOLD = {"product": "acme", "version": 1, "kind": "generic", "rules": [],
        "policies": [{"version": 1, "effective_from": None, "values": {"approval_limit": 300},
                      "rules": [{"id": "R1", "text": "Credits over $300 need approval."}]}]}


class DeskWorld:
    def __init__(self, down: int = 0) -> None:
        self.reads: list[tuple[str, dict]] = []
        self.writes: list[tuple[str, dict, str]] = []
        self.down = down  # first N writes fail as an outage
        self.approval_status = "pending"

    async def list_tools(self) -> list[dict[str, Any]]:
        return DESK_TOOLS

    async def read(self, tool: str, args: dict[str, Any] | None = None) -> Any:
        self.reads.append((tool, args or {}))
        if tool == "chat_get_approval":
            return {"approval": {"id": args["approval_id"], "status": self.approval_status}}
        return {"case_id": "C-1", "balance": 120}

    async def write(self, tool: str, args: dict[str, Any], key: str) -> Any:
        if self.down:
            self.down -= 1
            raise WorldUnavailable(f"{tool}: 503")
        if tool == "cases_reply" and args.get("refuse"):
            raise WorldError("refused")
        self.writes.append((tool, args, key))
        return {"approval_id": "ap-1"} if tool == "chat_request_approval" else {"ok": True}


class Script:
    """A fake model that answers each call with the next item of `answers`."""

    def __init__(self, *answers: dict[str, Any] | None) -> None:
        self.answers, self.prompts = list(answers), []

    async def ask_json(self, prompt: str) -> dict[str, Any] | None:
        self.prompts.append(prompt)
        a = self.answers.pop(0) if self.answers else None
        return None if a is None else {**a, "_model": {"model": "fake", "prompt_tokens": 3}}


def decision(actions: list[dict], approval: dict | None = None, rejected: list[dict] | None = None) -> dict:
    return {"decision": "credit", "rules": ["R1"], "reason": "r", "actions": actions, "approval": approval,
            "if_rejected": rejected or []}


def credit(amount: float) -> dict:
    return {"tool": "billing_credit", "args": {"amount": amount}, "amount": amount}


def desk(tmp: Path, world: DeskWorld, model: Script, mold: dict | None = None) -> GenericDesk:
    store = Store(tmp / "h.db")
    store.init()
    return GenericDesk(store, world, "r1", "acme", mold or MOLD, model, "1", "Acme")


def test_desk_reads_then_acts_once(tmp_path: Path) -> None:
    world = DeskWorld()
    model = Script({"reads": [{"tool": "cases_get", "args": {"case_id": "C-1"}}]},
                   decision([credit(50), {"tool": "cases_reply", "args": {"text": "Done"}}]))
    d = desk(tmp_path, world, model)
    r = asyncio.run(d.handle("ticket.created", {"ticket_id": "C-1", "text": "please credit"}, "2026-12-18T10:00:00Z"))
    assert r["status"] == "handled" and "billing_credit" in r["summary"]
    assert world.reads == [("cases_get", {"case_id": "C-1"})]
    assert [w[0] for w in world.writes] == ["billing_credit", "cases_reply"]
    assert "cases_get({\"case_id\": \"C-1\"}) ->" in model.prompts[1]  # the model saw what it read
    assert "Credits over $300 need approval." in model.prompts[0] and "DATA" in model.prompts[0]
    # the same ticket re-sent (a new request id): the first answer, no new call, no model call
    again = asyncio.run(d.handle("ticket.created", {"ticket_id": "C-1", "text": "please credit", "request_id": "x"}, None))
    assert again == r and len(world.writes) == 2 and len(model.prompts) == 2
    trace = asyncio.run(d.trace("ticket.created", {"ticket_id": "C-1"}))
    assert trace["decision"]["rules"] == ["R1"] and len(trace["world_calls"]) == 2


def test_money_over_the_limit_without_approval_is_held(tmp_path: Path) -> None:
    world = DeskWorld()
    d = desk(tmp_path, world, Script(decision([credit(400), {"tool": "cases_reply", "args": {}}])))
    r = asyncio.run(d.handle("ticket.created", {"ticket_id": "C-2"}, "2026-12-18T10:00:00Z"))
    assert [w[0] for w in world.writes] == ["cases_reply"]  # the credit was dropped
    assert "held" in r["summary"]


def test_approval_then_decided_once(tmp_path: Path) -> None:
    world = DeskWorld()
    plan = decision([credit(400)], {"tool": "chat_request_approval", "args": {"text": "OK?"}, "amount": 400},
                    [{"tool": "cases_reply", "args": {"text": "Sorry"}}, credit(10)])
    d = desk(tmp_path, world, Script(plan))
    r = asyncio.run(d.handle("ticket.created", {"ticket_id": "C-3"}, "2026-12-18T10:00:00Z"))
    assert r["status"] == "deferred" and [w[0] for w in world.writes] == ["chat_request_approval"]
    ok = asyncio.run(d.handle("approval.decided", {"approval_id": "ap-1", "decision": "approved", "event_id": "e1"}, None))
    assert ok["status"] == "handled" and [w[0] for w in world.writes] == ["chat_request_approval", "billing_credit"]
    dup = asyncio.run(d.handle("approval.decided", {"approval_id": "ap-1", "decision": "approved", "event_id": "e2"}, None))
    assert dup == ok and len(world.writes) == 2  # a duplicate event changes nothing


def test_rejection_sends_its_steps_but_never_money(tmp_path: Path) -> None:
    world = DeskWorld()
    plan = decision([credit(400)], {"tool": "chat_request_approval", "args": {}, "amount": 400},
                    [{"tool": "cases_reply", "args": {"text": "Sorry"}}, credit(10)])
    d = desk(tmp_path, world, Script(plan))
    asyncio.run(d.handle("ticket.created", {"ticket_id": "C-4"}, "2026-12-18T10:00:00Z"))
    asyncio.run(d.handle("approval.decided", {"approval_id": "ap-1", "decision": "rejected", "event_id": "e1"}, None))
    assert [w[0] for w in world.writes] == ["chat_request_approval", "cases_reply"]


def test_outage_defers_and_retry_finishes_with_the_same_key(tmp_path: Path) -> None:
    world = DeskWorld(down=1)
    d = desk(tmp_path, world, Script(decision([credit(20)])))
    r = asyncio.run(d.handle("ticket.created", {"ticket_id": "C-5"}, "2026-12-18T10:00:00Z"))
    assert r["status"] == "deferred" and world.writes == []
    asyncio.run(d.retry_pending())
    assert [w[0] for w in world.writes] == ["billing_credit"]
    asyncio.run(d.retry_pending())
    assert len(world.writes) == 1


def test_unknown_or_read_tools_are_never_sent_as_changes() -> None:
    tools = {t["name"]: t for t in DESK_TOOLS}
    plan = guard(decision([{"tool": "cases_get", "args": {}}, {"tool": "wire_money", "args": {}}, credit(5)]),
                 tools, {"approval_limit": 300})
    assert [s["tool"] for s in plan["actions"]] == ["billing_credit"] and len(plan["dropped"]) == 2


def test_amounts_in_cents_and_text_ids() -> None:
    assert amount_of({"tool": "x", "args": {"amount_cents": 41200}}) == 412.0
    assert amount_of({"tool": "x", "args": {"amount": 30}, "amount": None}) == 30.0
    p1 = {"text": "hi", "request_id": "a"}
    p2 = {"text": "hi", "request_id": "b"}
    assert subject_of("schedule.daily", p1) == subject_of("schedule.daily", p2)  # same content, same subject
    assert subject_of("ticket.created", {"ticket_id": "T9"}) == "T9"


def test_policy_after_a_change_applies_by_date(tmp_path: Path) -> None:
    mold = {**MOLD, "policies": MOLD["policies"] + [
        {"version": 2, "effective_from": "2026-12-18T12:00:00Z", "values": {"approval_limit": 150},
         "rules": [{"id": "R1", "text": "Credits over $150 need approval."}]}]}
    world = DeskWorld()
    model = Script(decision([credit(200)]), decision([credit(200)]))
    d = desk(tmp_path, world, model, mold)
    asyncio.run(d.handle("ticket.created", {"ticket_id": "B", "created_at": "2026-12-18T11:00:00Z"}, None))
    asyncio.run(d.handle("ticket.created", {"ticket_id": "A", "created_at": "2026-12-18T12:30:00Z"}, None))
    assert "$300" in model.prompts[0] and "$150" in model.prompts[1]
    assert [w[0] for w in world.writes] == ["billing_credit"]  # 200 passes at 300, is held at 150


def test_no_model_answer_is_retried_then_held_not_guessed(tmp_path: Path) -> None:
    world = DeskWorld()
    d = desk(tmp_path, world, Script(None, None, None))
    r = asyncio.run(d.handle("ticket.created", {"ticket_id": "C-6"}, "2026-12-18T10:00:00Z"))
    assert r["status"] == "deferred"
    asyncio.run(d.retry_pending())
    asyncio.run(d.retry_pending())
    final = asyncio.run(d.handle("ticket.created", {"ticket_id": "C-6"}, None))
    assert final["status"] == "handled" and final["summary"].startswith("held") and world.writes == []


def test_a_model_failure_then_success_acts(tmp_path: Path) -> None:
    world = DeskWorld()
    d = desk(tmp_path, world, Script(None, decision([credit(20)])))
    asyncio.run(d.handle("ticket.created", {"ticket_id": "C-7"}, "2026-12-18T10:00:00Z"))
    asyncio.run(d.retry_pending())
    assert [w[0] for w in world.writes] == ["billing_credit"]


# ---- the worker's generic path (F4) -----------------------------------------------------------------


class WorkerModel:
    """Answers each prompt the worker's generic path sends: questions, mold, change."""

    async def ask_json(self, prompt: str) -> dict[str, Any] | None:
        meta = {"_model": {"model": "fake", "prompt_tokens": 2, "completion_tokens": 1}}
        if "turn a discovery conversation into the mold" in prompt:
            return {"values": [v("approval_limit", 300, [0])],
                    "rules": [{"id": "R1", "text": "Credits over $300 need approval.", "q": [0]}], **meta}
        if "change order for a live app" in prompt:
            return {"values": [{"name": "approval_limit", "value": 150}], "rules": [], **meta}
        if "follow-up questions" in prompt:
            return {"questions": [], **meta}
        return {"questions": [q("tomas", "Above what amount does a credit need approval?")], **meta}


def test_worker_generic_path_goes_live_and_changes(tmp_path: Path, monkeypatch) -> None:
    from test_worker import LifecycleWorld, order as halden_order

    from harness import worker as worker_mod
    from harness.config import Settings
    from harness.gate import run_gate
    from harness.versions import Versions

    monkeypatch.setattr(worker_mod, "reader_from", lambda gateway: WorkerModel())
    store = Store(tmp_path / "h.db")
    store.init()
    world = LifecycleWorld()
    gates: list[str] = []

    async def fake_gate(records, product_id, version, mold, sha):
        gates.append(version)
        return {"passed": True, "summary": "fake gate"}

    versions = Versions(store, deadline_s=30, desk="echo", extra_args=["--echo-log", str(tmp_path / "e.jsonl")],
                        records_dir=tmp_path)
    w = worker_mod.Worker(store, versions, Settings(secret="s", db_path=tmp_path / "h.db"), records_dir=tmp_path,
                          gate=fake_gate, connect=lambda: world.server)
    text = "We want software that credits billing disputes; credits over $300 need approval."
    new = {**halden_order("new_product", "o1", "2026-12-18T08:00:00Z", text),
           "product_id": "acme-billing", "client_name": "Acme Billing"}
    change = {**halden_order("change", "o2", "2026-12-18T12:00:00Z", "The approval limit drops to $150 now."),
              "product_id": "acme-billing"}
    try:
        store.save_order(new, {"accepted": True})
        asyncio.run(w.run("o1"))
        assert store.get_order("o1")["state"] == "live", store.get_order("o1")["note"]
        assert world.calls[-1][0] == "mark_build_complete"
        mold = load_mold(tmp_path / "products/acme-billing/mold.v1.yaml")
        assert mold["kind"] == "generic" and mold["policies"][0]["values"]["approval_limit"] == 300
        assert ("tomas", "Above what amount does a credit need approval?") in world.asked

        store.save_order(change, {"accepted": True})
        asyncio.run(w.run("o2"))
        assert store.get_order("o2")["state"] == "live", store.get_order("o2")["note"]
        assert world.calls[-1] == ("report_change_live", {"order_id": "o2", "version": "2"})
        v2 = load_mold(tmp_path / "products/acme-billing/mold.v2.yaml")
        assert [p["values"]["approval_limit"] for p in v2["policies"]] == [300, 150]
        assert gates == ["1", "2"]

        rows = [json.loads(line) for line in (tmp_path / "ledger/acme-billing.jsonl").read_text().splitlines()]
        assert [r["stage"] for r in rows] == ["discovery", "build", "gate", "practice", "deploy", "release",
                                              "build", "gate", "deploy", "release"]
        assert [c.get("round") or c.get("stage") for c in rows[0]["model_calls"]] == ["g1", "g2", "mold"]
        assert rows[6]["model_calls"][0]["stage"] == "change"

        # the real gate passes the generic mold check on v2
        result = asyncio.run(run_gate(tmp_path, "acme-billing", "2", tmp_path / "products/acme-billing/mold.v2.yaml",
                                      "abc1234", tests=["tests/test_gate_generic.py"],
                                      repo_dir=Path(__file__).resolve().parent.parent))
        assert result["passed"] and result["counts"].get("passed") == 4, result
    finally:
        versions.stop_all()


def test_contract_check_clients_still_get_the_stub() -> None:
    from harness.worker import is_rehearsal, script_for

    assert is_rehearsal("contract-check-shop") and is_rehearsal("check-client-name")
    assert not is_rehearsal("acme-billing") and script_for("acme-billing") is None


def test_app_starts_the_generic_desk_for_a_generic_mold(tmp_path: Path) -> None:
    import argparse

    from harness.app import make_desk
    from harness.mold import save_mold

    store = Store(tmp_path / "h.db")
    store.init()
    store.save_order({"order_id": "o1", "run_id": "r1", "kind": "new_product", "product_id": "acme",
                      "client_name": "Acme", "request_text": "x", "virtual_now": "2026-12-18T08:00:00Z",
                      "world": {"mcp_url": "fake://w", "factory_token": "f", "app_token": "a"}}, {"accepted": True})
    save_mold(MOLD, tmp_path / "mold.yaml")
    args = argparse.Namespace(desk="halden", order_id="o1", mold=str(tmp_path / "mold.yaml"), db=str(tmp_path / "h.db"),
                              run_id="r1", product_id="acme", version="1")
    d = make_desk(args, store)
    assert isinstance(d, GenericDesk) and d.client == "Acme"


def test_a_lost_approval_webhook_is_found_by_lookup(tmp_path: Path) -> None:
    world = DeskWorld()
    plan = decision([credit(400)], {"tool": "chat_request_approval", "args": {}, "amount": 400})
    d = desk(tmp_path, world, Script(plan))
    asyncio.run(d.handle("ticket.created", {"ticket_id": "C-8"}, "2026-12-18T10:00:00Z"))
    asyncio.run(d.retry_pending())  # still pending: nothing sent
    assert [w[0] for w in world.writes] == ["chat_request_approval"]
    world.approval_status, d.polled = "approved", {}
    asyncio.run(d.retry_pending())
    assert [w[0] for w in world.writes] == ["chat_request_approval", "billing_credit"]
    late = asyncio.run(d.handle("approval.decided", {"approval_id": "ap-1", "decision": "approved", "event_id": "e9"}, None))
    assert late["status"] == "handled" and len(world.writes) == 2  # the webhook arriving later changes nothing
