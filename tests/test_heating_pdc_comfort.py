"""Comfort profile of the split and the native "PDC Auto" preference (offline plant, controlled clock).

Run like the other PDC tests; the ``Europe/Rome`` database is needed (``tzdata`` on Windows)."""

import asyncio
import copy
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from .test_heating_pdc_runtime import CARLO_PDC, CARLO_SPLIT, T0, Plant, _PortsView, c, load, rt_mod, run, section, tr

comfort = load("heating_pdc_comfort")

ROME = ZoneInfo("Europe/Rome")
DISPLAY = "switch.display_carlo"
BEEP = "switch.beep_carlo"
OLD = "automation.old_comfort_carlo"
AUTO = "input_boolean.auto_carlo"
PROFILE_SERVICES = ("set_preset_mode", "set_fan_mode", "set_swing_mode")


def at(hour: int, minute: int = 0) -> float:
    """An instant of the plant's day at ``hour`` Europe/Rome, not before the plant's data."""
    base = datetime.fromtimestamp(T0, ROME)
    return base.replace(hour=hour, minute=minute, second=0, microsecond=0).timestamp() + (86400 if hour <= base.hour else 0)


class ComfortPlant(Plant):
    """The plant plus display/beep switches and a split that accepts preset, fan and louvres."""

    def __init__(self, hour: int = 12, *, stored: Any = None, helper: str = "on", owners: tuple[str, ...] = (OLD,), room_extra: dict | None = None) -> None:
        super().__init__("control", rooms=("carlo",))
        self.clock = at(hour)
        self.timers = []
        self.states.clear()
        self._add_room("carlo")
        self._add("sensor.power", "400")
        self._add("select.central_mode", "Auto")
        self._add("automation.chooser_carlo", "off")
        self._add(OLD, "off")
        self._add(DISPLAY, "on")
        self._add(BEEP, "on")
        self.states[AUTO]["state"] = helper
        self.every(10.0, self._report)
        self.every(15.0, lambda: self.runtime.request_evaluation())
        data = section("control", rooms=("carlo",))
        room = data["rooms"][0]
        room.update({"comfort_profile": True, "comfort_display_entity_id": DISPLAY, "comfort_beep_entity_id": BEEP, "comfort_owner_entity_ids": list(owners)})
        for key, value in (room_extra or {}).items():
            if value is None:
                room.pop(key, None)
            else:
                room[key] = value
        self.config = c.parse_pdc_config(data, allow_control=True)
        self.view = _PortsView(self)
        self.runtime = rt_mod.PdcRuntime(self.config, self.view, stored=stored, allow_control=True)
        self.display_obeys = True

    async def call_service(self, domain: str, service: str, data: dict[str, Any]) -> None:
        if domain == "switch":
            self.calls.append((domain, service, dict(data)))
            if (data["entity_id"], service) in self.fail_calls:
                raise RuntimeError("boom")
            if data["entity_id"] != DISPLAY or self.display_obeys:
                self.set(data["entity_id"], "on" if service == "turn_on" else "off")
            return
        await super().call_service(domain, service, data)

    def _split_apply(self, entity: str, service: str, data: dict[str, Any], via_vtherm: bool = False) -> None:
        if service in PROFILE_SERVICES:
            extra = {key: value for key, value in data.items() if key != "entity_id"}
            if extra.get("preset_mode") == "quiet":
                extra["fan_mode"] = "auto"  # SmartThings side effect
            self.set(entity, **extra)
            return
        super()._split_apply(entity, service, data, via_vtherm)

    def profile_calls(self) -> list[tuple[str, str]]:
        return [(service, str(next(iter(v for k, v in data.items() if k != "entity_id"), ""))) for _, service, data in self.calls if service in PROFILE_SERVICES]

    def switch_calls(self, entity: str) -> int:
        return sum(1 for domain, _, data in self.calls if domain == "switch" and data["entity_id"] == entity)

    def split(self) -> dict[str, Any]:
        return self.states[CARLO_SPLIT]["attributes"]

    async def until_running(self) -> None:
        await self.start()
        for _ in range(60):
            if self.runtime.transaction("carlo").phase == tr.PHASE_RUNNING:
                return
            await self.advance(10.0)
        raise AssertionError((self.runtime.transaction("carlo"), self.log[-8:]))


