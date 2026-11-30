"""Comfort profile of a PDC split (Quiet, fan, louvres, display, beep).

Port of the automations ``*_profilo_comfort_split_automatico``. The two rooms use the same rules and
differ only by their entities, which come from the configuration.

Time bands are in ``Europe/Rome`` (half open, like the Home Assistant ``time`` condition):

* 21:00-07:00  Quiet, no fan command, louvres still;
* 07:00-09:00  fan ``low``, louvres ``vertical``;
* 09:00-19:00  louvres ``vertical``; fan ``medium`` with a room gap >= 1 degree, ``low`` at <= 0.5,
  in between the current ``medium`` is kept;
* 19:00-21:00  fan ``low``, louvres still.

The profile never switches the split on or off and never writes a temperature. The sequence is the
baseline one: wait 2 s, beep off, preset (8 s wait), fan, louvres, then display off after a start or a
function change (5 s wait, 8 s verification, one verified retry).

No Home Assistant import and no global clock: the host reads the plant, sleeps and sends. Before every
command the host is asked again whether the profile still applies (``view()`` returns ``None`` when it
does not), so a manual override, a lost entity, a different session or a stop end the sequence.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Protocol
from zoneinfo import ZoneInfo

_LOGGER = logging.getLogger(__name__)

try:  # loaded at import time: never a blocking read from the event loop
    TIME_ZONE: ZoneInfo | None = ZoneInfo("Europe/Rome")
except (KeyError, OSError, ValueError):  # pragma: no cover - a host without the tz database
    TIME_ZONE = None

POWER_LIMIT_W: Final = 2700.0
SETTLE_S: Final = 2.0
PRESET_WAIT_S: Final = 8.0
DISPLAY_DELAY_S: Final = 5.0
DISPLAY_WAIT_S: Final = 8.0
POLL_S: Final = 0.5
#: The same command is not sent again before this time: SmartThings confirms late (the baseline retried once a minute).
REPEAT_S: Final = 60.0
CLASSIFY_WAIT_S: Final = 10.0

BAND_NIGHT: Final = "night"
BAND_MORNING: Final = "morning"
BAND_DAY: Final = "day"
BAND_EVENING: Final = "evening"

ERROR_DISPLAY: Final = "display_not_confirmed"
ERROR_TIME_ZONE: Final = "time_zone_unavailable"


@dataclass(frozen=True, slots=True)
class ComfortProfile:
    """What the split should be doing now. ``fan`` is ``None`` when the band sends no fan command."""

    band: str
    preset: str
    swing: str
    fan: str | None


@dataclass(frozen=True, slots=True)
class ComfortView:
    """One coherent read, returned only while the profile applies."""

    preset_mode: str | None
    swing_mode: str | None
    fan_mode: str | None
    temperature: float | None
    target: float | None
    display: str | None
    beep: str | None


def local_hour(now: float) -> int | None:
    """Hour of the day in ``Europe/Rome`` (daylight saving included)."""
    return None if TIME_ZONE is None else datetime.fromtimestamp(now, TIME_ZONE).hour


def comfort_profile(hour: int, temperature: float | None, target: float | None, current_fan: str | None) -> ComfortProfile:
    """The profile of one hour of the day. ``temperature``/``target`` are those of the radiator side of the room."""
    if hour >= 21 or hour < 7:
        return ComfortProfile(BAND_NIGHT, "quiet", "off", None)
    if hour < 9:
        return ComfortProfile(BAND_MORNING, "none", "vertical", "low")
    if hour < 19:
        fan = "low"
        if temperature is not None and target is not None:
            gap = round(target - temperature, 3)
            if gap >= 1 or (gap > 0.5 and current_fan == "medium"):
                fan = "medium"
        return ComfortProfile(BAND_DAY, "none", "vertical", fan)
    return ComfortProfile(BAND_EVENING, "none", "off", "low")


@dataclass(slots=True)
class ComfortMemory:
    """Per room memory, in RAM only: after a restart commands are sent only for what differs."""

    session: int | None = None
    refresh_display: bool = False
    sent: dict[str, tuple[Any, float]] = field(default_factory=dict)
    sending: bool = False
    band: str | None = None
    last_error: str | None = None

    def adopt_session(self, token: int) -> None:
        """A new session starts clean: the display has to be switched off again."""
        if self.session != token:
            self.session = token
            self.refresh_display = True
            self.sent.clear()
            self.last_error = None

    def recently(self, key: str, value: Any, now: float) -> bool:
        """The same value was sent a moment ago and has not been confirmed yet."""
        last = self.sent.get(key)
        return last is not None and last[0] == value and 0 <= now - last[1] < REPEAT_S


@dataclass(frozen=True, slots=True)
class ComfortEntities:
    """Entities of one room."""

    split: str
    display: str | None = None
    beep: str | None = None


class ComfortHost(Protocol):
    """What the sequence needs from the runtime."""

    def now(self) -> float:
        """Current time, Unix seconds."""

    def view(self) -> ComfortView | None:
        """Fresh read; ``None`` when the profile no longer applies (the sequence ends)."""

    def classifying(self) -> bool:
        """A split change is still being classified (manual or expected): nothing is sent meanwhile."""

    async def sleep(self, seconds: float) -> None:
        """Wait on the host clock."""

    def send(self, domain: str, service: str, data: dict[str, Any]) -> Awaitable[None]:
        """Send one command as the integration (registered as an expected effect). Raises on failure."""


def has_work(view: ComfortView, memory: ComfortMemory, entities: ComfortEntities, now: float) -> bool:
    """Whether a sequence would send something now."""
    hour = local_hour(now)
    if hour is None:
        memory.last_error = ERROR_TIME_ZONE
        return False
    profile = comfort_profile(hour, view.temperature, view.target, view.fan_mode)
    memory.band = profile.band
    if entities.beep and view.beep == "on" and not memory.recently("beep", "off", now):
        return True
    if view.preset_mode != profile.preset and not memory.recently("preset", profile.preset, now):
        return True
    if profile.fan is not None and view.preset_mode == "none" and view.fan_mode != profile.fan and not memory.recently("fan", profile.fan, now):
        return True
    if view.swing_mode != profile.swing and not memory.recently("swing", profile.swing, now):
        return True
    if entities.display and view.display in ("on", "off"):
        return memory.refresh_display or (view.display == "on" and not memory.recently("display", "off", now))
    return False


async def _read(host: ComfortHost) -> ComfortView | None:
    """Wait for a pending classification, then read. The caller sends without awaiting in between."""
    waited = 0.0
    while host.classifying():
        if waited >= CLASSIFY_WAIT_S:
            return None
        await host.sleep(POLL_S)
        waited += POLL_S
    return host.view()


async def _send(host: ComfortHost, memory: ComfortMemory, key: str, value: Any, domain: str, service: str, data: dict[str, Any]) -> None:
    memory.sent[key] = (value, host.now())
    memory.sending = True
    try:
        await host.send(domain, service, data)
    except Exception as err:  # noqa: BLE001 - the baseline continues on error and re-reads the state
        memory.last_error = f"command_failed:{domain}.{service}:{type(err).__name__}"
        _LOGGER.warning("PDC comfort: %s.%s failed: %s", domain, service, err)
    finally:
        memory.sending = False


async def _wait_for(host: ComfortHost, check, timeout_s: float) -> bool | None:
    """``True`` confirmed, ``False`` timeout, ``None`` the profile stopped applying."""
    waited = 0.0
    while True:
        view = host.view()
        if view is None:
            return None
        if check(view):
            return True
        if waited >= timeout_s:
            return False
        await host.sleep(POLL_S)
        waited += POLL_S


async def run_comfort(host: ComfortHost, memory: ComfortMemory, entities: ComfortEntities) -> None:
    """One sequence. Returns as soon as the profile no longer applies."""
    await host.sleep(SETTLE_S)
    view = await _read(host)
    hour = local_hour(host.now())
    if view is None or hour is None:
        return
    profile = comfort_profile(hour, view.temperature, view.target, view.fan_mode)
    memory.band = profile.band
    memory.last_error = None
    changed = False
    split = {"entity_id": entities.split}

    if entities.beep and view.beep == "on" and not memory.recently("beep", "off", host.now()):
        await _send(host, memory, "beep", "off", "switch", "turn_off", {"entity_id": entities.beep})
        if (view := await _read(host)) is None:
            return

    if view.preset_mode != profile.preset and not memory.recently("preset", profile.preset, host.now()):
        changed = True
        await _send(host, memory, "preset", profile.preset, "climate", "set_preset_mode", {**split, "preset_mode": profile.preset})
        if await _wait_for(host, lambda v: v.preset_mode == profile.preset, PRESET_WAIT_S) is None:
            return
        if (view := await _read(host)) is None:
            return

    if profile.fan is not None and view.preset_mode == "none" and view.fan_mode != profile.fan and not memory.recently("fan", profile.fan, host.now()):
        changed = True
        await _send(host, memory, "fan", profile.fan, "climate", "set_fan_mode", {**split, "fan_mode": profile.fan})
        if (view := await _read(host)) is None:
            return

    if view.swing_mode != profile.swing and not memory.recently("swing", profile.swing, host.now()):
        changed = True
        await _send(host, memory, "swing", profile.swing, "climate", "set_swing_mode", {**split, "swing_mode": profile.swing})
        if (view := await _read(host)) is None:
            return

    if not entities.display or view.display not in ("on", "off"):
        return  # a missing or unavailable display is never commanded
    if changed:
        memory.refresh_display = True  # the split lights the display again after a function change
    if not memory.refresh_display and not (view.display == "on" and not memory.recently("display", "off", host.now())):
        return

    await host.sleep(DISPLAY_DELAY_S)
    for _attempt in range(2):
        view = await _read(host)
        if view is None or view.display not in ("on", "off"):
            return
        await _send(host, memory, "display", "off", "switch", "turn_off", {"entity_id": entities.display})
        confirmed = await _wait_for(host, lambda v: v.display == "off", DISPLAY_WAIT_S)
        if confirmed is None:
            return
        if confirmed:
            memory.refresh_display = False
            return
    memory.refresh_display = False  # reported; the periodic check tries again only while the display reads ``on``
    memory.last_error = ERROR_DISPLAY
