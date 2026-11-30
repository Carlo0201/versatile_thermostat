"""Pure safety guard of the boiler master relay.

The command engine (``heating_boiler_command``) follows the master *mode*. On 26/11/2026 the master closed its
relay after a ``heat`` that it never reported: the mode stayed ``off``, nothing else was sent and the boiler ran for
85 minutes. This guard looks at what the relay does (``hvac_action``) and at ``heat`` requests never confirmed, and
sends ``off`` whatever the mode says. No Home Assistant import, no I/O; time is explicit.

Rules, when no heat is wanted:

* a ``heat`` request not confirmed while the master reads ``off``: one compensating ``off`` at once;
* relay ``heating`` for ``GRACE_S``: ``off``, again after ``FAST_RETRY_S``, then a *pulse* (``heat`` followed by
  ``off`` after ``PULSE_S``, the sequence that released the relay on 26/11). The pulse is used only while the relay is
  already heating, so it cannot make things worse. It never gives up: after ``FAST_ATTEMPTS`` every ``SLOW_RETRY_S``.

Nothing can be sent while the master is unavailable or the controller is not its owner; the alarm stays.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Final

from .heating_boiler_command import ACTION_NONE, COMMAND_HEAT, COMMAND_MODES, COMMAND_OFF, STATUS_CONFIRMED, CommandRecord

RELAY_HEATING: Final = "heating"

GRACE_S: Final = 90.0
PULSE_S: Final = 5.0
FAST_RETRY_S: Final = 60.0
SLOW_RETRY_S: Final = 300.0
FAST_ATTEMPTS: Final = 4
# Plain ``off`` sends tried before the pulse.
PLAIN_ATTEMPTS: Final = 2
STUCK_ATTEMPTS: Final = 3

GUARD_OK: Final = "ok"
GUARD_WATCHING: Final = "watching"
GUARD_FORCING: Final = "forcing_off"
GUARD_STUCK: Final = "stuck"

ALARM_FORCING: Final = "forcing_off"
ALARM_STUCK: Final = "stuck"
ALARM_CLEARED: Final = "cleared"


@dataclass(frozen=True, slots=True)
class RelayGuardState:
    """Memory of the guard (RAM only: after a restart the master is observed again)."""

    since: float | None = None  # relay first seen heating while unwanted
    attempts: int = 0
    last_send_at: float | None = None
    pulse_off_at: float | None = None  # the ``off`` that closes a pulse is still due
    handled_request_at: float | None = None  # unconfirmed ``heat`` already compensated
    alarm: str | None = None  # last alarm raised and not cleared


@dataclass(frozen=True, slots=True)
class RelayGuardInputs:
    """One observation."""

    now: float
    action: str  # M1 action: none / heat / off
    master_mode: str | None
    relay_action: str | None  # ``hvac_action`` of the master
    record: CommandRecord | None
    owner: bool


@dataclass(frozen=True, slots=True)
class RelayGuardStep:
    """``send`` is the mode to command now (``heat`` only as the first half of a pulse)."""

    state: RelayGuardState
    send: str | None
    status: str
    wake_at: float | None = None
    alarm: str | None = None  # alarm to raise or clear now


def _retry_after(attempts: int) -> float:
    return FAST_RETRY_S if attempts < FAST_ATTEMPTS else SLOW_RETRY_S


def _status(state: RelayGuardState) -> str:
    if state.attempts >= STUCK_ATTEMPTS:
        return GUARD_STUCK
    if state.attempts:
        return GUARD_FORCING
    return GUARD_WATCHING if state.since is not None else GUARD_OK


def _released(state: RelayGuardState) -> RelayGuardStep:
    cleared = ALARM_CLEARED if state.alarm else None
    return RelayGuardStep(RelayGuardState(handled_request_at=state.handled_request_at), None, GUARD_OK, alarm=cleared)


def guard_step(state: RelayGuardState, inputs: RelayGuardInputs) -> RelayGuardStep:
    """One decision. ``attempts`` grows only when a send is returned."""
    now = inputs.now
    if not inputs.owner or inputs.master_mode not in COMMAND_MODES:
        # Nothing can be commanded: keep what is known and keep the alarm.
        return RelayGuardStep(replace(state, pulse_off_at=None), None, _status(state))

    if state.pulse_off_at is not None and inputs.action != COMMAND_HEAT:
        if now < state.pulse_off_at:
            return RelayGuardStep(state, None, _status(state), wake_at=state.pulse_off_at)
        done = replace(state, pulse_off_at=None, last_send_at=now)
        return RelayGuardStep(done, COMMAND_OFF, _status(done), wake_at=now + _retry_after(done.attempts))

    # With the master in ``heat`` an action ``none`` keeps a wanted heating.
    if inputs.action == COMMAND_HEAT or (inputs.master_mode == COMMAND_HEAT and inputs.action == ACTION_NONE):
        return _released(state)

    relay_on = inputs.relay_action == RELAY_HEATING
    record = inputs.record
    orphan = (
        record is not None
        and record.mode == COMMAND_HEAT
        and record.attempts > 0
        and record.status != STATUS_CONFIRMED
        and inputs.master_mode == COMMAND_OFF
        and record.at != state.handled_request_at
    )
    if orphan:
        sent = replace(
            state,
            since=state.since if state.since is not None else (now if relay_on else None),
            attempts=state.attempts + 1 if relay_on else state.attempts,
            last_send_at=now,
            handled_request_at=record.at,
        )
        alarm = ALARM_FORCING if relay_on and sent.alarm is None else None
        if alarm:
            sent = replace(sent, alarm=alarm)
        return RelayGuardStep(sent, COMMAND_OFF, _status(sent), wake_at=now + FAST_RETRY_S, alarm=alarm)

    if not relay_on:
        return _released(state)

    since = state.since if state.since is not None else now
    if state.attempts == 0:
        due = since + GRACE_S
    else:
        due = (state.last_send_at if state.last_send_at is not None else now) + _retry_after(state.attempts)
    if now < due:
        waiting = replace(state, since=since)
        return RelayGuardStep(waiting, None, _status(waiting), wake_at=due)

    attempts = state.attempts + 1
    pulse = attempts > PLAIN_ATTEMPTS
    alarm = None
    if attempts >= STUCK_ATTEMPTS and state.alarm != ALARM_STUCK:
        alarm = ALARM_STUCK
    elif state.alarm is None:
        alarm = ALARM_FORCING
    sent = replace(state, since=since, attempts=attempts, last_send_at=now, pulse_off_at=now + PULSE_S if pulse else None, alarm=alarm or state.alarm)
    wake = now + (PULSE_S if pulse else _retry_after(attempts))
    return RelayGuardStep(sent, COMMAND_HEAT if pulse else COMMAND_OFF, _status(sent), wake_at=wake, alarm=alarm)
