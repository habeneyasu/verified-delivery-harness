"""End-to-end tests: real uvicorn server, the MCP SDK client, every request signed."""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from harness.config import Settings
from harness.front_door import DeliverResult, build_app
from harness.security import sign, sign_webhook

SECRET = "e2e-secret"
WORLD = {"mcp_url": "https://world.example/mcp", "factory_token": "f", "app_token": "a", "expires_at": None}
ORDER = {
    "order_id": "o1",
    "run_id": "run-1",
    "kind": "new_product",
    "client_name": "Halden Trail",
    "request_text": "We sell outdoor gear online...",
    "world": WORLD,
    "virtual_now": "2026-12-14T08:00:00Z",
}


class Signer(httpx2.Auth):
    """Signs each request the way Sim Hours does."""

    requires_request_body = True

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {SECRET}"
        request.headers["X-SimHours-Signature"] = sign(SECRET, request.content)
        yield request


class Harness:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.new_orders: list[str] = []
        self.routed: list[str] = []
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self.url = f"http://127.0.0.1:{self.port}"
        settings = Settings(secret=SECRET, port=self.port, db_path=tmp / "h.db", kill_file=tmp / "KILL")
        app = build_app(settings, on_new_order=self.new_orders.append, route_delivery=self.route)
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning"))

    async def route(self, run_id, product_id, request_id, kind, virtual_now, payload) -> DeliverResult:
        self.routed.append(request_id)
        await asyncio.sleep(0.5)  # long enough for a duplicate to arrive while this one is in flight
        return DeliverResult(request_id=request_id, status="handled", served_by_version="1", summary="ok")

    def call(self, tool: str, args: dict[str, Any]):
        return asyncio.run(self.calls([(tool, args)]))[0]

    async def calls(self, batch: list[tuple[str, dict[str, Any]]]):
        async with httpx2.AsyncClient(auth=Signer(), timeout=30) as http:
            async with Client(streamable_http_client(self.url + "/mcp", http_client=http)) as c:
                return await asyncio.gather(*(c.call_tool(t, a) for t, a in batch))


@pytest.fixture(scope="module")
def harness(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Harness]:
    h = Harness(tmp_path_factory.mktemp("harness"))
    thread = threading.Thread(target=h.server.run, daemon=True)
    thread.start()
    while not h.server.started:
        time.sleep(0.05)
    yield h
    h.server.should_exit = True
    thread.join(timeout=10)


def test_health_is_open_and_unsigned_calls_are_refused(harness: Harness) -> None:
    assert httpx2.get(harness.url + "/health").json()["status"] == "ok"
    assert httpx2.post(harness.url + "/mcp", json={}).status_code == 401


def test_describe_answers_the_contract_fast(harness: Harness) -> None:
    start = time.perf_counter()
    r = harness.call("describe", {})
    assert time.perf_counter() - start < 5
    sc = r.structured_content
    assert sc["contract_version"] == "1"
    assert set(sc) == {"contract_version", "name", "version", "repo_url", "harnesses", "models"}


def test_submit_order_is_fast_and_same_order_id_is_one_order(harness: Harness) -> None:
    start = time.perf_counter()
    first = harness.call("submit_order", ORDER).structured_content
    assert time.perf_counter() - start < 10
    assert first == {"accepted": True, "product_id": "halden-trail", "message": "new_product order accepted; queued"}
    again = harness.call("submit_order", {**ORDER, "client_name": "Someone Else"}).structured_content
    assert again == first
    assert harness.new_orders.count("run-1:o1") == 1  # the worker hook ran once (orders are keyed per run)


def test_change_order_needs_product_id(harness: Harness) -> None:
    r = harness.call("submit_order", {**ORDER, "order_id": "o-change", "kind": "change"}).structured_content
    assert r["accepted"] is False


def test_order_status(harness: Harness) -> None:
    harness.call("submit_order", ORDER)
    sc = harness.call("order_status", {"order_id": "o1"}).structured_content
    assert sc == {"state": "queued", "stage": "", "note": ""}  # no nulls; release only once released
    assert harness.call("order_status", {"order_id": "nope"}).is_error


def _delivery(request_id: str, product_id: str = "halden-trail") -> dict[str, Any]:
    return {
        "product_id": product_id,
        "request_id": request_id,
        "kind": "ticket.created",
        "virtual_now": "2026-12-14T09:00:00Z",
        "payload": {"ticket_id": "T1"},
    }


def test_deliver_unknown_product_is_rejected(harness: Harness) -> None:
    sc = harness.call("deliver", _delivery("q0", product_id="nope")).structured_content
    assert sc["status"] == "rejected"
    assert None not in sc.values() and sc["served_by_version"] == ""


