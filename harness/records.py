"""The records a run leaves behind (SPEC §12).

    deliveries/<run_id>.jsonl      one line per delivery, with its trace
    ledger/<product_id>.jsonl      one line per stage (discovery, build, gate, practice, deploy, release)
    gate/<product_id>/v<N>.json    the gate's result at the release commit
    RELEASES.md                    one row per release

Lines are appended with one write each, so the front door and the app
processes can share a file. Records never hold tokens or secrets.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("harness.records")
BUILD_HARNESS = "claude-code, directed by a person"  # Wednesday's honest build note (SPEC §2, §12)
RELEASES_HEADER = "# Releases\n\n| Product | Version | Commit | Order | Run | Virtual time | Released at (UTC) |\n|---|---|---|---|---|---|---|\n"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(row, default=str, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def _safe_append(path: Path, row: dict[str, Any]) -> None:
    """A record that cannot be written is logged, never fatal: the order and the delivery go on."""
    try:
        append_jsonl(path, row)
    except OSError as exc:
        log.error("could not write record %s: %s", path, exc)


def delivery(records_dir: Path, run_id: str, row: dict[str, Any]) -> None:
    _safe_append(records_dir / "deliveries" / f"{run_id}.jsonl", {"at": now_iso(), **row})


def ledger(records_dir: Path, product_id: str, stage: str, **fields: Any) -> None:
    _safe_append(records_dir / "ledger" / f"{product_id}.jsonl", {"at": now_iso(), "stage": stage, **fields})


def gate_path(records_dir: Path, product_id: str, version: str) -> Path:
    return records_dir / "gate" / product_id / f"v{version}.json"


def release(records_dir: Path, product_id: str, version: str, commit_sha: str, order_id: str, run_id: str,
            virtual_now: str | None) -> None:
    path = records_dir / "RELEASES.md"
    try:
        if not path.exists() or path.stat().st_size == 0:
            path.write_text(RELEASES_HEADER, encoding="utf-8")
        f = path.open("a", encoding="utf-8")
    except OSError as exc:
        log.error("could not write %s: %s", path, exc)
        return
    with f:
        f.write(f"| {product_id} | {version} | {commit_sha[:12]} | {order_id} | {run_id} | {virtual_now or ''} | {now_iso()} |\n")


def commit_sha(repo_dir: Path = Path(".")) -> str:
    """COMMIT_SHA from the environment (the image has no .git), else git, else 'unknown'."""
    if os.environ.get("COMMIT_SHA"):
        return os.environ["COMMIT_SHA"]
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_dir, capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


# ---- the product's own repository (the Sim Hours sandbox, Final 2) ------------------------------------

GIT_TIMEOUT_S = 60
APP_CODE = Path(__file__).resolve().parent / "generic_desk.py"


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
    if out.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {out.stderr.strip()[:200]}")  # never echoes the remote URL
    return out.stdout.strip()


def product_commit(records_dir: Path, product_id: str, version: str, run_id: str, order_id: str,
                   env: dict[str, str] | None = None) -> str | None:
    """With SIMHOURS_GIT_REMOTE set: commit the product's mold, conversation, gate and checks records and the
    app's code to its own repository, push it, and return the commit (the release names it). Else None.
    A failure is logged and returns None: the release then names the harness commit."""
    env = dict(os.environ if env is None else env)
    remote = env.get("SIMHOURS_GIT_REMOTE", "").strip()
    if not remote:
        return None
    repo = Path(env.get("SIMHOURS_WORKDIR") or records_dir) / "repos" / product_id
    try:
        repo.mkdir(parents=True, exist_ok=True)
        if not (repo / ".git").exists():
            _git(repo, "init", "-q", "-b", "main")
            _git(repo, "config", "user.name", "verified-delivery-harness")
            _git(repo, "config", "user.email", "harness@verified-delivery.invalid")
        for sub in (f"products/{product_id}", f"conversations/{product_id}", f"gate/{product_id}",
                    f"checks/{product_id}"):
            src = records_dir / sub
            if src.is_dir():
                dst = repo / sub.split("/")[0]
                dst.mkdir(exist_ok=True)
                for f in src.iterdir():
                    if f.is_file():
                        (dst / f.name.replace(":", "_")).write_bytes(f.read_bytes())
        led = records_dir / "ledger" / f"{product_id}.jsonl"
        if led.is_file():
            (repo / "ledger.jsonl").write_bytes(led.read_bytes())
        if APP_CODE.is_file():
            (repo / "app").mkdir(exist_ok=True)
            (repo / "app" / APP_CODE.name).write_bytes(APP_CODE.read_bytes())
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "--allow-empty", "-m", f"{product_id} v{version}: release in run {run_id} (order {order_id})")
        sha = _git(repo, "rev-parse", "HEAD")
        _git(repo, "push", "-q", remote, f"HEAD:refs/heads/{product_id}")
        return sha
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        log.error("product commit for %s v%s not pushed: %s", product_id, version, exc)
        return None