# --- the profile --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "hour,expected",
    [(21, ("night", "quiet", "off", None)), (6, ("night", "quiet", "off", None)), (7, ("morning", "none", "vertical", "low")), (8, ("morning", "none", "vertical", "low")),
     (9, ("day", "none", "vertical", "low")), (18, ("day", "none", "vertical", "low")), (19, ("evening", "none", "off", "low")), (20, ("evening", "none", "off", "low"))],
)
def test_bands(hour, expected):
    p = comfort.comfort_profile(hour, 19.0, 19.0, "low")
    assert (p.band, p.preset, p.swing, p.fan) == expected


@pytest.mark.parametrize(
    "temperature,current,fan",
    [(18.0, "low", "medium"), (18.4, "low", "low"), (18.4, "medium", "medium"), (18.5, "medium", "low"), (19.5, "medium", "low"), (None, "medium", "low")],
)
def test_day_fan_hysteresis(temperature, current, fan):
    assert comfort.comfort_profile(12, temperature, 19.0, current).fan == fan


def test_hours_follow_europe_rome_across_daylight_saving():
    winter = datetime(2027, 1, 15, 20, 30, tzinfo=ZoneInfo("UTC")).timestamp()
    summer = datetime(2027, 7, 15, 20, 30, tzinfo=ZoneInfo("UTC")).timestamp()
    assert comfort.local_hour(winter) == 21 and comfort.local_hour(summer) == 22


def test_day_session_applies_beep_louvres_fan_and_switches_the_display_off_without_creating_an_override():
    async def scenario():
        plant = ComfortPlant(12)
        plant.set("sensor.temp_carlo", "17.5")
        await plant.until_running()
        await plant.advance(60)
        assert plant.split()["swing_mode"] == "vertical" and plant.split()["fan_mode"] == "medium"
        assert plant.states[DISPLAY]["state"] == "off" and plant.states[BEEP]["state"] == "off"
        assert not plant.runtime.override("carlo").active
        assert not any(service == "set_preset_mode" for service, _ in plant.profile_calls())
        # the profile never writes a mode or a temperature on the split
        assert not any(data["entity_id"] == CARLO_SPLIT and service in ("set_hvac_mode", "set_temperature") for _, service, data in plant.calls)
        count = len(plant.calls)
        await plant.advance(300)
        assert len(plant.calls) == count, "nothing differs: nothing is sent again"
        attributes = plant.runtime.attributes("carlo")[1]
        assert attributes["comfort"]["band"] == "day" and attributes["comfort"]["last_error"] is None

    run(scenario())


def test_night_session_uses_quiet_without_a_fan_command_and_the_quiet_fan_change_is_expected():
    async def scenario():
        plant = ComfortPlant(22)
        plant.set(CARLO_SPLIT, swing_mode="vertical", fan_mode="low")
        await plant.until_running()
        await plant.advance(120)
        assert plant.split()["preset_mode"] == "quiet" and plant.split()["swing_mode"] == "off"
        assert not any(service == "set_fan_mode" for service, _ in plant.profile_calls())
        assert not plant.runtime.override("carlo").active
        assert plant.runtime.transaction("carlo").phase == tr.PHASE_RUNNING

    run(scenario())


def test_an_unconfirmed_command_is_not_repeated_before_a_minute():
    async def scenario():
        plant = ComfortPlant(12)
        plant.split_obeys = False

        async def swallow(domain, service, data):
            if service in PROFILE_SERVICES:
                plant.calls.append((domain, service, dict(data)))
                return
            await ComfortPlant.call_service(plant, domain, service, data)

        plant.split_obeys = True
        plant.view.__dict__["call_service"] = swallow
        await plant.until_running()
        await plant.advance(45)
        assert sum(1 for service, _ in plant.profile_calls() if service == "set_swing_mode") == 1
        await plant.advance(60)
        assert sum(1 for service, _ in plant.profile_calls() if service == "set_swing_mode") == 2

    run(scenario())