def test_same_request_id_returns_first_result(harness: Harness) -> None:
    harness.call("submit_order", ORDER)
    first = harness.call("deliver", _delivery("q1")).structured_content
    assert first["status"] == "handled" and first["served_by_version"] == "1"
    assert harness.call("deliver", _delivery("q1")).structured_content == first
    assert harness.routed.count("q1") == 1


def test_duplicates_arriving_together_are_processed_once(harness: Harness) -> None:
    harness.call("submit_order", ORDER)
    results = asyncio.run(harness.calls([("deliver", _delivery("q-burst"))] * 4))
    assert len({str(r.structured_content) for r in results}) == 1
    assert harness.routed.count("q-burst") == 1


def test_kill_switch_rejects_and_the_first_result_stands(harness: Harness) -> None:
    harness.call("submit_order", ORDER)
    (harness.tmp / "KILL").touch()
    try:
        assert harness.call("deliver", _delivery("q-kill")).structured_content["status"] == "rejected"
    finally:
        (harness.tmp / "KILL").unlink()
    assert harness.call("deliver", _delivery("q-kill")).structured_content["status"] == "rejected"
    assert "q-kill" not in harness.routed


# ---- webhooks (the release's webhook_url: approval.decided, refund.settled) ----------------


def _webhook(harness: Harness, body: bytes, msg_id: str, path: str = "/webhooks/halden-trail") -> httpx2.Response:
    headers = {**sign_webhook(SECRET, body, msg_id), "content-type": "application/json"}
    return httpx2.post(harness.url + path, content=body, headers=headers, timeout=10)


def test_webhook_is_routed_once_as_a_delivery(harness: Harness) -> None:
    harness.call("submit_order", ORDER)  # the product must be known
    body = b'{"type": "approval.decided", "data": {"approval_id": "A1", "status": "approved"}}'
    first = _webhook(harness, body, "msg_wh_1")
    again = _webhook(harness, body, "msg_wh_1")  # Sim Hours re-sends with the same webhook-id
    assert first.status_code == again.status_code == 200
    assert first.json() == {"received": True, "kind": "approval.decided"} == again.json()
    for _ in range(40):
        if "wh:msg_wh_1" in harness.routed:
            break
        time.sleep(0.05)
    time.sleep(0.6)
    assert harness.routed.count("wh:msg_wh_1") == 1


def test_unsigned_webhook_is_refused(harness: Harness) -> None:
    r = httpx2.post(harness.url + "/webhooks/halden-trail", content=b"{}", timeout=10)
    assert r.status_code == 401


def test_same_order_id_in_a_new_run_is_a_new_order(harness: Harness) -> None:
    """Sim Hours reuses order ids across runs (check-order-1 every contract-check run)."""
    harness.call("submit_order", {**ORDER, "order_id": "reused-1", "run_id": "run-A"})
    harness.call("submit_order", {**ORDER, "order_id": "reused-1", "run_id": "run-A"})  # same run: same order
    harness.call("submit_order", {**ORDER, "order_id": "reused-1", "run_id": "run-B"})  # new run: new order
    assert [o for o in harness.new_orders if o.endswith(":reused-1")] == ["run-A:reused-1", "run-B:reused-1"]
    assert harness.call("order_status", {"order_id": "reused-1"}).structured_content["state"] == "queued"


def test_webhook_signed_with_the_runs_webhook_secret_is_accepted(tmp_path) -> None:
    """Sim Hours signs webhooks to the app with the order's world.webhook_secret, not the endpoint secret."""
    import asyncio, base64, json as _json, secrets as _s, time as _t
    from harness.security import SignatureMiddleware, sign_webhook

    run_secret = "whsec_" + base64.b64encode(_s.token_bytes(24)).decode()
    seen = []

    async def app(scope, receive, send):
        seen.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    mw = SignatureMiddleware(app, "whsec_" + base64.b64encode(b"endpoint-secret-xxxxxxxxx").decode(),
                             webhook_secrets=lambda pid: [run_secret] if pid == "halden-trail" else [])

    def call(path: str) -> int:
        body = _json.dumps({"type": "approval.decided"}).encode()
        ts = int(_t.time())
        headers = sign_webhook(run_secret, body, "msg_" + path[-3:], ts)
        scope = {"type": "http", "method": "POST", "path": path,
                 "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
        sent = []

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(m):
            sent.append(m)

        asyncio.run(mw(scope, receive, send))
        return sent[0]["status"]

    assert call("/webhooks/halden-trail") == 200
    assert call("/webhooks/other-shop") == 401  # another product's secret does not open this one
