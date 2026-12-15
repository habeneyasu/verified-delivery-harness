"""Captures of what Sim Hours actually sends (task 6, GAPS G8).

The contract check shows the real shapes: submit_order arguments, deliver
payloads, the world's tool list with input schemas, and `view`. They go to
data/captures.jsonl (gitignored, next to the database), with every token,
secret or key replaced by "<redacted>", so the code can be fixed from
evidence instead of guesses.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from harness.records import append_jsonl, now_iso

SECRET_KEY = re.compile(r"token|secret|password|authorization|api_?key|^key$", re.IGNORECASE)


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: "<redacted>" if SECRET_KEY.search(str(k)) and v else redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def capture(data_dir: Path, kind: str, data: Any) -> None:
    """Never raises: a capture must not break a call."""
    try:
        append_jsonl(data_dir / "captures.jsonl", {"at": now_iso(), "kind": kind, "data": redact(data)})
    except Exception:  # noqa: BLE001
        pass
