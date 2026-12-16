"""Authenticate every call to the front door (Factory contract v1).

Sim Hours signs with Standard Webhooks (its schema guide, confirmed task 6):
    webhook-id, webhook-timestamp (unix seconds),
    webhook-signature: "v1,<base64 HMAC-SHA256 of '<id>.<timestamp>.<raw body>'>" (space-separated list)
    keyed with the secret "whsec_<base64 key>" (the key is the base64-decoded part).

The brief's older scheme is still accepted when there is no webhook-signature:
    Authorization: Bearer <secret>
    X-SimHours-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">

SignatureMiddleware wraps the whole MCP app. It reads the raw body, checks
the signature and the time, and only then hands the same bytes to the app.
A repeated webhook-id gets the first response again, without running the
call twice. Failures get HTTP 401. Secrets and signatures are never logged.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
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
SEEN_TTL_S = 900  # keep responses by webhook-id longer than the 5-minute signature window
SEEN_MAX = 5000


# ---- Standard Webhooks ------------------------------------------------------------


def webhook_key(secret: str) -> bytes:
    """The HMAC key: base64-decoded after "whsec_"; a secret that isn't base64 is used as is."""
    raw = secret.strip()
    if raw.startswith("whsec_"):
        raw = raw[len("whsec_"):]
    try:
        return base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        return secret.strip().encode()


def sign_webhook(secret: str, body: bytes, msg_id: str, t: int | None = None) -> dict[str, str]:
    """Headers for a signed call (for tests and our own client)."""
    t = int(time.time()) if t is None else t
    mac = hmac.new(webhook_key(secret), f"{msg_id}.{t}.".encode() + body, hashlib.sha256).digest()
    return {"webhook-id": msg_id, "webhook-timestamp": str(t), "webhook-signature": "v1," + base64.b64encode(mac).decode()}


def verify_webhook(secret: str, headers: dict[str, str], body: bytes, now: float, max_skew_s: int) -> str | None:
    """None if genuine and fresh, else a short reason."""
    msg_id, ts, sigs = headers.get("webhook-id"), headers.get("webhook-timestamp"), headers.get("webhook-signature", "")
    if not msg_id or not ts:
        return "missing webhook-id or webhook-timestamp"
    try:
        t = int(ts)
    except ValueError:
        return "malformed webhook-timestamp"
    if abs(now - t) > max_skew_s:
        return "stale signature"
    expected = base64.b64encode(
        hmac.new(webhook_key(secret), f"{msg_id}.{t}.".encode() + body, hashlib.sha256).digest()
    ).decode()
    for item in sigs.split():
        version, _, value = item.partition(",")
        if version == "v1" and hmac.compare_digest(expected.encode(), value.encode()):
            return None
    return "bad signature"


# ---- the brief's scheme -------------------------------------------------------------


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
        webhook_secrets: Callable[[str], list[str]] | None = None,
    ) -> None:
        self.app = app
        self.secret = secret
        self.webhook_secrets = webhook_secrets  # product id -> its runs' webhook_secret (signs /webhooks/<id>)
        self.max_skew_s = max_skew_s
        self.clock = clock
        self.seen: dict[str, tuple[float, asyncio.Future]] = {}  # webhook-id -> (time, first response)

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

        if "webhook-signature" in headers:
            secrets = [self.secret]
            if scope["path"].startswith("/webhooks/") and self.webhook_secrets is not None:
                try:
                    secrets += self.webhook_secrets(scope["path"].removeprefix("/webhooks/").strip("/"))
                except Exception as exc:  # noqa: BLE001 - the endpoint secret still applies
                    log.error("could not load webhook secrets: %s", exc)
            for s in secrets:
                reason = verify_webhook(s, headers, bytes(body), self.clock(), self.max_skew_s)
                if reason is None:
                    break
        else:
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

        msg_id = headers.get("webhook-id") if "webhook-signature" in headers else None
        if msg_id:
            self._forget_old()
            if msg_id in self.seen:  # a repeated delivery: the first response, the call not run again
                log.info("duplicate webhook-id %s: replaying the first response", msg_id[:40])
                for message in await asyncio.shield(self.seen[msg_id][1]):
                    await send(message)
                return
            first: asyncio.Future = asyncio.get_running_loop().create_future()
            self.seen[msg_id] = (self.clock(), first)
            send = _recording(send, first)

        # Hand the already-read body to the app once, then fall back to the
        # real receive (which reports a client disconnect if one happens).
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        try:
            await self.app(scope, replay, send)
        finally:
            if msg_id and msg_id in self.seen and not self.seen[msg_id][1].done():  # the app failed before answering: allow a retry
                self.seen.pop(msg_id, None)

    def _forget_old(self) -> None:
        cutoff = self.clock() - SEEN_TTL_S
        for key in [k for k, (t, _) in self.seen.items() if t < cutoff]:
            del self.seen[key]
        while len(self.seen) > SEEN_MAX:
            self.seen.pop(next(iter(self.seen)))


def _recording(send: Send, first: asyncio.Future) -> Send:
    """Pass messages through and keep them; the full response settles `first`."""
    kept: list[Message] = []

    async def recording(message: Message) -> None:
        kept.append(message)
        await send(message)
        if message["type"] == "http.response.body" and not message.get("more_body", False) and not first.done():
            first.set_result(list(kept))

    return recording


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
