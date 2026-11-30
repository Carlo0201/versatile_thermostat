"""Retiring the Avatto pilot inputs: unlinked inputs decide like a filter that is off.

One valve, several valves and a native manual override, with the native room demand of the VTherms.
Also the failure to avoid: a pilot input still configured while its entity is gone blocks every start."""

import copy

import pytest

from .test_heating_boiler_collector import COUNT, MASTER, NOW, PILOT, PILOT_READY, SECTION, _iso, base_snapshot, collector, policy, vtherm

CLIMATE_ROOMS = [{**room, "pilot_filter": True} for room in SECTION["rooms"]]


def config_of(*, pilot: bool, native: bool = False):
    section = {**copy.deepcopy(SECTION), "rooms": copy.deepcopy(CLIMATE_ROOMS)}
    if not pilot:
        section.pop("pilot_filter_entity_id")
        section.pop("pilot_ready_entity_id")
    if native:
        section["native_boiler_inputs"] = True
        section.pop("manual_request_entity_id")
        section.pop("consent_entity_ids")
    return collector.parse_orchestration_config(section)


def decide(snapshot, config, now, cycle=None, **kwargs):
    raw = collector.collect_boiler_inputs(snapshot, config, now, **kwargs).raw
    rooms = tuple(policy.QualifiedBoilerRoom(slug=r["slug"], target=r["target"], gap=r["gap"], pilot_ok=r["pilot_ok"]) for r in raw["rooms"])
    keys = ("ok", "master", "count", "manual", "pilot", "pilot_ready", "consent")
    return policy.evaluate_boiler(policy.BoilerSnapshot(rooms=rooms, **{key: raw[key] for key in keys}), cycle, now)


def run_for(snapshot, config, seconds, **kwargs):
    """Evaluate every 30 s keeping the cycle, with fresh temperatures; returns the first start (or the last decision)."""
    cycle, decision = policy.BoilerCycle(mode="off", off_since=int(NOW) - 3600), None
    for step in range(0, seconds + 1, 30):
        now = NOW + step
        for entity in ("climate.vt_bedroom", "climate.vt_living"):
            snapshot[entity]["attributes"]["specific_states"]["last_temperature_datetime"] = _iso(now - 30)
        decision = decide(snapshot, config, now, cycle, **kwargs)
        cycle = decision.cycle
        if decision.action == "heat":
            return decision, step
    return decision, None


def one_valve(demand=True):
    snapshot = base_snapshot()
    snapshot[COUNT] = {"state": "1", "attributes": {"active_device_ids": ["climate.v_bed"]}}
    snapshot["climate.vt_living"] = vtherm(["climate.v_liv_1", "climate.v_liv_2"], demand=False, current=20.0, target=20.0)
    snapshot["climate.vt_bedroom"]["attributes"]["vtherm_over_climate"]["avatto_room_demand"] = demand
    return snapshot


@pytest.mark.parametrize("build", [one_valve, base_snapshot], ids=["one_valve", "several_valves"])
def test_unlinked_pilot_inputs_decide_exactly_like_a_filter_that_is_off(build):
    linked, unlinked = build(), build()
    assert linked[PILOT]["state"] == "off"
    unlinked.pop(PILOT)
    unlinked.pop(PILOT_READY)
    first, first_at = run_for(linked, config_of(pilot=True), 1200)
    second, second_at = run_for(unlinked, config_of(pilot=False), 1200)
    assert (first.action, first.reason, first_at) == (second.action, second.reason, second_at)
    assert second.action == "heat" and second.reason == ("single" if build is one_valve else "normal")


def test_the_native_room_demand_still_protects_without_the_pilot_inputs():
    decision, at = run_for(one_valve(demand=False), config_of(pilot=False), 1800)
    assert at is None and decision.action == "none"
    collection = collector.collect_boiler_inputs(one_valve(demand=False), config_of(pilot=False), NOW)
    assert any("avatto_no_demand" in room.reasons for room in collection.excluded_rooms)


def test_a_native_manual_override_starts_at_once_with_one_valve():
    decision = decide(one_valve(), config_of(pilot=False, native=True), NOW, policy.BoilerCycle(mode="off", off_since=int(NOW) - 3600), manual_room_keys=frozenset({"bedroom"}))
    assert decision.action == "heat" and decision.reason == "manual"
    # the same override on a room that does not ask for heat starts nothing
    decision = decide(one_valve(demand=False), config_of(pilot=False, native=True), NOW, manual_room_keys=frozenset({"bedroom"}))
    assert decision.action == "none"


@pytest.mark.parametrize("state", ["unavailable", None])
def test_a_configured_pilot_whose_entity_is_gone_blocks_every_start(state):
    snapshot = base_snapshot()
    if state is None:
        snapshot.pop(PILOT)
    else:
        snapshot[PILOT] = {"state": state}
    snapshot[MASTER] = {"state": "off"}
    decision, at = run_for(snapshot, config_of(pilot=True), 1800)
    assert at is None and decision.reason == "data_missing"
