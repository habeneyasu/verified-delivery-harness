"""Gate check on a generic product's released mold (runs only inside the gate, with GATE_MOLD set).

A version goes live only if its mold is complete: every value and rule has a source in the
conversation or is a marked default with its reason, the approval limit (if any) is a number,
and the policies are dated in order.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from harness.mold import load_mold, parse_time

MOLD = os.environ.get("GATE_MOLD")


def _mold() -> dict:
    return load_mold(Path(MOLD))


pytestmark = pytest.mark.skipif(not MOLD or _mold().get("kind") != "generic",
                                reason="gate only, for a generic mold (GATE_MOLD)")


def _sourced(src: dict) -> bool:
    return bool(src) and (src.get("default") and src.get("reason") or src.get("q") or src.get("request")
                          or src.get("change_order"))


def test_mold_has_rules() -> None:
    for p in _mold()["policies"]:
        assert p.get("rules"), f"policy v{p['version']} has no rules"


def test_every_rule_and_value_has_a_source_or_a_marked_default() -> None:
    for p in _mold()["policies"]:
        for r in p["rules"]:
            assert _sourced(r["source"]), f"rule {r['id']} has no source and is not a marked default"
        first = p["version"] == 1
        for name in p["sources"] if not first else p["values"]:
            assert _sourced(p["sources"].get(name, {})), f"value {name} has no source"


def test_approval_limit_is_a_number() -> None:
    for p in _mold()["policies"]:
        if p["values"].get("approval_limit") is not None:  # None: nobody stated one, so none is used
            v = p["values"]["approval_limit"]
            float(str(v).replace("$", "").replace(",", ""))  # raises if it is not a number


def test_policies_are_dated_in_order() -> None:
    policies = _mold()["policies"]
    assert policies[0]["effective_from"] is None
    times = [parse_time(p["effective_from"]) for p in policies[1:]]
    assert times == sorted(times)