def test_the_display_is_verified_and_retried_once_then_reported():
    async def scenario():
        plant = ComfortPlant(12)
        plant.display_obeys = False
        await plant.until_running()
        await plant.advance(40)
        assert plant.switch_calls(DISPLAY) == 2
        assert plant.runtime.attributes("carlo")[1]["comfort"]["last_error"] == "display_not_confirmed"

    run(scenario())


# --- when the profile does not apply ------------------------------------------------------------


def comfort_calls(plant: ComfortPlant) -> int:
    return len(plant.profile_calls()) + plant.switch_calls(DISPLAY) + plant.switch_calls(BEEP)


@pytest.mark.parametrize("entity,state", [(OLD, "on"), (OLD, "unavailable"), ("sensor.power", "2750")])
def test_no_comfort_command_while_blocked(entity, state):
    async def scenario():
        plant = ComfortPlant(12)
        await plant.until_running()
        # start again from a clean slate with the condition in force
        await plant.advance(60)
        plant.set(entity, state)
        plant.set(DISPLAY, "on")
        before = comfort_calls(plant)
        await plant.advance(20)
        assert comfort_calls(plant) == before

    run(scenario())


def test_no_comfort_command_outside_a_running_session():
    async def scenario():
        plant = ComfortPlant(12)
        plant.set("sensor.temp_carlo", "19.5")  # at target: no session
        await plant.start()
        await plant.advance(600)
        assert plant.runtime.transaction("carlo").phase == tr.PHASE_IDLE and comfort_calls(plant) == 0

    run(scenario())


async def sequence_in_flight(plant: ComfortPlant) -> None:
    """Run until the sequence is waiting before the display command."""
    await plant.start()
    for _ in range(600):
        await plant.advance(1.0)
        if any(service == "set_swing_mode" for service, _ in plant.profile_calls()):
            assert plant.switch_calls(DISPLAY) == 0
            return
    raise AssertionError("no sequence")


@pytest.mark.parametrize(
    "interrupt",
    [
        lambda p: p.user_call(CARLO_SPLIT, "set_temperature", temperature=24),
        lambda p: p.remote_control("carlo", "heat", fan_mode="high"),
        lambda p: p.set(CARLO_SPLIT, "unavailable"),
        lambda p: p.set("binary_sensor.window_carlo", "unavailable"),
        lambda p: p.set("sensor.power", "unavailable"),
        lambda p: p.set(OLD, "on"),
        lambda p: p.set("automation.chooser_carlo", "on"),
        lambda p: p.set(AUTO, "off"),
    ],
    ids=["user", "remote", "split_lost", "window_lost", "power_lost", "old_comfort_on", "owner_on", "automatic_off"],
)
def test_a_pending_sequence_is_interrupted(interrupt):
    async def scenario():
        plant = ComfortPlant(12)
        await sequence_in_flight(plant)
        interrupt(plant)
        await plant.settle()
        await plant.advance(30)
        assert plant.switch_calls(DISPLAY) == 0

    run(scenario())


def test_a_stop_cancels_the_pending_sequence():
    async def scenario():
        plant = ComfortPlant(12)
        await sequence_in_flight(plant)
        await plant.runtime.async_stop()
        before = len(plant.calls)
        await plant.advance(60)
        assert len(plant.calls) == before

    run(scenario())


def test_after_a_restart_a_recovered_running_session_sends_only_what_differs():
    async def scenario():
        first = ComfortPlant(12)
        await first.until_running()
        await first.advance(60)
        await first.runtime.async_stop()
        second = ComfortPlant(12, stored=first.stored)
        second.clock = first.clock + 5
        second.timers = []
        second.states = copy.deepcopy(first.states)
        second.states[DISPLAY]["state"] = "on"  # the display came back on, everything else already matches
        second.every(10.0, second._report)
        second.every(15.0, lambda: second.runtime.request_evaluation())
        await second.start()
        await second.advance(120)
        assert second.runtime.transaction("carlo").phase == tr.PHASE_RUNNING and not second.runtime.override("carlo").active
        assert second.profile_calls() == [] and second.switch_calls(BEEP) == 0 and second.switch_calls(DISPLAY) == 1

    run(scenario())


