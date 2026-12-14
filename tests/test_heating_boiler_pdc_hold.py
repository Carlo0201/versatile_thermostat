"""The boiler waits for the heat pump after a manual override (pure rule and collector effect)."""

import importlib.util
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_hold_tests_{name}", HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


status_tests = _load("test_heating_room_status")
collector = status_tests.collector
hold = sys.modules.get(collector.__package__ + ".heating_boiler_pdc_hold")
if hold is None:
    import importlib

    hold = importlib.import_module(collector.__package__ + ".heating_boiler_pdc_hold")
T = 1_800_000_000.0


def view(*waiting, evaluated=T + 10, phase=None, managed=False, mode="control", owner="controller"):
    conditions = [{"id": "automatic", "status": "pass"}, {"id": "stability", "status": "wait"}, {"id": "power_stop", "status": "na"}]
    conditions += [{"id": name, "status": status} for name, status in waiting]
    return ("not_ready", {"mode": mode, "owner": owner, "evaluated_at": evaluated, "conditions": conditions,
                          "managed": managed, "transaction": {"phase": phase} if phase else None})


def test_the_boiler_waits_while_the_heat_pump_can_take_the_room():
    """27/11 09:25, Camera Carlo: every pump condition met, two minutes of stability left."""
    assert hold.pdc_hold(T, T + 20, view())
    assert hold.pdc_hold(T, T + 150, view(phase="waiting_radiator"))
    assert hold.pdc_hold(T, T + 150, view(managed=True))


@pytest.mark.parametrize("blocked", [("outdoor_temperature", "fail"), ("other_pdc", "fail"), ("window_closed", "fail"),
                                     ("raw_guards", "wait"), ("cooldown", "wait"), ("power_capacity", "unknown")])
def test_a_heat_pump_that_cannot_start_does_not_delay_the_boiler(blocked):
    assert not hold.pdc_hold(T, T + 20, view(blocked))


def test_an_idle_transaction_does_not_hold_the_boiler():
    """12/12 09:16, Camera Carlo: boost with 6.7 °C outside, last transaction idle since the evening before."""
    idle = view(("outdoor_temperature", "fail"), phase="idle")
    idle[1]["transaction"]["failure"] = "temperature_limit"
    assert not hold.pdc_hold(T, T + 20, idle)
    assert not hold.pdc_hold(T, T + 20, view(("outdoor_temperature", "fail"), phase=""))
    # An idle transaction does not hide a pump that is about to take the room.
    assert hold.pdc_hold(T, T + 20, view(phase="idle"))


def test_the_hold_is_bounded_and_needs_a_heat_pump_in_control():
    assert not hold.pdc_hold(T, T + hold.HOLD_MAX_S, view())
    assert not hold.pdc_hold(T, T + 20, None)
    assert not hold.pdc_hold(T, T + 20, view(mode="observe"))
    assert not hold.pdc_hold(T, T + 20, view(owner="observer"))


def test_an_evaluation_older_than_the_override_is_waited_for_a_short_while():
    old = view(("thermal_gap", "fail"), evaluated=T - 5)
    assert hold.pdc_hold(T, T + 5, old) and not hold.pdc_hold(T, T + hold.FIRST_EVALUATION_S, old)


def test_the_manual_start_survives_the_hold():
    assert hold.manual_request(T, T + 119, False) and not hold.manual_request(T, T + 121, False)
    assert hold.manual_request(T, T + hold.HOLD_MAX_S + 30, True)


def test_a_held_room_is_left_out_of_the_boiler_inputs():
    states = status_tests.snapshot()
    free = collector.collect_boiler_inputs(states, status_tests.CONFIG, status_tests.NOW, local_tz=status_tests.LOCAL_TZ)
    held = collector.collect_boiler_inputs(states, status_tests.CONFIG, status_tests.NOW, local_tz=status_tests.LOCAL_TZ, pdc_hold_room_keys=frozenset({"living"}))
    assert "living" in {room.room_key for room in free.rooms}
    assert "living" not in {room.room_key for room in held.rooms}
    assert [item.reasons for item in held.excluded_rooms if item.room_key == "living"] == [("pdc_session_active",)]
    assert held.raw["count"] < free.raw["count"]
