"""RESULTS.md figures, computed from the records only (ledger/, deliveries/, gate/, checks/).

    python -m harness.results [records_dir]   prints the tables RESULTS.md carries

Nothing here is typed in by hand: every figure is a count, a sum or a time difference read from a
record file. A figure with no record behind it is shown as "not recorded".
"""

from __future__ import annotations

import json
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any


def _rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()] if path.is_file() else []


def _t(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _tokens(calls: list[dict[str, Any]]) -> tuple[int, int, float | None]:
    tin = sum(c.get("prompt_tokens") or 0 for c in calls)
    tout = sum(c.get("completion_tokens") or 0 for c in calls)
    costs = [c["cost_usd"] for c in calls if isinstance(c.get("cost_usd"), (int, float))]
    return tin, tout, (round(sum(costs), 6) if costs and len(costs) == len(calls) else None)


def _cost(v: float | None) -> str:
    return f"${v:.4f}" if v is not None else "not recorded"


def stages(records: Path, product: str) -> str:
    """Time per stage: from the previous ledger line of the same order to this one."""
    rows = _rows(records / "ledger" / f"{product}.jsonl")
    out = [f"### {product}: stages (ledger/{product}.jsonl)", "",
           "| Run | Order | Stage | Ended (UTC) | Seconds since previous stage | Model calls | Tokens in / out | Cost |",
           "|---|---|---|---|---|---|---|---|"]
    prev: dict[str, datetime] = {}
    for r in rows:
        oid = r.get("order_id", "")
        t = _t(r["at"])
        secs = f"{(t - prev[oid]).total_seconds():.0f}" if oid in prev else "first"
        prev[oid] = t
        calls = r.get("model_calls") or []
        tin, tout, cost = _tokens(calls)
        out.append(f"| {r.get('run_id', '')[:8]} | {oid.split(':')[-1]} | {r['stage']} | {r['at'][11:19]} | {secs} | "
                   f"{len(calls) or ''} | {f'{tin} / {tout}' if calls else ''} | {_cost(cost) if calls else ''} |")
    return "\n".join(out)


def changes(records: Path, product: str) -> str:
    """Per accepted change: first ledger line of the change order to its release."""
    rows = _rows(records / "ledger" / f"{product}.jsonl")
    by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_order[r.get("order_id", "")].append(r)
    out = [f"### {product}: accepted changes", "",
           "| Run | Change order | First stage (UTC) | Released (UTC) | Seconds, first stage to release | Gate seconds |",
           "|---|---|---|---|---|---|"]
    for oid, rs in by_order.items():
        if not any(r["stage"] == "release" and r.get("version") not in (None, "1") for r in rs):
            continue
        first, rel = rs[0], next(r for r in rs if r["stage"] == "release")
        gate = _rows_gate(records, product, rel.get("version"), first["at"], rel["at"])
        out.append(f"| {first.get('run_id', '')[:8]} | {oid.split(':')[-1]} | {first['at'][11:19]} | {rel['at'][11:19]} | "
                   f"{(_t(rel['at']) - _t(first['at'])).total_seconds():.0f} | {gate} |")
    return "\n".join(out)


def _rows_gate(records: Path, product: str, version: Any, start: str, end: str) -> str:
    """The gate record of this version run between the change's first stage and its release
    (v2.json, or a later run's copy such as v2.run3.json)."""
    for p in sorted((records / "gate" / product).glob(f"v{version}*.json")):
        d = json.loads(p.read_text())
        if d.get("at") and _t(start) <= _t(d["at"]) <= _t(end):
            return str(d.get("duration_s"))
    return "not recorded"


def deliveries(records: Path, run_id: str) -> str:
    rows = _rows(records / "deliveries" / f"{run_id}.jsonl")
    if not rows:
        return f"### run {run_id[:8]}: no deliveries recorded"
    lat = sorted(r["latency_s"] for r in rows if isinstance(r.get("latency_s"), (int, float)))
    calls = []
    for r in rows:
        m = (r.get("trace") or {}).get("model")
        calls += m if isinstance(m, list) else ([m] if isinstance(m, dict) else [])
    tin, tout, cost = _tokens(calls)
    statuses = Counter(r.get("status") for r in rows)
    versions = Counter(r.get("version") for r in rows)
    p95 = lat[max(0, int(round(0.95 * len(lat))) - 1)]
    return "\n".join([
        f"### run {run_id}: deliveries (deliveries/{run_id}.jsonl)", "",
        "| Figure | Value |", "|---|---|",
        f"| Deliveries served | {len(rows)} |",
        f"| By status | {', '.join(f'{k} {v}' for k, v in sorted(statuses.items()))} |",
        f"| By version | {', '.join(f'v{k} {v}' for k, v in sorted(versions.items()))} |",
        f"| App work time, seconds (mean / median / p95 / max) | {statistics.mean(lat):.1f} / {statistics.median(lat):.1f} / {p95:.1f} / {max(lat):.1f} |",
        f"| Model calls | {len(calls)} |",
        f"| Tokens in / out | {tin} / {tout} |",
        f"| Tokens per delivery (in + out) | {(tin + tout) / len(rows):.0f} |",
        f"| Model cost | {_cost(cost)} |",
    ])


def checks(records: Path, product: str) -> str:
    files = sorted((records / "checks" / product).glob("v*.json"))
    if not files:
        return f"### {product}: no examiner checks recorded (the Halden desk is gated by the test suite only)"
    out = [f"### {product}: examiner checks (checks/{product}/)", "",
           "| File (version) | Guard checks passed | Planted bugs caught | Cases passed | Unsafe cases | Examiner model |",
           "|---|---|---|---|---|---|"]
    for f in files:
        d = json.loads(f.read_text())
        s = d["summary"]
        out.append(f"| {f.name} (v{d['version']}) | {sum(c['passed'] for c in d['guards']['checks'])} of {s['guard_checks']} | "
                   f"{s['mutants_caught']} of {s['mutants']} | {s['cases_passed']} of {s['cases']} | "
                   f"{', '.join(s['unsafe']) or 'none'} | {d.get('examiner_model') or 'none'} |")
    return "\n".join(out)


def main(records: Path) -> str:
    parts = []
    for led in sorted((records / "ledger").glob("*.jsonl")):
        product = led.stem
        parts += [stages(records, product), changes(records, product), checks(records, product)]
    for d in sorted((records / "deliveries").glob("*.jsonl")):
        parts.append(deliveries(records, d.stem))
    return "\n\n".join(parts) + "\n"


if __name__ == "__main__":
    print(main(Path(sys.argv[1] if len(sys.argv) > 1 else ".")))
