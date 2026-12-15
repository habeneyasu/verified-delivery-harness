"""Versions tests with real app processes (echo desk): switch under load, watchdog, restart."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from harness.db import Store
from harness.versions import Versions

RUN, PRODUCT = "run-1", "halden-trail"


@pytest.fixture
def env(tmp_path: Path):
    store = Store(tmp_path / "h.db")
    store.init()
    store.save_order({"order_id": "o1", "run_id": RUN, "kind": "new_product", "product_id": PRODUCT,
                      "world": {"mcp_url": "x", "factory_token": "f", "app_token": "a"}}, {})
    echo_log = tmp_path / "echo.jsonl"
    echo_log.touch()

    def versions(**kw) -> Versions:
        return Versions(store, desk="echo", extra_args=["--echo-log", str(echo_log)], **kw)

    def processed() -> list[dict]:
        return [json.loads(l) for l in echo_log.read_text().splitlines()]

    return store, versions, processed


def deliver(v: Versions, rid: str, sleep: float = 0.3):
    return v.route(RUN, PRODUCT, rid, "ticket.created", None, {"request_id": rid, "sleep": sleep})


def test_switch_under_load_drops_nothing_and_serves_each_once(env) -> None:
    store, versions, processed = env

    async def scenario():
        v = versions()
        try:
            await v.start(RUN, PRODUCT, "1", "o1", "mold.yaml")
            await v.switch(RUN, PRODUCT, "1")
            tasks, after_switch = [], []
            for wave in range(5):
                if wave == 2:
                    await v.start(RUN, PRODUCT, "2", "o1", "mold.yaml")  # v2 beside v1, while traffic continues
                    await v.switch(RUN, PRODUCT, "2")
                for i in range(10):
                    rid = f"r{wave}-{i}"
                    tasks.append(asyncio.create_task(deliver(v, rid)))
                    if wave >= 2:
                        after_switch.append(rid)
                await asyncio.sleep(0.15)
            results = await asyncio.gather(*tasks)
            for _ in range(100):  # the old version drains, then stops
                if (RUN, PRODUCT, "1") not in v.procs:
                    break
                await asyncio.sleep(0.1)
            return results, after_switch, v
        finally:
            v.stop_all()

    results, after_switch, v = asyncio.run(scenario())
    assert len(results) == 50 and all(r.status == "handled" for r in results)
    served = {r.request_id: r.served_by_version for r in results}
    assert {served[rid] for rid in after_switch} == {"2"}  # new deliveries go to the new version
    assert "1" in served.values()  # earlier ones were served by v1
    done = [p["request_id"] for p in processed()]
    assert sorted(done) == sorted(served) and len(done) == len(set(done))  # each processed exactly once
    for p in processed():
        assert p["version"] == served[p["request_id"]]  # attributed to the version that did the work
    assert (RUN, PRODUCT, "1") not in v.procs
    assert store.version_get(RUN, PRODUCT, "1")["health"] == "stopped"
    assert store.version_get(RUN, PRODUCT)["version"] == "2"


def test_watchdog_answers_deferred_and_the_work_still_finishes(env) -> None:
    store, versions, processed = env

    async def scenario():
        v = versions(deadline_s=2.0, margin_s=1.5)  # stop waiting after 0.5 s
        try:
            await v.start(RUN, PRODUCT, "1", "o1", "mold.yaml")
            await v.switch(RUN, PRODUCT, "1")
            started = time.monotonic()
            r = await deliver(v, "slow", sleep=2.0)
            answered_in = time.monotonic() - started
            await asyncio.sleep(2.5)
            return r, answered_in
        finally:
            v.stop_all()

    r, answered_in = asyncio.run(scenario())
    assert r.status == "deferred" and r.served_by_version == "1" and answered_in < 1.5
    assert [p["request_id"] for p in processed()] == ["slow"]  # finished in the background


def test_live_version_not_running_is_restarted(env) -> None:
    store, versions, processed = env

    async def scenario():
        first = versions()
        await first.start(RUN, PRODUCT, "1", "o1", "mold.yaml")
        await first.switch(RUN, PRODUCT, "1")
        first.stop_all()  # the front door restarted: nothing runs, the live row remains
        second = versions()
        try:
            return await deliver(second, "after-restart")
        finally:
            second.stop_all()

    r = asyncio.run(scenario())
    assert r.status == "handled" and r.served_by_version == "1"


def test_no_live_version_is_rejected(env) -> None:
    store, versions, processed = env
    r = asyncio.run(deliver(versions(), "x"))
    assert r.status == "rejected"
