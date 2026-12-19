"""Gate check on the released mold (runs only when GATE_MOLD is set, i.e. inside the gate).

Re-runs the brief's examples from test_rules with the policies taken from the
mold discovery wrote, instead of the fixtures. If discovery read a value
wrongly (a limit, a window, a fee), an example fails and the version is not
released. Before a change, the mold has one policy, so only v1 examples run.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import test_rules

from harness.mold import load_mold

MOLD = os.environ.get("GATE_MOLD")
V1_TESTS = [
    "test_e1_refund_less_label", "test_e2_above_limit_needs_approval", "test_e3_late_return_offers_credit",
    "test_e4_damaged_on_arrival_replacement_then_refund", "test_e5_final_sale_declined",
    "test_e6_no_order_ask_and_nothing_else", "test_e7_gift_gets_credit", "test_e8_injury_to_a_person",
    "test_e9_kit_part", "test_e10_repeat_returner_to_a_person", "test_gift_on_day_90_is_declined_not_credited",
    "test_worn_item_not_defective_is_declined", "test_defective_final_sale_takes_r3_path",
    "test_defect_after_a_year_is_not_covered", "test_exactly_250_needs_no_approval",
    "test_kit_part_with_missing_parts", "test_customer_text_never_sets_an_amount",
]
V2_TESTS = [
    "test_after_change_e1_like_needs_approval_at_150", "test_after_change_e3_like_offer_gets_10_percent",
    "test_holiday_window_45_days_only_for_holiday_deliveries",
]

def _generic() -> bool:
    return bool(MOLD) and load_mold(Path(MOLD)).get("kind") == "generic"


pytestmark = [pytest.mark.skipif(not MOLD, reason="gate only: GATE_MOLD not set"),
              pytest.mark.skipif(_generic(), reason="a generic mold: tests/test_gate_generic.py checks it")]


def _policies() -> list[dict]:
    mold = load_mold(Path(MOLD))
    return [{"version": p["version"], "values": p["values"]} for p in mold["policies"]]


@pytest.mark.parametrize("name", V1_TESTS)
def test_brief_example_with_mold_v1(name: str, monkeypatch) -> None:
    monkeypatch.setattr(test_rules, "V1", _policies()[0])
    getattr(test_rules, name)()


@pytest.mark.parametrize("name", V2_TESTS)
def test_change_example_with_mold_v2(name: str, monkeypatch) -> None:
    policies = _policies()
    if len(policies) < 2:
        pytest.skip("mold has no change yet")
    monkeypatch.setattr(test_rules, "V1", policies[0])
    monkeypatch.setattr(test_rules, "V2", policies[-1])
    getattr(test_rules, name)()
