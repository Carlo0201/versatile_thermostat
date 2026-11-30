"""Periodic recomputation of a TRV calibration (pure rule plus the real method on a stand-in thermostat).

``synchronize_device_temperature`` is taken from the source of ``thermostat_climate.py`` and run alone, so Home
Assistant is not imported."""

import ast
import asyncio
import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "versatile_thermostat"


def _load():
    spec = importlib.util.spec_from_file_location("_calibration_resync_under_test", COMPONENT / "calibration_resync.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sync = _load()
T0 = datetime(2026, 11, 26, 11, 35, tzinfo=timezone.utc)


def at(minutes):
    return T0 + timedelta(minutes=minutes)


def test_the_rule():
    previous = sync.CalibrationSync(14.5, T0, 0.0, 0.0)
    assert sync.resync_due(None, 14.5, T0, at(1))
    assert sync.resync_due(previous, 15.0, T0, at(10))
    assert not sync.resync_due(previous, 14.5, T0, at(10)), "same reading: a late TRV is not corrected twice"
    assert not sync.resync_due(previous, 15.0, T0, at(4)), "not before the minimum interval"
    assert not sync.resync_due(previous, 15.0, T0, at(61)), "a silent room sensor leaves the TRV its own measure"
    assert not sync.resync_due(previous, 15.0, None, at(10)) and not sync.resync_due(previous, None, T0, at(10))
    assert not sync.resync_due(previous, 15.0, at(20), at(10)), "a reading from the future is not used"


def _method():
    tree = ast.parse((COMPONENT / "thermostat_climate.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ThermostatOverClimate")
    node = next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "synchronize_device_temperature")
    namespace = {
        "get_safe_float": lambda hass, entity: hass.offsets[entity], "round_to_nearest": lambda value, step: round(round(value / step) * step, 3),
        "CalibrationSync": sync.CalibrationSync, "resync_due": sync.resync_due, "offset_in_reading": sync.offset_in_reading, "_LOGGER": SimpleNamespace(debug=lambda *a: None, warning=lambda *a: None),
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]), "thermostat_climate.py", "exec"), namespace)
    return namespace["synchronize_device_temperature"]


class Trv:
    min_sync_entity, max_sync_entity, step_sync_entity = -9.5, 9.5, 0.5

    def __init__(self, local):
        self.underlying_current_temperature = local
        self.writes = []

    def set_min_max_step_sync_entity(self, *args):
        pass

    async def send_value_to_number(self, entity, value):
        self.writes.append(value)


def thermostat(local=14.0, offset=1.0, calibration=True):
    trv = Trv(local)
    offsets = {"number.calibration": offset}

    async def send(entity, value):
        trv.writes.append(value)
        offsets[entity] = value

    trv.send_value_to_number = send
    return SimpleNamespace(
        has_sync_entities=True, _sync_entity_list=["number.calibration"], _sync_with_calibration=calibration, current_temperature=13.91,
        _hass=SimpleNamespace(offsets=offsets, states=SimpleNamespace(get=lambda e: SimpleNamespace(attributes={}))),
        underlying_entity=lambda index: trv, last_temperature_measure=T0, now=T0, _calibration_syncs={},
    ), trv, offsets


def test_a_trv_that_drifted_with_a_still_room_sensor_is_corrected_once_even_if_it_reports_late():
    run = _method()

    async def scenario():
        vtherm, trv, offsets = thermostat(local=14.0, offset=1.0)
        await run(vtherm)  # the room sensor reports: nothing to change
        assert trv.writes == []
        trv.underlying_current_temperature = 15.0  # warmed by its radiator, as seen in the living room
        for minute in (1, 2):
            vtherm.now = at(minute)
            await run(vtherm, only_drifted=True)
        assert trv.writes == []
        vtherm.now = at(19)
        await run(vtherm, only_drifted=True)
        assert trv.writes == [0.0]
        for minute in (25, 31, 37):  # the TRV has not reported the new offset yet: no second correction
            vtherm.now = at(minute)
            await run(vtherm, only_drifted=True)
        assert trv.writes == [0.0]
        trv.underlying_current_temperature = 14.0  # now it reports with the new offset
        vtherm.now = at(43)
        await run(vtherm, only_drifted=True)
        assert trv.writes == [0.0] and offsets["number.calibration"] == 0.0

    asyncio.run(scenario())


def test_room_sensor_reports_do_not_add_the_correction_again_while_the_trv_is_silent():
    """Seen on 26/11 in a bedroom: TRV still at 17.5 while the calibration walked 0, -2.0, -3.5."""
    run = _method()

    async def scenario():
        vtherm, trv, offsets = thermostat(local=17.5, offset=0.0)
        vtherm.current_temperature = 15.5
        await run(vtherm)
        assert offsets["number.calibration"] == -2.0
        vtherm.current_temperature = 16.0  # the room warms up, the TRV has not reported again
        await run(vtherm)
        assert offsets["number.calibration"] == -1.5, "still computed from the raw 17.5, not from 19.5"
        await run(vtherm)
        assert trv.writes == [-2.0, -1.5]
        trv.underlying_current_temperature = 16.0  # now it reports, with -1.5 applied
        await run(vtherm)
        assert trv.writes == [-2.0, -1.5]
        offsets["number.calibration"] = 0.0  # changed by hand: the new value is trusted
        trv.underlying_current_temperature = 17.5
        await run(vtherm)
        assert offsets["number.calibration"] == -1.5

    asyncio.run(scenario())


def test_the_periodic_pass_never_copies_the_temperature_to_devices_without_calibration():
    run = _method()

    async def scenario():
        vtherm, trv, _ = thermostat(calibration=False)
        trv.min_sync_entity, trv.max_sync_entity = 5.0, 35.0  # a temperature number, not an offset
        await run(vtherm, only_drifted=True)
        assert trv.writes == []
        await run(vtherm)
        assert trv.writes == [14.0]

    asyncio.run(scenario())
