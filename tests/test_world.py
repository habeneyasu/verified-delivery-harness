"""World client tests against a fake world (an in-process MCP server)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from harness.db import Store
from harness.world import GuardError, Outbox, WorldClient, WorldError, WorldUnavailable, idempotency_key

WORLD = {"mcp_url": "fake://world", "factory_token": "f-tok", "app_token": "a-tok"}


class FakeWorld:
    """Records every call; refunds are de-duplicated by idempotency key, like the real world."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.refunds: dict[str, float] = {}  # key -> amount
        self.fail_next = 0  # how many calls answer "503" before succeeding
        server = MCPServer(name="fake-world")

        @server.tool()
        def view() -> dict[str, Any]:
            self.calls.append(("view", {}))
            return {"virtual_now": "2026-12-14T09:00:00Z"}

        @server.tool()
        def ask_person(persona_id: str, question: str) -> str:
            self.calls.append(("ask_person", {"persona_id": persona_id}))
            return "R10: $250."

        @server.tool()
        def payments_refund(order_id: str, line_id: str, amount: float, idempotency_key: str) -> dict[str, Any]:
            self.calls.append(("payments_refund", {"amount": amount, "key": idempotency_key}))
            if self.fail_next > 0:
                self.fail_next -= 1
                raise ToolError("503 Service Unavailable")
            if amount > 1000:
                raise ToolError("refund exceeds the line's remaining paid amount")
            self.refunds.setdefault(idempotency_key, amount)
            return {"refund_id": f"rf-{idempotency_key[:6]}", "amount": self.refunds[idempotency_key]}

        self.server = server

    def client(self, role: str = "app", kill: bool = False) -> WorldClient:
        return WorldClient(WORLD, role, kill_switch=lambda: kill, backoff_s=(0, 0, 0), connect=lambda: self.server)


def run(coro):
    return asyncio.run(coro)


REFUND = {"order_id": "HT-1", "line_id": "L1", "amount": 172.0}


def test_key_is_stable_and_specific() -> None:
    k = idempotency_key("run-1", "halden-trail", "T1", "L1", "refund")
    assert k == idempotency_key("run-1", "halden-trail", "T1", "L1", "refund")
    others = {
        idempotency_key("run-2", "halden-trail", "T1", "L1", "refund"),
        idempotency_key("run-1", "halden-trail", "T1", "L2", "refund"),
        idempotency_key("run-1", "halden-trail", "T1", "L1", "reply"),
        idempotency_key("run-1", "halden-trail", "T2", "L1", "refund"),
    }
    assert k not in others and len(others) == 4


def test_reads_return_the_worlds_answer() -> None:
    assert run(FakeWorld().client().read("view"))["virtual_now"] == "2026-12-14T09:00:00Z"


def test_app_token_cannot_call_factory_tools() -> None:
    w = FakeWorld()
    with pytest.raises(GuardError):
        run(w.client("app").read("ask_person", {"persona_id": "tomas", "question": "?"}))
    answer = run(w.client("factory").read("ask_person", {"persona_id": "tomas", "question": "?"}))
    assert answer == {"result": "R10: $250."}  # the SDK wraps a plain-text answer
    assert w.calls == [("ask_person", {"persona_id": "tomas"})]  # the refused call never reached the world


def test_client_picks_its_token_and_never_shows_it() -> None:
    w = FakeWorld()
    assert w.client("app")._token == "a-tok" and w.client("factory")._token == "f-tok"
    assert "tok" not in repr(w.client("app"))


def test_write_sends_the_key_and_needs_one() -> None:
    w = FakeWorld()
    run(w.client().write("payments_refund", REFUND, key="k1"))
    assert w.calls[-1] == ("payments_refund", {"amount": 172.0, "key": "k1"})
    with pytest.raises(GuardError):
        run(w.client().write("payments_refund", REFUND, key=""))


def test_kill_switch_blocks_writes_but_not_reads() -> None:
    w = FakeWorld()
    with pytest.raises(GuardError):
        run(w.client(kill=True).write("payments_refund", REFUND, key="k1"))
    assert run(w.client(kill=True).read("view"))
    assert all(name != "payments_refund" for name, _ in w.calls)


def test_503_is_retried_with_the_same_key() -> None:
    w = FakeWorld()
    w.fail_next = 2
    assert run(w.client().write("payments_refund", REFUND, key="k1"))["amount"] == 172.0
    keys = [args["key"] for name, args in w.calls if name == "payments_refund"]
    assert keys == ["k1", "k1", "k1"] and w.refunds == {"k1": 172.0}


def test_still_503_after_three_retries_raises_unavailable() -> None:
    w = FakeWorld()
    w.fail_next = 10
    with pytest.raises(WorldUnavailable):
        run(w.client().write("payments_refund", REFUND, key="k1"))
    assert len(w.calls) == 4  # first attempt + 3 retries


def test_a_refusal_is_not_retried() -> None:
    w = FakeWorld()
    with pytest.raises(WorldError) as err:
        run(w.client().write("payments_refund", {**REFUND, "amount": 5000.0}, key="k1"))
    assert not isinstance(err.value, WorldUnavailable) and len(w.calls) == 1


@pytest.fixture
def store(tmp_path: Path) -> Store:
    s = Store(tmp_path / "h.db")
    s.init()
    return s


def test_outbox_sends_a_step_once(store: Store) -> None:
    w = FakeWorld()
    box = Outbox(store, w.client(), "run-1")
    first = run(box.do("T1", "refund", "payments_refund", REFUND, key="k1"))
    again = run(box.do("T1", "refund", "payments_refund", REFUND, key="k1"))  # duplicate event / re-sent request
    assert first == again
    assert len(w.calls) == 1 and store.outbox_pending("run-1") == []


def test_outbox_keeps_a_failed_step_and_resume_finishes_it(store: Store) -> None:
    w = FakeWorld()
    w.fail_next = 10  # the outage
    box = Outbox(store, w.client(), "run-1")
    with pytest.raises(WorldUnavailable):
        run(box.do("T1", "refund", "payments_refund", REFUND, key="k1"))
    assert [r["step"] for r in store.outbox_pending("run-1")] == ["refund"]
    w.fail_next = 0  # outage over
    assert run(box.resume()) == 1
    assert store.outbox_pending("run-1") == [] and w.refunds == {"k1": 172.0}


def test_crash_between_send_and_done_resumes_with_the_same_key(store: Store) -> None:
    w = FakeWorld()
    # The step was saved and sent, then the process died before marking it done.
    store.outbox_add("run-1", "k1", "T1", "refund", {"tool": "payments_refund", "args": REFUND})
    run(w.client().write("payments_refund", REFUND, key="k1"))
    run(Outbox(store, w.client(), "run-1").resume())  # after restart
    keys = [args["key"] for name, args in w.calls if name == "payments_refund"]
    assert keys == ["k1", "k1"] and w.refunds == {"k1": 172.0}  # sent twice, paid once


def test_world_envelopes_are_unwrapped_and_service_errors_raise() -> None:
    from harness.world import unwrap

    assert unwrap({"ok": True, "data": {"run": 1}}) == ({"run": 1}, None)
    assert unwrap({"ok": True, "data": {"status": "ok", "replayed": True, "response": {"ticket_ids": ["t1"]}}}) == (
        {"ticket_ids": ["t1"]}, None)
    assert unwrap({"status": "error", "replayed": False, "response": {"error": "exceeds_remaining"}}) == (
        None, "exceeds_remaining")
    assert unwrap({"ok": False, "error": "forbidden"}) == (None, "forbidden")
    assert unwrap("plain text") == ("plain text", None)
