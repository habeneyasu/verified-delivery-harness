"""The gate (SPEC §11): the offline test suite must pass before a version goes live.

It runs pytest at the current commit with GATE_MOLD pointing at the mold
being released, so tests/test_gate_mold.py checks the brief's examples
against the policy discovery actually wrote, not only against fixtures.
No live calls: the suite uses fake worlds. The result is saved to
gate/<product_id>/v<N>.json.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from harness.records import gate_path, now_iso

GATE_TIMEOUT_S = 300


async def run_gate(records_dir: Path, product_id: str, version: str, mold: Path, commit: str,
                   tests: list[str] | None = None, repo_dir: Path = Path(".")) -> dict[str, Any]:
    targets = tests or ["tests"]
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *targets]
    env = {**os.environ, "GATE_MOLD": str(Path(mold).resolve())}
    started = time.monotonic()
    if not all((repo_dir / t.split("::")[0]).exists() for t in targets):
        out, code = f"tests not found in {repo_dir.resolve()}", 2
    else:
        proc = await asyncio.create_subprocess_exec(*cmd, cwd=repo_dir, env=env, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.STDOUT)
        try:
            raw, _ = await asyncio.wait_for(proc.communicate(), GATE_TIMEOUT_S)
            out, code = raw.decode(errors="replace"), proc.returncode
        except TimeoutError:
            proc.kill()
            out, code = f"gate timed out after {GATE_TIMEOUT_S} s", 124
    tail = [line for line in out.strip().splitlines() if line.strip()][-1:] or [""]
    result = {
        "product_id": product_id,
        "version": version,
        "commit_sha": commit,
        "mold": str(mold),
        "command": " ".join(["pytest", "-q", *targets]),
        "passed": code == 0,
        "exit_code": code,
        "summary": tail[0],
        "counts": {k: int(n) for n, k in re.findall(r"(\d+) (passed|failed|skipped|error)", tail[0])},
        "failures": [line for line in out.splitlines() if line.startswith(("FAILED", "ERROR"))][:50],
        "duration_s": round(time.monotonic() - started, 2),
        "at": now_iso(),
        "live_calls": 0,
    }
    path = gate_path(records_dir, product_id, version)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result
