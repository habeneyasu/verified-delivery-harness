"""Order worker tests: new_product and change, end to end against a fake world.

Discovery talks to fake personas (test_discovery); versions are real
processes running the echo desk; the gate is faked here, and run_gate itself
is tested at the bottom against molds discovery really wrote.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from test_discovery import CHANGE, WORLD, FakeWorld, discover

from harness.config import Settings
from harness.db import Store
from harness.gate import run_gate
from harness.halden_trail.script import change_fields
from harness.mold import change_mold, load_mold, save_mold
from harness.versions import Versions
from harness.worker import Worker

REPO = Path(__file__).resolve().parent.parent


def order(kind: str, oid: str, now: str, text: str = "We sell outdoor gear online...") -> dict[str, Any]:
    return {"order_id": oid, "run_id": "run-1", "kind": kind, "product_id": "halden-trail", "client_name": "Halden Trail",
            "request_text": text, "world": WORLD, "virtual_now": now, "model_gateway": None}


class LifecycleWorld(FakeWorld):
    """The discovery fake plus the factory's lifecycle tools."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, dict[str, Any]]] = []

        @self.server.tool()
        def practice_reset() -> str:
            self.calls.append(("practice_reset", {}))
            return "reset"

        @self.server.tool()
        def mark_build_complete(order_id: str, release: dict[str, Any]) -> str:
            self.calls.append(("mark_build_complete", {"order_id": order_id, "release": release}))
            return "ok"

        @self.server.tool()
        def report_change_live(order_id: str, version: str, commit_sha: str) -> str:
            self.calls.append(("report_change_live", {"order_id": order_id, "version": version}))
            return "ok"


@pytest.fixture
def env(tmp_path: Path):
    store = Store(tmp_path / "h.db")
    store.init()
    world = LifecycleWorld()
    gates: list[tuple[str, dict]] = []

    async def fake_gate(records, product_id, version, mold, sha):
        gates.append((version, load_mold(Path(mold))))
        return {"passed": True, "summary": "fake gate"}

    versions = Versions(store, deadline_s=30, desk="echo", extra_args=["--echo-log", str(tmp_path / "echo.jsonl")],
                        records_dir=tmp_path)
    worker = Worker(store, versions, Settings(secret="s", db_path=tmp_path / "h.db"), records_dir=tmp_path,
                    gate=fake_gate, connect=lambda: world.server)
    yield store, world, versions, worker, gates, tmp_path
    versions.stop_all()


def ledger(tmp: Path) -> list[str]:
    return [json.loads(line)["stage"] for line in (tmp / "ledger" / "halden-trail.jsonl").read_text().splitlines()]


def test_new_product_then_change_goes_live_with_records(env) -> None:
    store, world, versions, worker, gates, tmp = env

    async def scenario() -> None:
        store.save_order(order("new_product", "o1", "2026-12-14T08:00:00Z"), {"accepted": True})
        await worker.run("o1")
        o1 = store.get_order("o1")
        assert o1["state"] == "live", o1["note"]
        assert o1["release"]["version"] == "1" and o1["release"]["commit_sha"]
        assert [c[0] for c in world.calls] == ["practice_reset", "practice_reset", "mark_build_complete"]
        assert store.version_get("run-1", "halden-trail")["version"] == "1"
        assert (tmp / "products/halden-trail/mold.v1.yaml").exists()
        assert len(list((tmp / "conversations/halden-trail").glob("*.jsonl"))) == 1

        r = await versions.route("run-1", "halden-trail", "req-1", "ticket.created", None, {"request_id": "req-1"})
        assert (r.status, r.served_by_version) == ("handled", "1")

        store.save_order(order("change", "o2", "2026-12-15T10:00:00Z", CHANGE), {"accepted": True})
        await worker.run("o2")
        o2 = store.get_order("o2")
        assert o2["state"] == "live", o2["note"]
        assert world.calls[-1] == ("report_change_live", {"order_id": "o2", "version": "2"})
        assert store.version_get("run-1", "halden-trail")["version"] == "2"
        v2 = load_mold(tmp / "products/halden-trail/mold.v2.yaml")
        assert [p["effective_from"] for p in v2["policies"]] == [None, "2026-12-15T10:00:00Z"]
        assert len(load_mold(tmp / "products/halden-trail/mold.v1.yaml")["policies"]) == 1  # v1's copy untouched

        r = await versions.route("run-1", "halden-trail", "req-2", "ticket.created", None, {"request_id": "req-2"})
        assert r.served_by_version == "2"
        for _ in range(100):  # v1 drains and stops in the background
            if store.version_get("run-1", "halden-trail", "1")["stopped_at"]:
                break
            await asyncio.sleep(0.1)
        assert store.version_get("run-1", "halden-trail", "1")["stopped_at"]

    asyncio.run(scenario())
    assert [g[0] for g in gates] == ["1", "2"]
    assert ledger(tmp) == ["discovery", "build", "gate", "practice", "deploy", "release",
                           "build", "gate", "deploy", "release"]
    rows = [json.loads(line) for line in (tmp / "deliveries/run-1.jsonl").read_text().splitlines()]
    assert [(r["request_id"], r["version"], r["status"]) for r in rows] == [("req-1", "1", "handled"), ("req-2", "2", "handled")]
    caps = [json.loads(line) for line in (tmp / "captures.jsonl").read_text().splitlines()]
    assert [c["kind"] for c in caps] == ["world_tools_factory", "world_tools_app", "view"] * 2
    assert "mark_build_complete" in [t["name"] for t in caps[0]["data"]["result"]]
    assert "input_schema" in caps[0]["data"]["result"][0]
    releases = (tmp / "RELEASES.md").read_text()
    assert releases.count("| halden-trail | 1 |") == 1 and releases.count("| halden-trail | 2 |") == 1