def test_after_the_split_reconnects_without_a_session_nothing_is_sent():
    async def scenario():
        plant = ComfortPlant(12)
        plant.set("sensor.temp_carlo", "19.5")
        await plant.start()
        plant.set(CARLO_SPLIT, "unavailable")
        await plant.settle()
        plant.set(CARLO_SPLIT, "heat")  # found running with no session: it is the user's
        await plant.advance(30)
        assert plant.runtime.override("carlo").active and comfort_calls(plant) == 0

    run(scenario())


# --- "PDC Auto" ---------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["on", "off"])
def test_the_helper_value_is_stored_and_survives_unlinking(value):
    async def scenario():
        first = ComfortPlant(12, helper=value)
        first.set("sensor.temp_carlo", "19.5")
        await first.start()
        await first.advance(20)
        assert first.stored["rooms"]["carlo"]["automatic"] is (value == "on")
        await first.runtime.async_stop()
        # migrated: no helper, and an explicit option that would enable does not override the stored choice
        second = ComfortPlant(12, stored=first.stored, room_extra={"automatic_entity_id": None, "automatic_enabled": True})
        second.states.pop(AUTO)
        await second.start()
        await second.advance(300)
        attributes = second.runtime.attributes("carlo")[1]
        assert attributes["automatic"] == {"enabled": value == "on", "source": "native", "stored": value == "on", "writable": True}
        assert (second.runtime.transaction("carlo").phase != tr.PHASE_IDLE) is (value == "on")

    run(scenario())


def test_without_helper_value_or_option_the_pdc_stays_disabled():
    async def scenario():
        plant = ComfortPlant(12, room_extra={"automatic_entity_id": None})
        await plant.start()
        await plant.advance(600)
        assert plant.runtime.transaction("carlo").phase == tr.PHASE_IDLE
        assert plant.runtime.attributes("carlo")[1]["automatic"]["enabled"] is False
        assert not any(data["entity_id"] == CARLO_PDC for _, _, data in plant.calls)

    run(scenario())


def test_an_unavailable_helper_is_never_replaced_by_the_stored_value():
    async def scenario():
        plant = ComfortPlant(12)
        plant.set("sensor.temp_carlo", "19.5")
        await plant.start()
        plant.set(AUTO, "unavailable")
        plant.set("sensor.temp_carlo", "17.0")
        await plant.advance(600)
        assert plant.runtime.transaction("carlo").phase == tr.PHASE_IDLE
        assert plant.stored["rooms"]["carlo"]["automatic"] is True and plant.runtime.attributes("carlo")[1]["automatic"]["enabled"] is None
        assert not await plant.runtime.async_set_automatic("carlo", True)

    run(scenario())


def test_the_native_service_persists_and_disabling_returns_a_running_session():
    async def scenario():
        plant = ComfortPlant(12, room_extra={"automatic_entity_id": None, "automatic_enabled": True})
        await plant.until_running()
        assert await plant.runtime.async_set_automatic("carlo", False)
        assert plant.stored["rooms"]["carlo"]["automatic"] is False
        await plant.settle()
        await plant.advance(120)
        assert plant.runtime.transaction("carlo").phase == tr.PHASE_IDLE
        assert plant.states[CARLO_SPLIT]["state"] == "off" and plant.states[CARLO_PDC]["state"] == "off" and plant.inhibited() is False
        await plant.advance(1200)
        assert plant.runtime.transaction("carlo").phase == tr.PHASE_IDLE
        assert await plant.runtime.async_set_automatic("carlo", True)
        await plant.advance(900)
        assert plant.runtime.transaction("carlo").phase == tr.PHASE_RUNNING

    run(scenario())


def test_the_native_service_writes_a_linked_helper_and_reports_a_failed_save():
    async def scenario():
        plant = ComfortPlant(12)
        plant.set("sensor.temp_carlo", "19.5")
        await plant.start()
        assert await plant.runtime.async_set_automatic("carlo", False)
        assert plant.states[AUTO]["state"] == "off"
        assert not await plant.runtime.async_set_automatic("unknown_room", True)
        native = ComfortPlant(12, room_extra={"automatic_entity_id": None})
        await native.start()
        native.save_fail = True
        assert not await native.runtime.async_set_automatic("carlo", True)
        assert native.runtime.attributes("carlo")[1]["automatic"]["enabled"] is False
        await asyncio.sleep(0)

    run(scenario())
