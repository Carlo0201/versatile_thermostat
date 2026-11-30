"""Relay guard of the boiler master (pure rules). The manager is covered by ``m2b/fake_ha_scenarios.py``."""

import importlib.util
import sys
import types
from pathlib import Path

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "versatile_thermostat"


def _load(name):
    package = sys.modules.setdefault("_guard_under_test", types.ModuleType("_guard_under_test"))
    package.__path__ = [str(COMPONENT)]
    spec = importlib.util.spec_from_file_location(f"_guard_under_test.{name}", COMPONENT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


command = _load("heating_boiler_command")
guard = _load("heating_boiler_relay_guard")
T = 1_800_000_000.0


def step(state, at, *, action="none", mode="off", relay="heating", record=None, owner=True):
    return guard.guard_step(state, guard.RelayGuardInputs(T + at, action, mode, relay, record, owner))


def heat_record(status="superseded", at=T - 300):
    return command.CommandRecord(mode="heat", status=status, attempts=2, at=at)


def test_an_unconfirmed_heat_is_compensated_at_once_and_only_once():
    first = step(guard.RelayGuardState(), 0, record=heat_record(), relay="idle")
    assert (first.send, first.status, first.alarm) == ("off", "ok", None)
    again = step(first.state, 60, record=heat_record(), relay="idle")
    assert again.send is None
    assert step(again.state, 120, record=heat_record(at=T + 100), relay=None).send == "off", "a newer request"
    assert step(guard.RelayGuardState(), 0, record=heat_record("confirmed"), relay="idle").send is None


def test_wanted_heating_releases_the_guard():
    for inputs in ({"action": "heat"}, {"mode": "heat"}):
        result = step(guard.RelayGuardState(since=T, attempts=3, alarm="stuck"), 10, record=heat_record(), **inputs)
        assert (result.send, result.status, result.alarm) == (None, "ok", "cleared")


def test_a_master_left_in_heat_with_an_off_decision_is_forced_after_the_grace():
    first = step(guard.RelayGuardState(), 0, action="off", mode="heat")
    assert (first.send, first.status, first.wake_at) == (None, "watching", T + guard.GRACE_S)
    assert step(first.state, guard.GRACE_S, action="off", mode="heat").send == "off"


def test_the_sequence_off_off_pulse_and_the_slow_retries():
    state, sends = guard.RelayGuardState(), []
    for at in range(0, 3600, 5):
        result = step(state, at)
        state = result.state
        if result.send:
            sends.append((at, result.send))
    assert sends[:4] == [(90, "off"), (150, "off"), (210, "heat"), (215, "off")]
    later = [at for at, mode in sends if mode == "heat"][2:]
    assert all(second - first == guard.SLOW_RETRY_S + guard.PULSE_S for first, second in zip(later, later[1:]))
    assert sends[-1][0] > 3000, "never gives up"


def test_a_pulse_is_closed_even_when_the_master_then_reads_heat():
    state = guard.RelayGuardState(since=T, attempts=3, pulse_off_at=T + 5, alarm="stuck")
    waiting = step(state, 1, mode="heat")
    assert (waiting.send, waiting.wake_at) == (None, T + 5)
    assert step(waiting.state, 5, mode="heat").send == "off"
    assert step(waiting.state, 5, mode="heat", action="heat").send is None, "a new demand keeps the heating"


def test_nothing_is_sent_without_ownership_or_without_a_known_master():
    state = guard.RelayGuardState(since=T, attempts=2, alarm="forcing_off")
    for inputs in ({"owner": False}, {"mode": "unavailable"}):
        result = step(state, 600, record=heat_record(), **inputs)
        assert (result.send, result.status, result.alarm, result.state.attempts) == (None, "forcing_off", None, 2)
