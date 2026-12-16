"""Discovery: ask the client's people, log every answer (SPEC §7 step 2, §10).

Generic engine; the questions for a product live in its script
(e.g. harness/halden_trail/script.py). Every question and answer is appended
to conversations/<product_id>/<order_id>.jsonl, the evidence each mold
rule cites. On a restart, questions already in the log are not asked again
(each one spends the order's budget of 60).
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harness.world import WorldClient, WorldError

log = logging.getLogger("harness.discovery")

MAX_QUESTIONS = 40  # the world allows 60 per order; keep a buffer (SPEC §10)
MAX_QUESTION_CHARS = 500


@dataclass(frozen=True)
class Question:
    id: str  # stable id within the script, e.g. "tomas-approval-limit"
    persona: str  # persona_id as the world names it
    text: str
    rules: tuple[str, ...] = ()  # rules this question is about, e.g. ("R10",)


@dataclass
class Answer:
    n: int  # question number in this order's conversation (1-based); molds cite it
    question_id: str
    persona: str
    question: str
    answer: str
    rules: list[str] = field(default_factory=list)


def conversation_path(records_dir: Path, product_id: str, order_id: str) -> Path:
    return records_dir / "conversations" / product_id / f"{order_id}.jsonl"


def load_conversation(path: Path) -> list[Answer]:
    if not path.is_file():
        return []
    answers = []
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        answers.append(Answer(**{k: row[k] for k in ("n", "question_id", "persona", "question", "answer", "rules")}))
    return answers


def _text(answer: Any) -> str:
    """ask_person returns text; the SDK may wrap it as {"result": "..."}."""
    if isinstance(answer, dict) and set(answer) == {"result"}:
        answer = answer["result"]
    if isinstance(answer, dict):  # e.g. {"answer": "...", "persona_id": ...}
        for key in ("answer", "reply", "text", "message", "content"):
            if isinstance(answer.get(key), str):
                return answer[key]
    return answer if isinstance(answer, str) else json.dumps(answer)


async def run_discovery(
    world: WorldClient,
    script: list[Question],
    log_path: Path,
    meta: dict[str, Any],
    max_questions: int = MAX_QUESTIONS,
) -> list[Answer]:
    """Ask the script's questions of the people the world offers; return all answers (old + new)."""
    view = await world.read("view")
    people = _persona_ids(view)
    names = _persona_names(view)
    answers = load_conversation(log_path)
    asked = {a.question_id for a in answers}
    log_path.parent.mkdir(parents=True, exist_ok=True)

    for q in script:
        if q.id in asked:
            continue
        if len(answers) >= max_questions:
            log.warning("question budget reached (%d); %s not asked", max_questions, q.id)
            break
        persona = _resolve(q.persona, people, names)
        if people and persona is None:
            log.warning("persona %r not in this run; %s not asked", q.persona, q.id)
            continue
        persona = persona or q.persona
        text = q.text[:MAX_QUESTION_CHARS]
        try:
            reply = _text(await world.read("ask_person", {"persona_id": persona, "question": text}))
        except WorldError as exc:
            log.warning("ask_person %s failed: %s", q.id, exc)
            continue
        a = Answer(len(answers) + 1, q.id, q.persona, text, reply, list(q.rules))
        answers.append(a)
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({**meta, **a.__dict__, "at": time.time()}) + "\n")
    return answers


def _persona_ids(view: Any) -> set[str]:
    """Persona ids from `view`, read defensively (shape confirmed in the contract check)."""
    if not isinstance(view, dict):
        return set()
    people = view.get("people") or view.get("personas") or []
    ids = set()
    for p in people:
        if isinstance(p, str):
            ids.add(p)
        elif isinstance(p, dict):
            ids.add(str(p.get("persona_id") or p.get("id") or p.get("name", "")))
    return ids - {""}


def _persona_names(view: Any) -> dict[str, str]:
    """id -> display name, lower case ("Rosa Mendes · Head of customer operations")."""
    out: dict[str, str] = {}
    if isinstance(view, dict):
        for p in view.get("people") or view.get("personas") or []:
            if isinstance(p, dict):
                pid = str(p.get("persona_id") or p.get("id") or "")
                if pid:
                    out[pid] = str(p.get("display_name") or p.get("name") or "").lower()
    return out


def _resolve(name: str, people: set[str], names: dict[str, str]) -> str | None:
    """The script's short name ("tomas") -> the run's persona id: exact, prefix, or in the display name."""
    if name in people:
        return name
    plain = name.lower()
    for pid in sorted(people):
        folded = pid.lower().replace("á", "a")
        if folded.startswith(plain) or plain in names.get(pid, "").replace("á", "a"):
            return pid
    return None