def test_failed_gate_releases_nothing(env) -> None:
    store, world, versions, worker, gates, tmp = env
    worker.gate = _failing_gate
    store.save_order(order("new_product", "o1", "2026-12-14T08:00:00Z"), {"accepted": True})
    asyncio.run(worker.run("o1"))
    o1 = store.get_order("o1")
    assert o1["state"] == "failed" and "gate failed" in o1["note"]
    assert store.version_get("run-1", "halden-trail") is None
    assert "mark_build_complete" not in [c[0] for c in world.calls]
    assert not (tmp / "RELEASES.md").exists()
    assert ledger(tmp)[-1] == "failed"


async def _failing_gate(records, product_id, version, mold, sha):
    return {"passed": False, "summary": "1 failed, 16 passed"}


def test_change_without_a_live_version_fails(env) -> None:
    store, world, versions, worker, gates, tmp = env
    store.save_order(order("change", "o2", "2026-12-15T10:00:00Z", CHANGE), {"accepted": True})
    asyncio.run(worker.run("o2"))
    assert store.get_order("o2")["state"] == "failed"
    assert "report_change_live" not in [c[0] for c in world.calls]


# ---- the real gate on molds discovery wrote ------------------------------------------------


def gate(tmp: Path, version: str, mold: Path) -> dict[str, Any]:
    return asyncio.run(run_gate(tmp, "halden-trail", version, mold, "sha-test", tests=["tests/test_gate_mold.py"],
                                repo_dir=REPO))


def test_gate_passes_the_brief_examples_on_discovered_molds(tmp_path: Path) -> None:
    _, path = discover(tmp_path)
    v1 = gate(tmp_path, "1", path)
    assert v1["passed"], v1["failures"]
    assert v1["counts"]["passed"] == 17 and v1["counts"]["skipped"] == 3  # no change yet
    assert json.loads((tmp_path / "gate/halden-trail/v1.json").read_text())["commit_sha"] == "sha-test"

    change_mold(path, {"order_id": "o2", "request_text": CHANGE, "virtual_now": "2026-12-15T10:00:00Z"},
                change_fields(2026))
    v2 = gate(tmp_path, "2", path)
    assert v2["passed"], v2["failures"]
    assert v2["counts"]["passed"] == 20


def test_gate_fails_when_discovery_read_a_value_wrongly(tmp_path: Path) -> None:
    _, path = discover(tmp_path)
    mold = load_mold(path)
    mold["policies"][0]["values"]["label_fee"] = "10.00"  # as if the answer had been misread
    save_mold(mold, path)
    result = gate(tmp_path, "1", path)
    assert not result["passed"]
    assert any("test_e1_" in f for f in result["failures"])


def test_captures_never_hold_tokens() -> None:
    from harness.capture import redact

    found = redact({"world": {"mcp_url": "u", "factory_token": "f", "app_token": "a"},
                    "model_gateway": {"api_key": "k", "base_url": "b"}, "payload": [{"secret": "s", "text": "hi"}]})
    assert found == {"world": {"mcp_url": "u", "factory_token": "<redacted>", "app_token": "<redacted>"},
                     "model_gateway": {"api_key": "<redacted>", "base_url": "b"},
                     "payload": [{"secret": "<redacted>", "text": "hi"}]}


