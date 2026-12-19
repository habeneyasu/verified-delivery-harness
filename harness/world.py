"""World client: how the harness and its apps call the Sim Hours world (SPEC §6, §7, §8).

The world is an MCP server (address and two tokens arrive in submit_order):
factory tools (view, ask_person, mark_build_complete, report_change_live,
practice_reset), and the scenario's services (help desk, payments, team chat)
as a practice copy (factory token) and a live copy (app token).

Every world call goes through here, so the safety rules live in one place:
- Token guard: a client is built for one role and picks its own token; the
  app role can never call factory-only tools. Callers never handle tokens.
- Reads and writes are separate calls; a write cannot be made without an
  idempotency key, and the kill switch blocks writes.
- Retries: a 503 / unavailable answer or a transport error is retried 3 times
  with backoff and the same key, then raises WorldUnavailable (the caller
  answers "deferred" and the outbox retries later).
- Outbox: a write is saved before it is sent and marked done after. A step
  already done is never sent again; resume() re-sends unfinished steps with
  their original keys.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Callable, Sequence
from typing import Any, Literal

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from harness.db import Store

log = logging.getLogger("harness.world")

Role = Literal["factory", "app"]

# Tools only the factory token may call (Factory contract v1, "The world's tools").
FACTORY_ONLY = frozenset({"ask_person", "mark_build_complete", "report_change_live", "practice_reset"})

RETRYABLE = re.compile(r"\b503\b|unavailable|temporar|timeout|try again|brownout|overload|rate.?limit|busy",
                       re.IGNORECASE)
DEFAULT_BACKOFF_S = (0.5, 1.0, 2.0)  # 3 retries after the first attempt (SPEC §8)


class WorldError(RuntimeError):
    """The world refused the call (not retryable)."""


class WorldUnavailable(WorldError):
    """Still failing after every retry; the step stays in the outbox."""


class GuardError(RuntimeError):
    """A call the guard does not allow: wrong token role, or a write while the kill switch is on."""


def idempotency_key(run_id: str, product_id: str, ticket_id: str, line_id: str | None, action: str) -> str:
    """sha256(run | product | ticket | line | action) (SPEC §6).

    Derived from the ticket, never from a request_id, so a re-sent request
    or a duplicate event produces the same key and the world acts once.
    """
    raw = "|".join([run_id, product_id, ticket_id, line_id or "-", action])
    return hashlib.sha256(raw.encode()).hexdigest()


def _http_transport(mcp_url: str, token: str):
    """Default connection: streamable HTTP with the token as a Bearer header (to confirm in the contract check)."""
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30)
    return streamable_http_client(mcp_url, http_client=http)


def _parse(result: Any) -> Any:
    """Prefer structured content; else JSON in the text; else the text itself."""
    if result.structured_content is not None:
        return result.structured_content
    texts = [c.text for c in result.content if getattr(c, "type", None) == "text"]
    text = "\n".join(texts)
    try:
        return json.loads(text)
    except ValueError:
        return text


def unwrap(parsed: Any) -> tuple[Any, str | None]:
    """The world's envelopes -> (answer, error code or None).

    Run tools:     {"ok": true, "data": ...}          / {"ok": false, "error": ...}
    Service tools: {"status": "ok", "replayed": false, "response": {...}, "tool": ...}
                   {"status": "error", "response": {"error": "order_unknown"}, ...}
    """
    if isinstance(parsed, dict) and "ok" in parsed:
        if parsed["ok"] is False:
            return None, str(parsed.get("error") or parsed)
        parsed = parsed.get("data", parsed)
    if isinstance(parsed, dict) and "status" in parsed and "response" in parsed:
        if parsed["status"] != "ok":
            resp = parsed.get("response")
            return None, str(resp.get("error") if isinstance(resp, dict) and resp.get("error") else resp or parsed["status"])
        return parsed["response"], None
    return parsed, None


class WorldClient:
    def __init__(
        self,
        world: dict[str, Any],
        role: Role,
        kill_switch: Callable[[], bool] = lambda: False,
        backoff_s: Sequence[float] = DEFAULT_BACKOFF_S,
        connect: Callable[[], Any] | None = None,
    ) -> None:
        self.role = role
        self._token = world["factory_token"] if role == "factory" else world["app_token"]
        self._url = world["mcp_url"]
        self._kill_switch = kill_switch
        self._backoff_s = tuple(backoff_s)
        self._connect = connect or (lambda: _http_transport(self._url, self._token))

    def __repr__(self) -> str:  # never show the token
        return f"WorldClient(role={self.role!r}, url={self._url!r})"

    async def read(self, tool: str, args: dict[str, Any] | None = None) -> Any:
        """A call that changes nothing (view, *_get_*, *_find_*, ask_person, ...)."""
        self._guard(tool)
        return await self._call(tool, dict(args or {}))

    async def write(self, tool: str, args: dict[str, Any], key: str) -> Any:
        """A call that changes something: always carries the idempotency key."""
        self._guard(tool)
        if self._kill_switch():
            raise GuardError(f"kill switch is on: {tool} not sent")
        if not key:
            raise GuardError(f"{tool} needs an idempotency key")
        return await self._call(tool, {**args, "idempotency_key": key})

    async def list_tools(self) -> list[dict[str, Any]]:
        """The world's tools with their input schemas (what this token may see); retried like a read."""
        for attempt, wait in enumerate((*self._backoff_s, None), 1):
            try:
                async with Client(self._connect()) as client:
                    listed = await client.list_tools()
                return [{"name": t.name, "description": t.description, "input_schema": t.input_schema}
                        for t in listed.tools]
            except Exception as exc:  # transport error (503, timeout): wait and try again
                if wait is None:
                    raise
                log.warning("list_tools attempt %d failed (%s); retrying", attempt, str(exc)[:120])
                await asyncio.sleep(wait)
        return []

    def _guard(self, tool: str) -> None:
        if self.role == "app" and tool in FACTORY_ONLY:
            raise GuardError(f"the app token may not call {tool}")

    async def _call(self, tool: str, args: dict[str, Any]) -> Any:
        attempts = 1 + len(self._backoff_s)
        last = ""
        for attempt in range(1, attempts + 1):
            try:
                async with Client(self._connect()) as client:  # one short session per call
                    result = await client.call_tool(tool, args)
            except Exception as exc:  # transport error: connection refused, HTTP 503, timeout
                last = f"{type(exc).__name__}: {exc}"
            else:
                parsed = _parse(result)
                if not result.is_error:
                    found, error = unwrap(parsed)
                    if error is None:
                        return found
                    last = error
                else:
                    last = str(parsed.get("error", parsed) if isinstance(parsed, dict) else parsed)
                if not RETRYABLE.search(last):
                    raise WorldError(f"{tool}: {last}")
            if attempt < attempts:
                log.warning("%s attempt %d/%d failed (%s); retrying", tool, attempt, attempts, last[:120])
                await asyncio.sleep(self._backoff_s[attempt - 1])
        raise WorldUnavailable(f"{tool}: still failing after {attempts} attempts: {last[:200]}")


