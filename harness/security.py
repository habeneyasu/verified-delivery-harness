"""Authenticate every call to the front door (Factory contract v1).

Sim Hours sends, on every request:
    Authorization: Bearer <registration secret>
    X-SimHours-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">

SignatureMiddleware wraps the whole MCP app. It reads the raw body, checks
both headers and the time, and only then hands the same bytes to the app.
Failures get HTTP 401. Secrets and signatures are never logged.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

log = logging.getLogger("harness.security")

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

OPEN_PATHS = frozenset({"/health"})  # no secret needed: tunnel and local health checks
MAX_BODY_BYTES = 2 * 1024 * 1024  # contract payloads are small; refuse anything huge


def _mac(secret: str, t: int, body: bytes) -> str:
    return hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()


def sign(secret: str, body: bytes, t: int | None = None) -> str:
    """Build a valid X-SimHours-Signature value (for tests and our own client)."""
    t = int(time.time()) if t is None else t
    return f"t={t},v1={_mac(secret, t, body)}"


def parse_signature(header: str) -> tuple[int, list[str]]:
    """Split "t=...,v1=..." into the timestamp and the v1 values. Raises ValueError."""
    t: int | None = None
    v1s: list[str] = []
    for item in header.split(","):
        key, _, value = item.strip().partition("=")
        if key == "t":
            t = int(value)  # ValueError if not a number
        elif key == "v1" and value:
            v1s.append(value.strip().lower())
    if t is None or not v1s:
        raise ValueError("signature needs t= and v1=")
    return t, v1s


def verify(
    secret: str,
    authorization: str | None,
    signature: str | None,
    body: bytes,
    now: float,
    max_skew_s: int,
) -> str | None:
    """Return None if the request is genuine and fresh, else a short reason."""
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
        token.strip().encode(), secret.encode()
    ):
        return "bad bearer token"
    if not signature:
        return "missing signature"
    try:
        t, v1s = parse_signature(signature)
    except ValueError:
        return "malformed signature"
    if abs(now - t) > max_skew_s:
        return "stale signature"
    expected = _mac(secret, t, body)
    if not any(hmac.compare_digest(expected.encode(), v.encode()) for v in v1s):
        return "bad signature"
    return None


class SignatureMiddleware:
    """ASGI wrapper: verify, then replay the exact body to the wrapped app."""

    def __init__(
        self,
        app: ASGIApp,
        secret: str,
        max_skew_s: int = 300,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.app = app
        self.secret = secret
        self.max_skew_s = max_skew_s
        self.clock = clock

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Lifespan events and the open paths pass straight through.
        if scope["type"] != "http" or scope["path"] in OPEN_PATHS:
            await self.app(scope, receive, send)
            return

        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body += message.get("body", b"")
            if len(body) > MAX_BODY_BYTES:
                await _reject(send, 413, "body too large")
                return
            if not message.get("more_body", False):
                break

        headers: dict[str, str] = {}
        for name, value in scope["headers"]:
            headers.setdefault(name.decode("latin-1").lower(), value.decode("latin-1"))

        reason = verify(
            self.secret,
            headers.get("authorization"),
            headers.get("x-simhours-signature"),
            bytes(body),
            self.clock(),
            self.max_skew_s,
        )
        if reason is not None:
            log.warning("rejected %s %s: %s", scope.get("method"), scope["path"], reason)
            await _reject(send, 401, reason)
            return

        # Hand the already-read body to the app once, then fall back to the
        # real receive (which reports a client disconnect if one happens).
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


async def _reject(send: Send, status: int, reason: str) -> None:
    payload = json.dumps({"error": "unauthorized" if status == 401 else "rejected", "reason": reason}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())],
        }
    )
    await send({"type": "http.response.body", "body": payload})
