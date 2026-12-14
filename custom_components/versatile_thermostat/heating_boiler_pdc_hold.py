"""After a manual override the boiler waits for the heat pump of the room to decide (pure rule).

A manual override starts the boiler at once. In a room with a heat pump that start is premature: the pump needs
its stability time and, if it takes the room, the radiator is suspended a couple of minutes later. While the
heat pump can still take the room, the room is left out of the boiler inputs; as soon as it cannot (a start
condition fails, or its data are missing) the room counts again and the manual start applies.

The hold only delays a start: it is bounded by ``HOLD_MAX_S`` whatever the heat pump publishes.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any, Final

HOLD_MAX_S: Final = 180.0
# The heat pump has not evaluated the new setpoint yet: wait at most this long for that evaluation.
FIRST_EVALUATION_S: Final = 45.0
SETTLE_S: Final = 3.0
# A manual override starts the boiler at once for this long; longer in rooms with a heat pump, so that the
# immediate start is still there when the hold ends.
MANUAL_AGE_S: Final = 120.0
MANUAL_AGE_WITH_PDC_S: Final = HOLD_MAX_S + MANUAL_AGE_S

_OPEN: Final = ("pass", "observe", "na")
# The heat pump publishes its last transaction even when none is running: phase ``idle`` (with the failure of
# the previous one) means that the pump is not taking the room, so it must not hold the boiler.
_NO_TRANSACTION_PHASES: Final = (None, "", "idle")


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def manual_request(started_at: float, now: float, has_pdc: bool) -> bool:
    """Whether a manual override still starts the boiler at once."""
    return 0 <= now - started_at < (MANUAL_AGE_WITH_PDC_S if has_pdc else MANUAL_AGE_S)


def pdc_hold(started_at: float, now: float, view: tuple[Any, Mapping[str, Any]] | None) -> bool:
    """``view`` is the last publication ``(state, attributes)`` of the heat pump of the room."""
    age = now - started_at
    if view is None or not 0 <= age < HOLD_MAX_S:
        return False
    attributes = view[1] or {}
    if attributes.get("mode") != "control" or attributes.get("owner") != "controller":
        return False
    evaluated = _number(attributes.get("evaluated_at"))
    if evaluated is None or evaluated < started_at + SETTLE_S:
        return age < FIRST_EVALUATION_S
    transaction = attributes.get("transaction")
    if attributes.get("managed") is True or (
        isinstance(transaction, Mapping) and transaction.get("phase") not in _NO_TRANSACTION_PHASES
    ):
        return True
    conditions = attributes.get("conditions")
    if not isinstance(conditions, (list, tuple)) or not conditions:
        return False
    # Everything but the stability time is met: the heat pump is about to take the room.
    return all(isinstance(item, Mapping) and (item.get("status") in _OPEN or item.get("id") == "stability") for item in conditions)
