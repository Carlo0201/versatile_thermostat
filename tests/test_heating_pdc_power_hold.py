"""A running heat pump stops for house power only when it stays high (or is very high)."""

import importlib.util
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("_pdc_policy_tests_for_power", HERE / "test_heating_pdc_policy.py")
base = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = base
spec.loader.exec_module(base)
p, NOW = base.p, base.NOW


@pytest.mark.parametrize(
    "power,since,stops",
    [
        (2699.0, None, False),
        (2711.0, NOW, False),
        (2711.0, NOW - 59.0, False),
        (2711.0, NOW - 60.0, True),
        (3199.0, NOW - 1.0, False),
        (3200.0, NOW, True),
        (2711.0, None, True),  # not tracked: the threshold acts at once
    ],
)
def test_power_stop_waits_for_the_hold_time(power, since, stops):
    snapshot = base.running(power=power, power_high_since=since)
    decision = p.evaluate_pdc(snapshot, p.EMPTY_CONTEXT, NOW)
    assert (decision.action == "stop") is stops
    assert decision.stop_reason == (p.STOP_POWER_LIMIT if stops else None)
    assert p.override_protection_stop(base.snap(override="on", split_mode="heat", power=power, power_high_since=since), NOW) is stops


def test_waiting_condition_and_wake_up():
    decision = p.evaluate_pdc(base.running(power=2711.0, power_high_since=NOW - 20.0), p.EMPTY_CONTEXT, NOW)
    condition = next(c for c in decision.conditions if c.id == "power_stop")
    assert condition.status == p.CONDITION_WAIT and condition.deadline == NOW + 40.0
    assert decision.deadline <= NOW + 40.0