class Outbox:
    """Exactly-once execution of world-changing steps (SPEC §6)."""

    def __init__(self, store: Store, world: WorldClient, run_id: str) -> None:
        self.store = store
        self.world = world
        self.run_id = run_id

    async def do(self, ticket_id: str, step: str, tool: str, args: dict[str, Any], key: str) -> Any:
        """Save the step, send it once, mark it done. A step already done returns its stored result."""
        row = await asyncio.to_thread(
            self.store.outbox_add, self.run_id, key, ticket_id, step, {"tool": tool, "args": args}
        )
        if row["state"] == "done":
            log.info("outbox %s/%s already done; not sent again", ticket_id, step)
            return row["result"]
        result = await self.world.write(tool, args, key)
        await asyncio.to_thread(self.store.outbox_done, self.run_id, key, result)
        return result

    async def resume(self, ticket_id: str | None = None) -> int:
        """Re-send unfinished steps with their original keys. Returns how many completed."""
        done = 0
        for row in await asyncio.to_thread(self.store.outbox_pending, self.run_id, ticket_id):
            saved = row["args"]
            result = await self.world.write(saved["tool"], saved["args"], row["idempotency_key"])
            await asyncio.to_thread(self.store.outbox_done, self.run_id, row["idempotency_key"], result)
            done += 1
        return done
