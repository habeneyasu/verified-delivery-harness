"""One version of a product, run as its own process (SPEC §3, §6).

    python -m harness.app --run-id R --product-id P --version 1 --order-id O --mold PATH --port N --db PATH

    GET  /health    {"ok": true, "version": "1", "busy": <deliveries being worked on>}
    POST /deliver   {kind, payload, virtual_now, request_id} -> {status, summary, served_by_version}

Only the front door calls it, on 127.0.0.1. The world block (tokens) is read
from the shared SQLite by order id, never passed on the command line. Work
on a delivery continues even if the front door stops waiting (its watchdog
answered "deferred"). A background loop finishes work deferred during an
outage (Desk.retry_pending).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from harness.db import Store

log = logging.getLogger("harness.app")
RETRY_EVERY_S = 5.0


class EchoDesk:
    """Test stand-in for a product: sleeps, logs what it processed, answers 'handled'."""

    def __init__(self, version: str, log_file: Path) -> None:
        self.version, self.log_file = version, log_file

    async def handle(self, kind: str, payload: Any, virtual_now: str | None) -> dict[str, Any]:
        await asyncio.sleep(float((payload or {}).get("sleep", 0.05)))
        with self.log_file.open("a") as f:
            f.write(json.dumps({"version": self.version, "request_id": (payload or {}).get("request_id"), "at": time.time()}) + "\n")
        return {"status": "handled", "summary": f"echo v{self.version}"}

    async def retry_pending(self) -> None:
        return None


def build(desk: Any, version: str) -> Starlette:
    busy = 0
    tasks: set[asyncio.Task] = set()

    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "version": version, "busy": busy})

    async def deliver(request: Request) -> JSONResponse:
        nonlocal busy
        body = await request.json()
        busy += 1
        task = asyncio.create_task(desk.handle(body.get("kind", ""), body.get("payload"), body.get("virtual_now")))
        tasks.add(task)

        def done(t: asyncio.Task) -> None:
            nonlocal busy
            busy -= 1
            tasks.discard(t)
            if not t.cancelled() and t.exception():
                log.error("delivery %s failed: %s", body.get("request_id"), t.exception())

        task.add_done_callback(done)
        result = await asyncio.shield(task)  # if the caller stops waiting, the work still finishes
        return JSONResponse({**result, "served_by_version": version})

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette):
        async def retry_loop() -> None:
            while True:
                await asyncio.sleep(RETRY_EVERY_S)
                try:
                    await desk.retry_pending()
                except Exception as exc:  # an outage: try again next round
                    log.warning("retry_pending: %s", str(exc)[:200])

        loop = asyncio.create_task(retry_loop())
        yield
        loop.cancel()
        if tasks:  # finish in-flight work before exiting
            await asyncio.wait(tasks, timeout=60)

    return Starlette(routes=[Route("/health", health), Route("/deliver", deliver, methods=["POST"])], lifespan=lifespan)


def make_desk(args: argparse.Namespace, store: Store) -> Any:
    if args.desk == "echo":
        return EchoDesk(args.version, Path(args.echo_log))
    from harness.halden_trail.desk import Desk
    from harness.mold import load_mold
    from harness.reading import reader_from
    from harness.world import WorldClient

    order = store.get_order(args.order_id)
    kill_file = Path(args.db).parent / "KILL"
    world = WorldClient(order["world"], "app",
                        kill_switch=lambda: kill_file.exists() or os.environ.get("HARNESS_KILL") == "1")
    return Desk(store, world, args.run_id, args.product_id, load_mold(Path(args.mold)),
                reader_from(order.get("gateway")), args.version)


def main() -> None:
    p = argparse.ArgumentParser()
    for name in ("run-id", "product-id", "version", "order-id", "mold", "db"):
        p.add_argument(f"--{name}", required=True)
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--desk", default="halden", choices=["halden", "echo"])
    p.add_argument("--echo-log", default="")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format=f"%(asctime)s %(levelname)-7s app-v{args.version} %(name)s: %(message)s")
    store = Store(Path(args.db))
    uvicorn.run(build(make_desk(args, store), args.version), host="127.0.0.1", port=args.port,
                log_level="warning", timeout_graceful_shutdown=60)


if __name__ == "__main__":
    main()
