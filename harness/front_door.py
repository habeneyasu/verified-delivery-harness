"""The front door: an MCP server implementing Factory contract v1 (SPEC §4).

Sim Hours calls four tools here:
    describe      who we are                          (< 5 s)
    submit_order  take an order, work in background   (< 10 s, same order_id = one order)
    order_status  where an order is                   (< 5 s)
    deliver       live traffic for a product          (scenario deadline; same request_id = first result)

Every request first passes SignatureMiddleware (harness/security.py).
In this step the order worker and the app processes do not exist yet:
submit_order only records the order, and deliver answers "rejected"
because no version is live. Later steps plug in through the two hooks
`on_new_order` and `route_delivery`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, ConfigDict, field_validator, model_serializer
from starlette.requests import Request
from starlette.responses import JSONResponse

from harness.capture import capture
from harness.config import Settings
from harness.db import Store
from harness.security import ASGIApp, SignatureMiddleware

log = logging.getLogger("harness.front_door")

CONTRACT_VERSION = "1"
HARNESS_NAME = "verified-delivery-harness"
HARNESS_VERSION = "0.1.0"
REPO_URL = "https://github.com/habeneyasu/verified-delivery-harness"
# The harness and both desks are written by Claude Code under a person's direction (README, CLAIMS).
HARNESSES = ["claude-code (directed by a person)"]
# Models, in order of use: the order's model_gateway, the sandbox's SIMHOURS_MODEL_*, then our own keys.
MODELS = ["order model_gateway (when offered)", "SIMHOURS_MODEL_* (sandbox)", "gemini-2.5-flash",
          "google/gemini-2.5-flash (OpenRouter)", "gpt-4.1-mini"]

DELIVERY_LEASE_S = 150.0  # longer than the 120 s Halden deadline; a crashed claim frees itself
WAIT_POLL_S = 0.2

OrderState = Literal["queued", "discovering", "building", "testing", "deploying", "live", "failed"]
DeliverStatus = Literal["handled", "deferred", "rejected"]


# ---- contract shapes ---------------------------------------------------------


class World(BaseModel):
    model_config = ConfigDict(extra="allow")  # keep fields Sim Hours adds later
    mcp_url: str
    factory_token: str
    app_token: str
    expires_at: str | None = None


class DescribeResult(BaseModel):
    contract_version: str
    name: str
    version: str
    repo_url: str
    harnesses: list[str]
    models: list[str]


class SubmitOrderResult(BaseModel):
    accepted: bool
    product_id: str
    message: str


def _text(value: Any) -> str:
    return "" if value is None else str(value)


class OrderStatusResult(BaseModel):
    """No nulls in answers: the contract check's output schema refuses them (task 6)."""

    state: OrderState
    stage: str = ""
    note: str = ""
    release: dict[str, Any] | None = None  # left out of the answer until there is a release

    _texts = field_validator("stage", "note", mode="before")(lambda v: _text(v))

    @model_serializer(mode="wrap")
    def _without_release_until_released(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        if data.get("release") is None:
            data.pop("release", None)
        return data


class DeliverResult(BaseModel):
    request_id: str
    status: DeliverStatus
    served_by_version: str = ""  # "" when no version served it (e.g. rejected before routing)
    summary: str = ""

    _texts = field_validator("served_by_version", "summary", mode="before")(lambda v: _text(v))


# Hooks filled in by later steps.
OnNewOrder = Callable[[str], None]
RouteDelivery = Callable[[str, str, str, str, str | None, Any], Awaitable[DeliverResult]]


def product_id_for(client_name: str) -> str:
    """A stable slug of the client name, e.g. "Halden Trail" -> "halden-trail"."""
    slug = re.sub(r"[^a-z0-9]+", "-", client_name.lower()).strip("-")
    return slug or "product"


async def _not_live(
    run_id: str, product_id: str, request_id: str, kind: str, virtual_now: str | None, payload: Any
) -> DeliverResult:
    return DeliverResult(
        request_id=request_id, status="rejected", summary="product has no live version yet"
    )


# ---- the app -----------------------------------------------------------------


def build_app(
    settings: Settings,
    store: Store | None = None,
    on_new_order: OnNewOrder | None = None,
    route_delivery: RouteDelivery = _not_live,
) -> ASGIApp:
    """Build the signed MCP app. Returns an ASGI app for uvicorn or tests."""
    store = store or Store(settings.db_path)
    store.init()

    server = MCPServer(name=HARNESS_NAME, version=HARNESS_VERSION)
    background: set[asyncio.Task] = set()  # webhook work in flight

    @server.tool(description="Who this harness is (Factory contract v1).")
    async def describe() -> DescribeResult:
        return DescribeResult(
            contract_version=CONTRACT_VERSION,
            name=HARNESS_NAME,
            version=HARNESS_VERSION,
            repo_url=REPO_URL,
            harnesses=HARNESSES,
            models=MODELS,
        )

    @server.tool(description="Take an order; work continues in the background. Same order_id = one order.")
    async def submit_order(
        order_id: str,
        run_id: str,
        kind: Literal["new_product", "change"],
        client_name: str,
        request_text: str,
        world: World,
        virtual_now: str,
        product_id: str | None = None,
        model_gateway: dict[str, Any] | None = None,
    ) -> SubmitOrderResult:
        if kind == "change":
            if not product_id:
                return SubmitOrderResult(accepted=False, product_id="", message="a change order needs product_id")
            pid = product_id
        else:
            pid = product_id or product_id_for(client_name)

        answer = SubmitOrderResult(accepted=True, product_id=pid, message=f"{kind} order accepted; queued")
        order = {
            "order_id": f"{run_id}:{order_id}",  # Sim Hours reuses order ids across runs: one order per run
            "ext_order_id": order_id,
            "run_id": run_id,
            "kind": kind,
            "product_id": pid,
            "client_name": client_name,
            "request_text": request_text,
            "world": world.model_dump(),
            "virtual_now": virtual_now,
            "model_gateway": model_gateway,
        }
        capture(settings.db_path.parent, "submit_order", order)
        stored, is_new = await asyncio.to_thread(store.save_order, order, answer.model_dump())
        log.info(
            "submit_order %s run=%s kind=%s product=%s new=%s", order_id, run_id, kind, stored["product_id"], is_new
        )
        if is_new and on_new_order is not None:
            on_new_order(order["order_id"])  # must return at once; the worker runs in the background
        return SubmitOrderResult(**stored)

    @server.tool(description="State of an order: queued, discovering, building, testing, deploying, live or failed.")
    async def order_status(order_id: str) -> OrderStatusResult:
        order = await asyncio.to_thread(store.order_by_ext, order_id)
        if order is None:
            raise ToolError(f"unknown order_id {order_id!r}")  # an expected error: clean message, no traceback
        return OrderStatusResult(
            state=order["state"], stage=order["stage"], note=order["note"], release=order["release"]
        )

    @server.tool(description="Live traffic for a product. Same request_id = the first result, nothing changes.")
    async def deliver(
        product_id: str,
        request_id: str,
        kind: str,
        virtual_now: str | None = None,
        payload: Any = None,  # shape differs per scenario; read defensively downstream
    ) -> DeliverResult:
        capture(settings.db_path.parent, "deliver", {"product_id": product_id, "request_id": request_id, "kind": kind,
                                                     "virtual_now": virtual_now, "payload": payload})
        return await process(product_id, request_id, kind, virtual_now, payload)

    async def process(product_id: str, request_id: str, kind: str, virtual_now: str | None, payload: Any) -> DeliverResult:
        """deliver and the webhooks share this: claim once, route to the live version, keep the first result."""
        run_id = await asyncio.to_thread(store.run_for_product, product_id)
        if run_id is None:
            return DeliverResult(request_id=request_id, status="rejected", summary=f"unknown product {product_id!r}")

        # Claim the request_id. A repeat gets the first result; if the first is
        # still being worked on, wait. If that worker died (lease ran out), we
        # take over and process it ourselves.
        while True:
            existing = await asyncio.to_thread(
                store.claim_delivery, run_id, request_id, product_id, kind, DELIVERY_LEASE_S
            )
            if existing is None:
                break  # ours to process
            if existing["state"] == "done":
                return DeliverResult(**existing["result"])
            await asyncio.sleep(WAIT_POLL_S)

        if settings.kill_switch_on():
            result = DeliverResult(request_id=request_id, status="rejected", summary="kill switch is on")
        else:
            try:
                result = await route_delivery(run_id, product_id, request_id, kind, virtual_now, payload)
            except Exception as exc:  # no app could take it: free the claim so a retry starts afresh
                await asyncio.to_thread(store.release_delivery, run_id, request_id)
                log.error("deliver %s failed: %s", request_id, exc)
                raise ToolError(f"delivery not processed: {exc}") from exc

        first = await asyncio.to_thread(
            store.finish_delivery, run_id, request_id, result.model_dump(), result.served_by_version
        )
        log.info("deliver %s run=%s kind=%s -> %s", request_id, run_id, kind, first["status"])
        return DeliverResult(**first)

    @server.custom_route("/webhooks/{product_id}", methods=["POST"])
    async def webhook(request: Request) -> JSONResponse:
        """approval.decided, refund.settled, ... (the release's webhook_url). Signed and de-duplicated by
        the middleware (webhook-id); answered at once, processed in the background like a delivery."""
        product_id = request.path_params["product_id"]
        try:
            body = json.loads(await request.body() or b"{}")
        except ValueError:
            return JSONResponse({"received": False, "reason": "body is not JSON"}, status_code=400)
        body = body if isinstance(body, dict) else {"data": body}
        kind = str(body.get("type") or body.get("kind") or body.get("event") or "webhook")
        data = body.get("data") if isinstance(body.get("data"), dict) else body.get("payload", body)
        request_id = request.headers.get("webhook-id") or str(body.get("id") or body.get("request_id") or "")
        virtual_now = body.get("virtual_now") or (data.get("virtual_now") if isinstance(data, dict) else None)
        capture(settings.db_path.parent, "webhook", {"product_id": product_id, "webhook_id": request_id, "body": body})
        if not request_id:
            return JSONResponse({"received": False, "reason": "no webhook-id"}, status_code=400)

        async def run() -> None:
            try:
                result = await process(product_id, f"wh:{request_id}", kind, virtual_now, data)
                log.info("webhook %s %s -> %s", kind, request_id, result.status)
            except Exception as exc:  # retried by the app's background loop or by Sim Hours
                log.error("webhook %s %s failed: %s", kind, request_id, exc)

        task = asyncio.create_task(run())
        background.add(task)
        task.add_done_callback(background.discard)
        return JSONResponse({"received": True, "kind": kind})

    @server.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "name": HARNESS_NAME, "version": HARNESS_VERSION})

    allowed_hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    allowed_origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
    for host in filter(None, (settings.public_host, *settings.extra_hosts)):
        allowed_hosts += [host, f"{host}:*"]
        allowed_origins += [f"https://{host}"]

    http_app = server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,  # no session to lose if we restart mid-run
        json_response=True,  # plain JSON answers, no SSE stream
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
        ),
    )
    return SignatureMiddleware(http_app, settings.secret, settings.max_clock_skew_s,
                               webhook_secrets=store.webhook_secrets)
