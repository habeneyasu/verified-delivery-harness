"""Versions of a product: start, route, watchdog, blue-green switch, drain (SPEC §6).

- start(): run a version as its own process on a free port, wait until healthy.
- route(): the front door's deliver hook. Sends the delivery to the LIVE version
  (read from SQLite on every call), records which version served it, and
  answers "deferred" if the app has not answered `margin_s` before the
  deadline (the app keeps working). If no app can be reached, the claim is
  released and an error returned, so Sim Hours' retry is processed afresh.
- switch(): flip the live row in one transaction; new deliveries go to the
  new version from that moment; deliveries already sent to the old version
  finish there; the old process stops once it has nothing in flight.
- A version recorded as live but not running here (front door restarted) is
  started again from its stored order id and mold path.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import httpx2

from harness.db import Store
from harness.front_door import DeliverResult

log = logging.getLogger("harness.versions")
Key = tuple[str, str, str]  # run_id, product_id, version
STUB = "stub"  # mold_path of a rehearsal version (no discovery script for the client)


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Versions:
    def __init__(
        self,
        store: Store,
        deadline_s: float = 60.0,
        margin_s: float = 15.0,
        desk: str = "halden",
        extra_args: list[str] | None = None,
        records_dir: Path | None = None,
    ) -> None:
        if records_dir is not None:
            extra_args = [*(extra_args or []), "--records", str(records_dir)]
        self.store, self.deadline_s, self.margin_s = store, deadline_s, margin_s
        self.desk, self.extra_args = desk, extra_args or []
        self.procs: dict[Key, subprocess.Popen] = {}
        self.in_flight: dict[Key, int] = defaultdict(int)

    # ---- lifecycle -------------------------------------------------------------------

    async def start(self, run_id: str, product_id: str, version: str, order_id: str, mold_path: str,
                    commit_sha: str | None = None, mold_version: int | None = None) -> int:
        port = _free_port()
        desk = self.desk
        extra = list(self.extra_args)
        if str(mold_path) == STUB:  # rehearsal: no mold, the echo desk answers every delivery
            desk = "echo"
            extra += ["--echo-log", str(Path(self.store.path).parent / f"stub-{run_id}.log")]
        cmd = [sys.executable, "-m", "harness.app", "--run-id", run_id, "--product-id", product_id,
               "--version", version, "--order-id", order_id, "--mold", str(mold_path), "--port", str(port),
               "--db", str(self.store.path), "--desk", desk, *extra]
        proc = subprocess.Popen(cmd)
        self.procs[(run_id, product_id, version)] = proc
        if not await self._healthy(port, proc):
            proc.terminate()
            raise RuntimeError(f"version {version} of {product_id} did not become healthy")
        await asyncio.to_thread(self.store.version_add, run_id, product_id, version, port, order_id, str(mold_path),
                                commit_sha, mold_version)
        log.info("started %s v%s on port %d (pid %d)", product_id, version, port, proc.pid)
        return port

    async def switch(self, run_id: str, product_id: str, version: str) -> str | None:
        """Flip live to `version` (already started and healthy); drain the old one in the background."""
        old = await asyncio.to_thread(self.store.version_set_live, run_id, product_id, version)
        log.info("live %s: v%s -> v%s", product_id, old, version)
        if old and old != version:
            asyncio.create_task(self.drain_and_stop(run_id, product_id, old))
        return old

    async def drain_and_stop(self, run_id: str, product_id: str, version: str, timeout_s: float = 600) -> None:
        key = (run_id, product_id, version)
        row = await asyncio.to_thread(self.store.version_get, run_id, product_id, version)
        waited = 0.0
        while waited < timeout_s:
            busy = await self._busy(row["port"]) if row else 0
            if self.in_flight[key] == 0 and busy == 0:
                break
            await asyncio.sleep(0.2)
            waited += 0.2
        proc = self.procs.pop(key, None)
        if proc:
            proc.terminate()
            await asyncio.to_thread(proc.wait, 70)
        await asyncio.to_thread(self.store.version_stopped, run_id, product_id, version)
        log.info("stopped %s v%s after draining", product_id, version)

    def stop_all(self) -> None:
        for proc in self.procs.values():
            proc.terminate()
        for proc in self.procs.values():
            proc.wait(70)
        self.procs.clear()

    # ---- the deliver hook --------------------------------------------------------------

    async def route(self, run_id: str, product_id: str, request_id: str, kind: str,
                    virtual_now: str | None, payload: Any) -> DeliverResult:
        for attempt in (1, 2):
            live = await asyncio.to_thread(self.store.version_get, run_id, product_id)
            if live is None:
                return DeliverResult(request_id=request_id, status="rejected", summary="product has no live version yet")
            key = (run_id, product_id, live["version"])
            if key not in self.procs and attempt == 1:  # recorded live, not running here: restart it
                await self._restart(live)
                continue
            self.in_flight[key] += 1
            try:
                return await self._send(live, request_id, kind, virtual_now, payload)
            except httpx2.TransportError as exc:
                log.warning("v%s unreachable for %s: %s", live["version"], request_id, exc)
                if attempt == 2:
                    break
                await asyncio.sleep(1.0)
            finally:
                self.in_flight[key] -= 1
        await asyncio.to_thread(self.store.release_delivery, run_id, request_id)
        raise RuntimeError("no version of the product is reachable; retry")

    async def _send(self, live: dict[str, Any], request_id: str, kind: str,
                    virtual_now: str | None, payload: Any) -> DeliverResult:
        body = {"request_id": request_id, "kind": kind, "virtual_now": virtual_now, "payload": payload}
        wait_s = max(1.0, self.deadline_s - self.margin_s)
        async with httpx2.AsyncClient(timeout=httpx2.Timeout(wait_s, connect=3.0)) as http:
            try:
                r = await http.post(f"http://127.0.0.1:{live['port']}/deliver", json=body)
            except httpx2.ReadTimeout:
                return DeliverResult(request_id=request_id, status="deferred", served_by_version=live["version"],
                                     summary="still working; will finish in background")
        data = r.json()
        return DeliverResult(request_id=request_id, status=data["status"], summary=data.get("summary", ""),
                             served_by_version=data.get("served_by_version", live["version"]))

    # ---- helpers ------------------------------------------------------------------------

    async def _restart(self, row: dict[str, Any]) -> None:
        log.warning("restarting %s v%s (live, not running)", row["product_id"], row["version"])
        await self.start(row["run_id"], row["product_id"], row["version"], row["order_id"], row["mold_path"],
                         row.get("commit_sha"), row.get("mold_version"))

    async def _healthy(self, port: int, proc: subprocess.Popen, timeout_s: float = 30) -> bool:
        waited = 0.0
        async with httpx2.AsyncClient(timeout=1.0) as http:
            while waited < timeout_s and proc.poll() is None:
                try:
                    if (await http.get(f"http://127.0.0.1:{port}/health")).json().get("ok"):
                        return True
                except httpx2.HTTPError:
                    pass
                await asyncio.sleep(0.2)
                waited += 0.2
        return False

    async def _busy(self, port: int) -> int:
        try:
            async with httpx2.AsyncClient(timeout=2.0) as http:
                return int((await http.get(f"http://127.0.0.1:{port}/health")).json().get("busy", 0))
        except httpx2.HTTPError:
            return 0