def test_rehearsal_order_deploys_a_stub_and_sends_a_full_release(tmp_path: Path) -> None:
    """A client with no discovery script (the contract check): stub v1, mark_build_complete, change -> v2."""
    store = Store(tmp_path / "h.db")
    store.init()
    world = LifecycleWorld()
    versions = Versions(store, deadline_s=30, records_dir=tmp_path)
    settings = Settings(secret="s", db_path=tmp_path / "h.db", extra_hosts=("abc.trycloudflare.com",))
    worker = Worker(store, versions, settings, records_dir=tmp_path, gate=_failing_gate, connect=lambda: world.server)
    shop = {**order("new_product", "c1", "2026-01-05T09:00:00Z"), "product_id": "contract-check-shop"}
    try:
        store.save_order(shop, {"accepted": True})
        asyncio.run(worker.run("c1"))
        assert store.get_order("c1")["state"] == "live", store.get_order("c1")["note"]
        name, args = world.calls[-1]
        assert name == "mark_build_complete"
        rel = args["release"]
        assert rel["webhook_url"] == "https://abc.trycloudflare.com/webhooks/contract-check-shop"
        assert rel["endpoints"]["health"] == "https://abc.trycloudflare.com/health"
        assert None not in rel.values()

        store.save_order({**shop, "order_id": "c2", "kind": "change"}, {"accepted": True})
        asyncio.run(worker.run("c2"))
        assert store.get_order("c2")["state"] == "live"
        assert world.calls[-1][0] == "report_change_live" and world.calls[-1][1]["version"] == "2"
    finally:
        versions.stop_all()


def test_hold_waits_for_the_go_file(tmp_path: Path) -> None:
    store = Store(tmp_path / "h.db")
    store.init()
    settings = Settings(secret="s", db_path=tmp_path / "h.db", hold_before_deploy=True, hold_max_s=20)
    worker = Worker(store, Versions(store), settings, records_dir=tmp_path)
    o = order("new_product", "o1", "2026-12-14T08:00:00Z")
    store.save_order(o, {"accepted": True})

    async def scenario() -> float:
        task = asyncio.create_task(worker._hold(store.get_order("o1")))
        await asyncio.sleep(2.5)
        assert not task.done() and "hold" in store.get_order("o1")["stage"]
        (tmp_path / "GO").touch()
        started = asyncio.get_running_loop().time()
        await asyncio.wait_for(task, 5)
        return asyncio.get_running_loop().time() - started

    assert asyncio.run(scenario()) < 3
    assert ledger(tmp_path)[-2:] == ["hold", "hold_released"]


def test_retry_file_reruns_only_failed_orders(tmp_path: Path) -> None:
    store = Store(tmp_path / "h.db")
    store.init()
    worker = Worker(store, Versions(store), Settings(secret="s", db_path=tmp_path / "h.db"), records_dir=tmp_path)
    for oid, state in (("o-failed", "failed"), ("o-live", "live")):
        store.save_order(order("new_product", oid, "2026-12-14T08:00:00Z"), {"accepted": True})
        store.update_order(oid, state, state)
    (tmp_path / "RETRY").write_text("o-failed\no-live\nunknown\n")
    submitted: list[str] = []
    worker.submit = submitted.append  # type: ignore[method-assign]
    assert worker.resume_marked() == ["o-failed"] and submitted == ["o-failed"]
    assert not (tmp_path / "RETRY").exists() and worker.resume_marked() == []


def test_delivery_during_a_change_is_deferred_and_finished_after_it_goes_live(tmp_path: Path) -> None:
    """Run 1, TK-120: a ticket dated after the change reached v1 while v2 was being built."""
    from harness.front_door import DeliverResult

    store = Store(tmp_path / "h.db")
    store.init()
    store.save_order(order("change", "c1", "2026-12-14T20:00:00Z"), {"accepted": True})
    store.update_order("c1", "building", "building")
    v = Versions(store, change_wait_s=10)
    sent: list[str] = []

    async def fake_route_now(run_id, product_id, request_id, kind, virtual_now, payload, release=True):
        sent.append(request_id)
        return DeliverResult(request_id=request_id, status="handled", served_by_version="2", summary="ok")

    v._route_now = fake_route_now  # type: ignore[method-assign]
    store.version_get = lambda run_id, pid: {"version": "1"}  # type: ignore[method-assign]

    async def scenario():
        r = await v.route("run-1", "halden-trail", "TK-120", "ticket.created", None, {"ticket_id": "TK-120"})
        assert r.status == "deferred" and sent == []
        await asyncio.sleep(1.2)
        assert sent == []  # still building: held
        store.update_order("c1", "live", "live")
        await asyncio.sleep(1.0)
        assert sent == ["TK-120"]  # finished by the new version
        r2 = await v.route("run-1", "halden-trail", "TK-121", "ticket.created", None, {})
        assert r2.status == "handled"  # no change in flight: straight through

    asyncio.run(scenario())
