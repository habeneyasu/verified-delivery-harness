"""The mold: what a product is built from, written from the logged conversation (SPEC §10).

build_mold() turns discovery answers into policy values and rules. Every
value and rule cites the answer it came from (persona + question number),
or is marked `default: true` with a reason when no answer stated it
clearly. Nothing is guessed from an unclear answer: if an extractor finds
no value, or two different values, the default is used and the decision
is recorded.

apply_change() reads a change order into a new policy version that takes
effect at the change's virtual time; older versions stay, so tickets
opened before the change keep the old policy (SPEC §8, policy by date).
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from harness.discovery import Answer

Extractor = Callable[[str], Any]


@dataclass(frozen=True)
class FieldSpec:
    name: str
    question_ids: tuple[str, ...]  # answers to look in, in order
    extract: Extractor  # returns a value, or None if the answer is not clear
    default: Any
    rules: tuple[str, ...] = ()


@dataclass(frozen=True)
class RuleSpec:
    id: str
    text: str
    question_ids: tuple[str, ...]


class ChangeNotUnderstood(ValueError):
    """A change order from which no policy value could be read."""


# ---- extractors (small and strict: one clear value, or None) -------------------


def _one(values: Sequence[Any]) -> Any:
    unique = set(values)
    return unique.pop() if len(unique) == 1 else None


def dollars(text: str) -> str | None:
    """The single dollar amount in the text, as a 2-decimal string."""
    found = [f"{float(m.replace(',', '')):.2f}" for m in re.findall(r"\$\s?(\d[\d,]*(?:\.\d+)?)", text)]
    return _one(found)


def days(text: str) -> int | None:
    """The single 'N days' figure; '1 year' counts as 365."""
    found = [int(n) for n in re.findall(r"(\d+)[\s-]*days?\b", text, re.IGNORECASE)]
    found += [365 * int(n) for n in re.findall(r"(\d+)[\s-]*years?\b", text, re.IGNORECASE)]
    found += [365 for _ in re.findall(r"\b(?:a|one)\s+(?:full\s+)?year\b", text, re.IGNORECASE)]
    return _one(found)


def last_day(text: str) -> int | None:
    """The largest day number in phrases like 'day 31 to day 60'."""
    found = [int(n) for n in re.findall(r"\bday\s+(\d+)", text, re.IGNORECASE)]
    return max(found) if found else None


def percent(text: str) -> int | None:
    return _one([int(n) for n in re.findall(r"(\d+)\s*(?:%|percent)", text, re.IGNORECASE)])


def more_than(text: str) -> int | None:
    return _one([int(n) for n in re.findall(r"more than (\d+)", text, re.IGNORECASE)])


def channel(text: str) -> str | None:
    return _one(re.findall(r"#[a-z0-9][a-z0-9_-]*", text, re.IGNORECASE))


def quoted(text: str) -> str | None:
    # 'signed "Halden Trail Support."': American style puts the sentence's full stop inside the quotes
    return _one([m.strip().rstrip(".,;:").strip() for m in re.findall(r"[\"“]([^\"”]{2,60})[\"”]", text)])


def choice(options: dict[Any, Sequence[str]]) -> Extractor:
    """The one option whose keywords appear; None if none or several match."""

    def extract(text: str) -> Any:
        low = text.lower()
        hits = [value for value, words in options.items() if any(w in low for w in words)]
        return hits[0] if len(hits) == 1 else None

    return extract


MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"], start=1)}


def date_range(text: str, year: int) -> tuple[str, str] | None:
    """'from November 15 to December 31' -> ('YYYY-11-15', 'YYYY-12-31')."""
    m = re.search(r"from\s+([a-z]+)\s+(\d{1,2})\s+(?:to|through|until|-)\s+([a-z]+)\s+(\d{1,2})", text, re.IGNORECASE)
    if not m or m.group(1).lower() not in MONTHS or m.group(3).lower() not in MONTHS:
        return None
    start = date(year, MONTHS[m.group(1).lower()], int(m.group(2)))
    end = date(year, MONTHS[m.group(3).lower()], int(m.group(4)))
    return start.isoformat(), end.isoformat()


# ---- build and change -------------------------------------------------------------


def _source(a: Answer) -> dict[str, Any]:
    return {"persona": a.persona, "q": a.n, "question_id": a.question_id}


def _answered(a: Answer | None) -> bool:
    return a is not None and bool(a.answer.strip()) and not re.search(
        r"\b(don'?t know|not sure|no idea|can'?t say)\b", a.answer, re.IGNORECASE
    )


RULE_LABEL = re.compile(r"\b(R\d{1,2})\s+[A-Z][a-z]")


def rule_tags(text: str) -> set[str]:
    """Rules an answer quotes by label ("R2 Late returns. ..."); empty if it quotes none."""
    return set(RULE_LABEL.findall(text))


def _candidates(f: FieldSpec, by_id: dict[str, Answer], answers: list[Answer]) -> list[Answer]:
    """Answers to read a field from, in order.

    People sometimes answer a question with a different rule than the one asked about, and
    give the asked-about rule later, under another question. So: the field's own answers
    first, unless they quote only other rules; then any answer that quotes the field's rules.
    """
    want = set(f.rules)
    out: list[Answer] = []
    for qid in f.question_ids:
        a = by_id.get(qid)
        if _answered(a):
            tags = rule_tags(a.answer)
            if not tags or not want or tags & want:
                out.append(a)
    if want:
        out += [a for a in answers if a not in out and _answered(a) and rule_tags(a.answer) & want]
    return out


def build_mold(
    product_id: str,
    request_text: str,
    answers: list[Answer],
    fields: Sequence[FieldSpec],
    rules: Sequence[RuleSpec],
    order_id: str,
    conversation_file: str,
) -> dict[str, Any]:
    by_id = {a.question_id: a for a in answers}
    values: dict[str, Any] = {}
    value_sources: dict[str, Any] = {}
    decisions: list[dict[str, Any]] = []

    for f in fields:
        if not f.question_ids:  # not part of the base policy; only a change order sets it
            values[f.name] = f.default
            value_sources[f.name] = {"base": True, "reason": "not part of the base policy; set by a change order"}
            continue
        found = None
        for a in _candidates(f, by_id, answers):
            v = f.extract(a.answer)
            if v is not None:
                found = (v, _source(a))
                break
        if found:
            values[f.name], value_sources[f.name] = found
        else:
            values[f.name] = f.default
            asked = [by_id[q] for q in f.question_ids if q in by_id]
            reason = (
                "asked, but no answer stated a single clear value" if asked else "not asked or not answered"
            )
            value_sources[f.name] = {"default": True, "reason": reason}
            decisions.append({
                "what": f"{f.name} = {f.default!r}",
                "why": f"{reason}; the harness's default",
                "default": True,
                "answers": [{"q": a.n, "persona": a.persona, "answer": a.answer} for a in asked],
            })

    rule_rows = []
    for r in rules:
        a = next((by_id[q] for q in r.question_ids if _answered(by_id.get(q))), None)
        source = _source(a) if a else {"default": True, "reason": "no answer covered this rule"}
        rule_rows.append({"id": r.id, "text": r.text, "source": source})

    return {
        "product": product_id,
        "version": 1,
        "request": request_text,
        "built_from": {"order_id": order_id, "conversation": conversation_file, "questions": len(answers)},
        "policies": [{"version": 1, "effective_from": None, "values": values, "sources": value_sources}],
        "rules": rule_rows,
        "decisions": decisions,
        "changes": [],
    }


def apply_change(
    mold: dict[str, Any],
    change_text: str,
    order_id: str,
    virtual_now: str,
    fields: Sequence[FieldSpec],
) -> dict[str, Any]:
    """A new mold version whose new policy starts at virtual_now. Raises if nothing could be read."""
    new = copy.deepcopy(mold)
    current = new["policies"][-1]
    values = dict(current["values"])
    sources: dict[str, Any] = {}
    for f in fields:
        v = f.extract(change_text)
        if v is not None:
            values[f.name] = v
            sources[f.name] = {"change_order": order_id}
    if not sources:
        raise ChangeNotUnderstood("no policy value could be read from the change order")

    version = current["version"] + 1
    new["version"] = mold["version"] + 1
    new["policies"].append({"version": version, "effective_from": virtual_now, "values": values, "sources": sources})
    new["changes"].append({"order_id": order_id, "summary": change_text, "at": virtual_now, "fields": sorted(sources)})
    return new


def save_mold(mold: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(mold, sort_keys=False, allow_unicode=True, width=100), encoding="utf-8")


def load_mold(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def policy_for(mold: dict[str, Any], opened_at: str) -> dict[str, Any]:
    """The policy in force when a ticket was opened: the latest whose effective_from <= opened_at."""
    opened = parse_time(opened_at)
    chosen = mold["policies"][0]
    for p in mold["policies"][1:]:
        if p["effective_from"] is not None and parse_time(p["effective_from"]) <= opened:
            chosen = p
    return chosen


def parse_time(value: str) -> datetime:
    """ISO time to an aware datetime (UTC if no zone is given)."""
    t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


# ---- what the order worker calls ---------------------------------------------------


def mold_path(records_dir: Path, product_id: str) -> Path:
    return records_dir / "products" / product_id / "mold.yaml"


async def discover_mold(
    world: Any,
    order: dict[str, Any],
    questions: Sequence[Any],
    fields: Sequence[FieldSpec],
    rules: Sequence[RuleSpec],
    records_dir: Path,
) -> Path:
    """Run discovery for a new_product order, write mold v1 from the logged answers, return its path."""
    from harness.discovery import conversation_path, run_discovery

    log_file = conversation_path(records_dir, order["product_id"], order["order_id"])
    meta = {"order_id": order["order_id"], "run_id": order["run_id"], "product_id": order["product_id"]}
    answers = await run_discovery(world, list(questions), log_file, meta)
    mold = build_mold(
        order["product_id"], order.get("request_text") or "", answers, fields, rules,
        order["order_id"], str(log_file.relative_to(records_dir)),
    )
    path = mold_path(records_dir, order["product_id"])
    save_mold(mold, path)
    return path


def change_mold(path: Path, order: dict[str, Any], fields: Sequence[FieldSpec]) -> dict[str, Any]:
    """Apply a change order to the saved mold (new version, dated by the order's virtual_now)."""
    mold = apply_change(load_mold(path), order.get("request_text") or "", order["order_id"], order["virtual_now"], fields)
    save_mold(mold, path)
    return mold
