"""Room-temperature policy for Avatto TRVs controlled through their setpoint."""

import math

START_GAP = 0.3
# Degrees above the target sent while the room asks for heat.
HOLD_OPEN_OFFSET = 5.0
# Radiators stop at the target (the heat pump keeps its own margin).
STOP_MARGIN = 0.0


def room_demand(current: float | None, target: float | None, was_heating: bool) -> bool | None:
    """Apply hysteresis, or defer to normal regulation if either reading is missing."""
    if current is None or target is None or not math.isfinite(current) or not math.isfinite(target):
        return None
    gap = round(target - current, 3)
    return gap > -STOP_MARGIN if was_heating else gap >= START_GAP


def heating_setpoint(target: float, step: float) -> float:
    """Setpoint that holds the valve open for as long as the room asks for heat.

    The TRV closes by itself below its setpoint, on a coarse reading that moves with
    the radiator and with the calibration: sent far above the target, only the room
    sensor decides when the demand ends. The offset stays bounded, so a valve left
    behind by a stopped Home Assistant does not ask for the device maximum.
    """
    return round(math.floor((target + HOLD_OPEN_OFFSET + 1e-9) / step) * step, 6)
