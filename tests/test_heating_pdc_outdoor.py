"""Outdoor temperature guard of the heat pump start."""

import importlib.util
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("_pdc_collector_tests_for_outdoor", HERE / "test_heating_pdc_collector.py")
base = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = base
spec.loader.exec_module(base)
c, policy, NOW = base.c, base.policy, base.NOW
OUT = "weather.outside"


def configured(minimum=5.0, entity=OUT):
    return c.parse_pdc_config(base.section(outdoor_entity_id=entity, outdoor_min_c=minimum))


def evaluate(config, **states):
    room = config.room("carlo")
    snapshot = c.collect_pdc_snapshot(base.world(**states), room, config).snapshot
    return snapshot, policy.diagnostic_codes(snapshot, NOW, room.policy), room.policy


def weather(temperature, age=60, unit="°C"):
    return base.st("cloudy", {"temperature": temperature, "temperature_unit": unit}, reported=NOW - age)


@pytest.mark.parametrize(
    "reading,code",
    [
        (weather(8.0), None),
        (weather(5.0), None),
        (weather(4.9), "outdoor_low"),
        (weather(8.0, age=3 * 3600 + 1), "outdoor_missing"),
        (weather(46.0, unit="°F"), "outdoor_missing"),
        (base.st("unavailable", reported=NOW), "outdoor_missing"),
    ],
)
def test_only_a_fresh_warm_enough_reading_allows_the_start(reading, code):
    config = configured()
    snapshot, codes, room_policy = evaluate(config, **{OUT: reading})
    found = [item for item in codes if item.startswith("outdoor")]
    assert found == ([code] if code else [])
    assert policy.outdoor_ok(snapshot, NOW, room_policy) is (code is None)
    assert policy.start_core_ok(snapshot, NOW, room_policy) is (code is None)
    row = {item.id: item for item in policy.evaluate_pdc(snapshot, None, NOW, room_policy).conditions}["outdoor_temperature"]
    assert row.status == {None: "pass", "outdoor_low": "fail", "outdoor_missing": "unknown"}[code]


def test_a_sensor_works_too_and_a_running_pump_is_not_stopped():
    config = configured(entity="sensor.outside")
    cold = {"sensor.outside": base.st("-3", {"unit_of_measurement": "°C"}, reported=NOW - 60)}
    snapshot, codes, room_policy = evaluate(config, **cold)
    assert snapshot.outdoor == -3.0 and "outdoor_low" in codes
    assert "sensor.outside" in config.configured_entity_ids()
    assert policy.keep_running_ok(snapshot, NOW, room_policy) == policy.keep_running_ok(snapshot, NOW, base.CARLO.policy)


def test_without_configuration_nothing_changes_and_half_a_configuration_is_refused():
    plain = c.parse_pdc_config(base.SECTION)
    snapshot, codes, room_policy = evaluate(plain)
    assert room_policy.outdoor_min_c is None and not [item for item in codes if item.startswith("outdoor")]
    assert "outdoor_temperature" not in {item.id for item in policy.evaluate_pdc(snapshot, None, NOW, room_policy).conditions}
    for half in ({"outdoor_entity_id": OUT}, {"outdoor_min_c": 5}):
        with pytest.raises(c.PdcConfigError):
            c.parse_pdc_config(base.section(**half))
