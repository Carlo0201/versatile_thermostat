"""A running heat pump survives a short loss of its inputs (e.g. an MQTT reconnection), never a long one.

Case of 02/12/2026 17:21:58: MQTT dropped for ~10 s; window, room temperature and house power
(all Zigbee2MQTT) became unavailable and the split stopped at 19 min of its 20 min minimum.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("_pdc_policy_tests_for_gap", HERE / "test_heating_pdc_policy.py")
base = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = base
spec.loader.exec_module(base)
p, NOW = base.p, base.NOW
GRACE = p.DEFAULT_CONFIG.data_gap_grace_s

ALL_DOWN = dict(
    window="unavailable",
    window_changed_at=NOW - 10.0,
    temperature=None,
    temperature_changed_at=NOW - 10.0,
    power=None,
    power_changed_at=NOW - 10.0,
)


def decide(snapshot):
    return p.evaluate_pdc(snapshot, p.EMPTY_CONTEXT, NOW)


def cond(decision, cid):
    return next(c for c in decision.conditions if c.id == cid)


def test_grace_is_60_s():
    assert GRACE == 60.0


def test_mqtt_drop_of_10_s_keeps_the_split_running():
    decision = decide(base.running(**ALL_DOWN))
    assert decision.action != "stop" and decision.stop_reason is None
    for cid in ("window_running", "temperature", "power_data"):
        c = cond(decision, cid)
        assert c.status == p.CONDITION_WAIT and c.deadline == NOW - 10.0 + GRACE, cid
    assert decision.deadline is not None and decision.deadline <= NOW - 10.0 + GRACE


@pytest.mark.parametrize(
    "field,changes,reason",
    [
        ("window", dict(window="unavailable"), p.STOP_WINDOW),
        ("window", dict(window="unknown"), p.STOP_WINDOW),
        ("temperature", dict(temperature=None), p.STOP_DATA_MISSING),
        ("power", dict(power=None), p.STOP_DATA_MISSING),
    ],
)
@pytest.mark.parametrize("age,stops", [(0.0, False), (59.0, False), (59.9, False), (60.0, True), (300.0, True)])
def test_each_input_is_tolerated_for_less_than_60_s(field, changes, reason, age, stops):
    snapshot = base.running(**changes, **{f"{field}_changed_at": NOW - age})
    decision = decide(snapshot)
    assert (decision.action == "stop") is stops
    assert decision.stop_reason == (reason if stops else None)


@pytest.mark.parametrize("changes", [dict(window=None), dict(temperature=None), dict(power=None)])
def test_unknown_start_of_the_gap_is_never_tolerated(changes):
    """A missing entity (or no ``last_changed``) stops at once, as before."""
    assert decide(base.running(**changes)).action == "stop"


def test_stale_value_is_not_a_gap():
    """A power value present but older than 45 s still stops at once."""
    snapshot = base.running(power=400.0, power_reported_at=NOW - 46.0, power_changed_at=NOW - 1.0)
    assert decide(snapshot).action == "stop"


def test_open_window_rule_is_unchanged():
    assert decide(base.running(window="on", window_changed_at=NOW - 119.0)).action != "stop"
    assert decide(base.running(window="on", window_changed_at=NOW - 121.0)).action == "stop"


def test_back_to_normal_after_the_gap():
    decision = decide(base.running(window="off", window_changed_at=NOW - 1.0, temperature_changed_at=NOW - 1.0, power_changed_at=NOW - 1.0))
    assert decision.action != "stop"
    assert cond(decision, "window_running").status == p.CONDITION_PASS


def test_target_reached_still_stops_after_the_minimum():
    """The gap tolerance never hides a valid stop."""
    snapshot = base.running(temperature=19.4, window="unavailable", window_changed_at=NOW - 5.0)
    decision = decide(snapshot)
    assert decision.action == "stop"


def test_power_overload_still_stops_during_a_window_gap():
    snapshot = base.running(power=3300.0, window="unavailable", window_changed_at=NOW - 5.0)
    decision = decide(snapshot)
    assert decision.action == "stop" and decision.stop_reason == p.STOP_POWER_LIMIT


def test_start_is_never_allowed_with_a_gap():
    ready = p.PdcStartContext(ready_since=NOW - 200.0)
    for changes in (
        dict(window="unavailable", window_changed_at=NOW - 5.0),
        dict(temperature=None, temperature_changed_at=NOW - 5.0),
        dict(power=None, power_changed_at=NOW - 5.0),
    ):
        assert p.evaluate_pdc(base.snap(**changes), ready, NOW).action == "none", changes


def test_start_sequence_rechecks_stay_strict():
    snapshot = base.running(**ALL_DOWN)
    assert p.keep_running_ok(snapshot, NOW)
    assert not p.keep_running_ok(snapshot, NOW, tolerate_gaps=False)
    only_window = base.running(window="unavailable", window_changed_at=NOW - 5.0)
    assert not p.keep_running_ok(only_window, NOW, tolerate_gaps=False)
    assert p.window_running_strict(base.running(window="on", window_changed_at=NOW - 5.0), NOW)


def test_manual_override_tolerates_a_short_power_gap():
    manual = dict(override="on", split_mode="heat")
    assert not p.override_protection_stop(base.snap(**manual, power=None, power_changed_at=NOW - 10.0), NOW)
    assert p.override_protection_stop(base.snap(**manual, power=None, power_changed_at=NOW - 60.0), NOW)
    assert p.override_protection_stop(base.snap(**manual, power=None), NOW)
