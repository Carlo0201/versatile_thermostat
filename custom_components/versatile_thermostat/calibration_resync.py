"""When to recompute a TRV calibration although the room sensor did not change.

The calibration is normally recomputed when the room sensor reports. A TRV warmed by its own
radiator can drift afterwards and keep its valve closed while the room still asks for heat. The
periodic control cycle recomputes it too, but only:

* when the TRV reading differs from the one used last time. After a new offset the TRV may report
  late: computing again with the new offset and the old reading would add the correction twice;
* not more often than every ``MIN_INTERVAL_S`` (each correction is a Zigbee write to a battery device);
* with a room reading no older than ``MAX_ROOM_AGE_S``: with a silent room sensor the TRV keeps
  its own measure, which is what stops it from heating forever.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Final

MIN_INTERVAL_S: Final = 300.0
MAX_ROOM_AGE_S: Final = 3600.0


@dataclass(frozen=True, slots=True)
class CalibrationSync:
    """The last computation: TRV reading, when, offset contained in that reading and offset left on the TRV."""

    local_temp: float
    at: datetime
    reading_offset: float
    offset: float


def offset_in_reading(previous: CalibrationSync | None, local_temp: float, current_offset: float) -> float:
    """The offset already contained in ``local_temp``, to be removed before computing the new one.

    This applies to every recomputation, room sensor included. A TRV that has not reported since the
    last write still shows the reading taken with the older offset: removing the new one would add the
    same correction again at each room sensor report. An offset changed by somebody else is trusted.
    """
    if previous is not None and local_temp == previous.local_temp and current_offset == previous.offset:
        return previous.reading_offset
    return current_offset


def resync_due(previous: CalibrationSync | None, local_temp: float | None, room_measured_at: datetime | None, now: datetime) -> bool:
    """Whether the periodic cycle has to recompute this calibration."""
    if local_temp is None or room_measured_at is None:
        return False
    if not 0 <= (now - room_measured_at).total_seconds() <= MAX_ROOM_AGE_S:
        return False
    if previous is None:
        return True
    return local_temp != previous.local_temp and (now - previous.at).total_seconds() >= MIN_INTERVAL_S
