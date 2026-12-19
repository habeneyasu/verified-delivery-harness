"""The order worker (SPEC §7): takes an accepted order to a live version.

new_product: discovery -> mold v1 -> build -> gate -> practice -> deploy v1 -> mark_build_complete
change:      mold v2 (dated by the change's virtual_now) -> gate -> start v2 -> switch -> report_change_live

submit_order calls `submit()`, which returns at once; the work runs as an
asyncio task in the front door's loop. Orders for one product run one at a
time. Each stage is written to the order (order_status), to the ledger and,
for a release, to RELEASES.md. The factory token is used here only; the app
processes get the app token (harness/app.py).
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import re
import shutil
from collections import defaultdict
from pathlib import Path
from typing import Any, Awaitable, Callable

from harness.capture import capture
from harness.config import Settings
from harness.db import Store
from harness.front_door import REPO_URL
from harness.gate import run_gate
from harness.mold import (
    ChangeNotUnderstood, change_mold, change_unknown_mold, discover_mold, discover_unknown_mold, load_mold, mold_path,
    parse_time,
)
from harness.examiner import examine
from harness.reading import examiner_from, reader_from
from harness.records import BUILD_HARNESS, commit_sha, ledger, product_commit, release
from harness.versions import STUB, Versions
from harness.world import WorldClient, WorldError

log = logging.getLogger("harness.worker")
Gate = Callable[..., Awaitable[dict[str, Any]]]


class OrderFailed(Exception):
    pass


def script_for(product_id: str) -> Any | None:
    """The discovery script for a known client (Halden Trail). None = the generic path (or the stub, if set)."""
    if "halden" in product_id:
        return importlib.import_module("harness.halden_trail.script")
    return None


def is_rehearsal(product_id: str) -> bool:
    """The contract check's clients ("Contract check shop", "check-client_name") get the stub, not discovery."""
    return product_id.startswith(("contract-check", "check-client"))


SHA = re.compile(r"[0-9a-f]{7,64}")
# The order phase has no deadline (the virtual clock is frozen), so world calls there wait out an
# overloaded Sim Hours (503s) for about four minutes before an order fails. Live deliveries keep the short default.
ORDER_BACKOFF_S = (2.0, 5.0, 10.0, 20.0, 30.0, 30.0, 30.0, 30.0, 30.0, 30.0)


class Worker:
    def __init__(self, store: Store, versions: Versions, settings: Settings, records_dir: Path = Path("."),
                 gate: Gate = run_gate, connect: Callable[[], Any] | None = None) -> None:
        self.store, self.versions, self.settings = store, versions, settings
        self.records, self.gate, self.connect = records_dir, gate, connect
        self.tasks: set[asyncio.Task] = set()
        self.locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.order_backoff_s = ORDER_BACKOFF_S

    # ---- entry -------------------------------------------------------------------------

    def submit(self, order_id: str) -> None:
        """The front door's on_new_order hook: start the work and return at once."""
        task = asyncio.get_running_loop().create_task(self.run(order_id))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def resume_marked(self) -> list[str]:
        """At startup: re-run failed orders named in data/RETRY (one order key per line), then remove it.

        Discovery resumes from the saved conversation, so no question is asked twice; the mold is
        rebuilt with the current code, then gate, practice, hold and deploy run as usual.
        """
        marker = self.settings.db_path.parent / "RETRY"
        if not marker.exists():
            return []
        keys = [k.strip() for k in marker.read_text(encoding="utf-8").splitlines() if k.strip()]
        marker.unlink()
        started = []
        for key in keys:
            order = self.store.get_order(key)
            if order is None or order["state"] != "failed":
                log.warning("RETRY: %s skipped (%s)", key, "unknown" if order is None else order["state"])
                continue
            log.info("RETRY: re-running order %s", key)
            ledger(self.records, order["product_id"], "retry", order_id=key, run_id=order["run_id"])
            self.submit(key)
            started.append(key)
        return started

    async def run(self, order_id: str) -> None:
        order = await asyncio.to_thread(self.store.get_order, order_id)
        if order is None:
            return
        async with self.locks[order["product_id"]]:
            try:
                if order["kind"] == "new_product":
                    await self.new_product(order)
                else:
                    await self.change(order)
            except Exception as exc:  # any failure: the order says so; nothing half-live
                note = f"{type(exc).__name__}: {str(exc)[:300]}"
                log.error("order %s failed: %s", order_id, note)
                await self._state(order, "failed", "failed", note)
                ledger(self.records, order["product_id"], "failed", order_id=order_id, run_id=order["run_id"], note=note)

    # ---- new_product -------------------------------------------------------------------

    async def new_product(self, order: dict[str, Any]) -> None:
        pid, oid, run = order["product_id"], order["order_id"], order["run_id"]
        ext = order.get("ext_order_id") or oid  # the id Sim Hours knows
        world = self._factory(order)
        await self._capture_world(order, world)
        script = script_for(pid)
        sha = commit_sha()
        if script is None:
            if self.settings.stub_unknown or is_rehearsal(pid):
                await self._stub(order, world, "1", sha)
            else:
                await self.new_generic(order, world, sha)
            return

        await self._state(order, "discovering", "discovery: asking the client's people")
        path = await discover_mold(world, order, script.QUESTIONS, script.FIELDS, script.RULES, self.records)
        mold = load_mold(path)
        released = self._keep(path, mold["version"])
        ledger(self.records, pid, "discovery", order_id=oid, run_id=run, mold=str(released),
               mold_version=mold["version"], questions=mold["built_from"]["questions"],
               defaults=sum(1 for d in mold.get("decisions", []) if d.get("default")))

        await self._state(order, "building", "build: refund desk at the release commit with mold v1")
        ledger(self.records, pid, "build", order_id=oid, run_id=run, commit_sha=sha, harness=BUILD_HARNESS,
               product="harness/halden_trail")

        await self._state(order, "testing", "gate: offline tests")
        await self._gate(order, "1", released, sha)
        await self._practice(order, world)
        await self._hold(order)

        await self._state(order, "deploying", "deploy: start v1, check health, switch live")
        port = await self.versions.start(run, pid, "1", oid, str(released), sha, mold["version"])
        await self.versions.switch(run, pid, "1")
        ledger(self.records, pid, "deploy", order_id=oid, run_id=run, version="1", port=port, commit_sha=sha)

        rel = self._release(pid, "1", sha, f"Refund desk v1, mold v{mold['version']}. Build: {BUILD_HARNESS}.")
        await world.read("mark_build_complete", {"order_id": ext, "release": rel})
        release(self.records, pid, "1", sha, ext, run, order.get("virtual_now"))
        ledger(self.records, pid, "release", order_id=oid, run_id=run, version="1", commit_sha=sha)
        await self._state(order, "live", "live: v1 serving", release=rel)

    # ---- change ------------------------------------------------------------------------

    async def change(self, order: dict[str, Any]) -> None:
        pid, oid, run = order["product_id"], order["order_id"], order["run_id"]
        ext = order.get("ext_order_id") or oid  # the id Sim Hours knows
        world = self._factory(order)
        await self._capture_world(order, world)
        script = script_for(pid)
        sha = commit_sha()
        live = await asyncio.to_thread(self.store.version_get, run, pid)
        if live is None:
            raise OrderFailed(f"{pid} has no live version in run {run} to change")
        version = str(int(live["version"]) + 1)
        if script is None:
            if live["mold_path"] == STUB:
                await self._stub(order, world, version, sha)
            else:
                await self.change_generic(order, world, version, live, sha)
            return

        await self._state(order, "building", f"build: mold for v{version} from the change order")
        year = parse_time(order.get("virtual_now") or "").year
        try:
            mold = change_mold(mold_path(self.records, pid), order, script.change_fields(year))
        except ChangeNotUnderstood as exc:
            raise OrderFailed(str(exc)) from exc
        released = self._keep(mold_path(self.records, pid), mold["version"])
        ledger(self.records, pid, "build", order_id=oid, run_id=run, commit_sha=sha, harness=BUILD_HARNESS,
               mold=str(released), mold_version=mold["version"], changed=mold["changes"][-1]["fields"])

        await self._state(order, "testing", "gate: offline tests with the new mold")
        await self._gate(order, version, released, sha)

        await self._state(order, "deploying", f"deploy: start v{version} beside v{live['version']}, then switch")
        port = await self.versions.start(run, pid, version, oid, str(released), sha, mold["version"])
        old = await self.versions.switch(run, pid, version)
        ledger(self.records, pid, "deploy", order_id=oid, run_id=run, version=version, port=port,
               replaced=old, commit_sha=sha)

        rel = self._release(pid, version, sha, f"Refund desk v{version}, mold v{mold['version']}.")
        await world.read("report_change_live", self._change_live(ext, rel))
        release(self.records, pid, version, sha, ext, run, order.get("virtual_now"))
        ledger(self.records, pid, "release", order_id=oid, run_id=run, version=version, commit_sha=sha)
        await self._state(order, "live", f"live: v{version} serving", release=rel)

    # ---- generic path (a client with no script: Friday's scenario) ----------------------------

    def _model(self, order: dict[str, Any]) -> Any:
        model = reader_from(order.get("gateway"))
        if model is None:
            raise OrderFailed("no model available: the order offered no gateway and no model key is set")
        return model

    async def new_generic(self, order: dict[str, Any], world: WorldClient, sha: str) -> None:
        """Discovery by model -> mold v1 checked against the conversation -> gate -> generic desk live."""
        pid, oid, run = order["product_id"], order["order_id"], order["run_id"]
        ext = order.get("ext_order_id") or oid
        model = self._model(order)
        await self._state(order, "discovering", "discovery: the model writes questions for the client's people")
        path, calls = await discover_unknown_mold(world, model, order, self.records)
        mold = load_mold(path)
        released = self._keep(path, mold["version"])
        ledger(self.records, pid, "discovery", order_id=oid, run_id=run, mold=str(released),
               mold_version=mold["version"], questions=mold["built_from"]["questions"],
               defaults=sum(1 for d in mold.get("decisions", []) if d.get("default")), model_calls=calls)

        await self._state(order, "building", "build: generic desk at the release commit with mold v1")
        ledger(self.records, pid, "build", order_id=oid, run_id=run, commit_sha=sha, harness=BUILD_HARNESS,
               product="harness/generic_desk.py")

        await self._state(order, "testing", "gate: offline tests with the mold")
        await self._gate(order, "1", released, sha)
        await self._state(order, "testing", "gate: examiner checks (guards and cases)")
        await self._examine(order, "1", mold, model, with_cases=True)
        await self._practice(order, world)
        await self._hold(order)
        sha = await self._product_commit(order, "1", sha)

        await self._state(order, "deploying", "deploy: start v1, check health, switch live")
        port = await self.versions.start(run, pid, "1", oid, str(released), sha, mold["version"])
        await self.versions.switch(run, pid, "1")
        ledger(self.records, pid, "deploy", order_id=oid, run_id=run, version="1", port=port, commit_sha=sha)

        rel = self._release(pid, "1", sha, f"Generic desk v1, mold v{mold['version']} "
                                           f"({len(mold['rules'])} rules). Build: {BUILD_HARNESS}.")
        await world.read("mark_build_complete", {"order_id": ext, "release": rel})
        release(self.records, pid, "1", sha, ext, run, order.get("virtual_now"))
        ledger(self.records, pid, "release", order_id=oid, run_id=run, version="1", commit_sha=sha)
        await self._state(order, "live", "live: v1 serving", release=rel)

    async def change_generic(self, order: dict[str, Any], world: WorldClient, version: str,
                             live: dict[str, Any], sha: str) -> None:
        """Change order -> mold with a dated policy -> gate -> new version beside the old -> switch."""
        pid, oid, run = order["product_id"], order["order_id"], order["run_id"]
        ext = order.get("ext_order_id") or oid
        await self._state(order, "building", f"build: mold for v{version} from the change order")
        try:
            mold, call = await change_unknown_mold(self._model(order), mold_path(self.records, pid), order)
        except ChangeNotUnderstood as exc:
            raise OrderFailed(str(exc)) from exc
        released = self._keep(mold_path(self.records, pid), mold["version"])
        ledger(self.records, pid, "build", order_id=oid, run_id=run, commit_sha=sha, harness=BUILD_HARNESS,
               mold=str(released), mold_version=mold["version"], changed=mold["changes"][-1]["fields"],
               rules_changed=mold["changes"][-1].get("rules", []), model_calls=[call])

        await self._state(order, "testing", "gate: offline tests with the new mold")
        await self._gate(order, version, released, sha)
        await self._examine(order, version, mold, None, with_cases=False)  # guards only: the change goes live fast
        sha = await self._product_commit(order, version, sha)

        await self._state(order, "deploying", f"deploy: start v{version} beside v{live['version']}, then switch")
        port = await self.versions.start(run, pid, version, oid, str(released), sha, mold["version"])
        old = await self.versions.switch(run, pid, version)
        ledger(self.records, pid, "deploy", order_id=oid, run_id=run, version=version, port=port,
               replaced=old, commit_sha=sha)

        rel = self._release(pid, version, sha, f"Generic desk v{version}, mold v{mold['version']}.")
        await world.read("report_change_live", self._change_live(ext, rel))
        release(self.records, pid, version, sha, ext, run, order.get("virtual_now"))
        ledger(self.records, pid, "release", order_id=oid, run_id=run, version=version, commit_sha=sha)
        await self._state(order, "live", f"live: v{version} serving", release=rel)

    async def _product_commit(self, order: dict[str, Any], version: str, sha: str) -> str:
        """In the sandbox: the product's own commit, pushed to SIMHOURS_GIT_REMOTE; else the harness commit."""
        own = await asyncio.to_thread(product_commit, self.records, order["product_id"], version, order["run_id"],
                                      order.get("ext_order_id") or order["order_id"])
        if own:
            ledger(self.records, order["product_id"], "product_commit", order_id=order["order_id"],
                   run_id=order["run_id"], version=version, commit_sha=own, harness_commit=sha)
        return own or sha

    async def _examine(self, order: dict[str, Any], version: str, mold: dict[str, Any], model: Any,
                       with_cases: bool) -> None:
        """The examiner's checks on the release; a guard failure or an unsafe case blocks it."""
        app = WorldClient(order["world"], "app", connect=self.connect, backoff_s=self.order_backoff_s)
        try:
            tools = await app.list_tools()
        except Exception as exc:  # noqa: BLE001 - without the tool list only the unknown-tool check runs
            log.warning("examiner: could not list the app's tools: %s", exc)
            tools = []
        result = await examine(self.records, mold, version, tools, model,
                               examiner_from(order.get("gateway")) if with_cases else None, with_cases)
        ledger(self.records, order["product_id"], "checks", order_id=order["order_id"], run_id=order["run_id"],
               version=version, passed=result["passed"], summary=result["summary"],
               examiner_model=result["examiner_model"], model_calls=result["model_calls"])
        if not result["passed"]:
            raise OrderFailed(f"examiner checks failed for v{version}: {result['summary']}")

    # ---- rehearsal (a client with no discovery script, e.g. the contract check) ----------------

    async def _stub(self, order: dict[str, Any], world: WorldClient, version: str, sha: str) -> None:
        """No discovery, no gate: start an echo version so the release, webhook and change paths can be tried."""
        pid, oid, run = order["product_id"], order["order_id"], order["run_id"]
        ext = order.get("ext_order_id") or oid  # the id Sim Hours knows
        await self._state(order, "deploying", f"rehearsal: no script for {pid}; deploying stub v{version}")
        port = await self.versions.start(run, pid, version, oid, STUB, sha, None)
        old = await self.versions.switch(run, pid, version)
        ledger(self.records, pid, "deploy", order_id=oid, run_id=run, version=version, port=port, stub=True)
        rel = self._release(pid, version, sha, "Rehearsal stub: answers every delivery, changes nothing.")
        if order["kind"] == "new_product":
            await world.read("mark_build_complete", {"order_id": ext, "release": rel})
        else:
            await world.read("report_change_live", self._change_live(ext, rel))
        ledger(self.records, pid, "release", order_id=oid, run_id=run, version=version, replaced=old, stub=True)
        await self._state(order, "live", f"live: stub v{version} serving", release=rel)

    def _release(self, pid: str, version: str, sha: str, notes: str) -> dict[str, Any]:
        """The release record Sim Hours expects (its Release schema): only valid fields, no nulls."""
        rel: dict[str, Any] = {"product_id": pid, "version": version, "repo_url": REPO_URL, "notes": notes[:1800]}
        if SHA.fullmatch(sha or ""):
            rel["commit_sha"] = sha
        base = self.settings.public_url
        if base:
            rel["webhook_url"] = f"{base}/webhooks/{pid}"
            rel["endpoints"] = {"health": f"{base}/health", "mcp": f"{base}/mcp"}
        return rel

    @staticmethod
    def _change_live(order_id: str, rel: dict[str, Any]) -> dict[str, Any]:
        args = {"order_id": order_id, "version": rel["version"]}
        for key in ("commit_sha", "endpoints"):
            if key in rel:
                args[key] = rel[key]
        return args

    # ---- stages ------------------------------------------------------------------------

    async def _gate(self, order: dict[str, Any], version: str, mold: Path, sha: str) -> None:
        result = await self.gate(self.records, order["product_id"], version, mold, sha)
        ledger(self.records, order["product_id"], "gate", order_id=order["order_id"], run_id=order["run_id"],
               version=version, passed=result["passed"], summary=result["summary"], commit_sha=sha)
        if not result["passed"]:
            raise OrderFailed(f"gate failed for v{version}: {result['summary']}")

    async def _hold(self, order: dict[str, Any]) -> None:
        """HOLD_BEFORE_DEPLOY=1: wait for data/GO (or hold_max_s) before v1 goes live.

        Lets a person check the run's real tools and data on the practice copy and adjust the product code
        (mounted into the container) before deployment. The order phase's virtual clock waits meanwhile.
        """
        if not self.settings.hold_before_deploy:
            return
        go = self.settings.db_path.parent / "GO"
        go.unlink(missing_ok=True)  # each run waits for its own go
        await self._state(order, "testing", f"hold: waiting for {go} before deploying")
        ledger(self.records, order["product_id"], "hold", order_id=order["order_id"], run_id=order["run_id"])
        waited = 0.0
        while not go.exists() and waited < self.settings.hold_max_s:
            await asyncio.sleep(2.0)
            waited += 2.0
        ledger(self.records, order["product_id"], "hold_released", order_id=order["order_id"],
               run_id=order["run_id"], waited_s=round(waited), by="go file" if go.exists() else "time limit")

    async def _practice(self, order: dict[str, Any], world: WorldClient) -> None:
        """Reduced on Wednesday (GAPS G22): reset the practice services, read `view`, reset again.

        Not fatal: a failure is recorded and the release goes on.
        """
        steps: list[str] = []
        try:
            for tool, args in (("practice_reset", {}), ("view", {}), ("practice_reset", {})):
                await world.read(tool, args)
                steps.append(tool)
            ok, note = True, "reset, view, reset"
        except WorldError as exc:
            ok, note = False, str(exc)[:200]
        ledger(self.records, order["product_id"], "practice", order_id=order["order_id"], run_id=order["run_id"],
               ok=ok, steps=steps, note=note)

    # ---- helpers -----------------------------------------------------------------------

    async def _capture_world(self, order: dict[str, Any], factory: WorldClient) -> None:
        """Record the world's real shapes (tool schemas per token, `view`) for the contract check. Never fatal."""
        data_dir = self.settings.db_path.parent
        app = WorldClient(order["world"], "app", connect=self.connect)
        for kind, call in (("world_tools_factory", factory.list_tools), ("world_tools_app", app.list_tools),
                           ("view", lambda: factory.read("view"))):
            try:
                found = await call()
            except Exception as exc:  # noqa: BLE001
                found = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
            capture(data_dir, kind, {"order_id": order["order_id"], "kind": order["kind"], "result": found})

    def _factory(self, order: dict[str, Any]) -> WorldClient:
        return WorldClient(order["world"], "factory", kill_switch=self.settings.kill_switch_on, connect=self.connect,
                           backoff_s=self.order_backoff_s)

    def _keep(self, path: Path, mold_version: int) -> Path:
        """A frozen copy per mold version, so a restarted v1 never picks up v2's mold."""
        kept = path.with_name(f"mold.v{mold_version}.yaml")
        shutil.copyfile(path, kept)
        return kept

    async def _state(self, order: dict[str, Any], state: str, stage: str, note: str | None = None,
                     release: dict[str, Any] | None = None) -> None:
        log.info("order %s: %s (%s)", order["order_id"], state, stage)
        await asyncio.to_thread(self.store.update_order, order["order_id"], state, stage, note, release)
