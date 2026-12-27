"""Operating-state classification and gap-aware DHW tank trend helpers."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Literal

OperatingState = Literal["heating", "defrost", "standby", "shutdown"]

# FC02@7 (D03, 4-way reversing valve / defrost).
# Dec 27 telemetry-correlated; remains verified: false pending physical panel confirmation.
FC02_D03_DEFROST_BIT: int = 7


def classify_operating_state(
    comp_act_speed_rps: float | None,
    fan_rpm: float | None,
    pump_output_pct: float | None,
    raw_fc02_0_14_mask: int | None,
) -> OperatingState:
    """Classify the heat pump operating state from mechanical and D03 signals.

    Intentionally checks ``comp_act_speed_rps > 0`` (mechanical rotation) rather than
    ``motor_voltage_v > 0`` so classification stays independent of the electrical idle-current
    guard used in kWh integration.
    """
    comp = float(comp_act_speed_rps) if comp_act_speed_rps is not None else 0.0
    fan = float(fan_rpm) if fan_rpm is not None else 0.0
    pump = float(pump_output_pct) if pump_output_pct is not None else 0.0
    d03_active = (
        bool(raw_fc02_0_14_mask & (1 << FC02_D03_DEFROST_BIT))
        if raw_fc02_0_14_mask is not None
        else False
    )

    if comp > 0.0:
        if fan <= 0.0 or d03_active:
            return "defrost"
        return "heating"
    if pump > 0.0:
        return "standby"
    return "shutdown"


def compute_dhw_trend_c_per_h(
    samples: Sequence[tuple[datetime, float | None, bool]],
    *,
    min_span_s: float = 900.0,
) -> float | None:
    """Compute a gap-isolated Ordinary Least Squares (OLS) DHW slope in °C/h.

    Expects ``samples`` ordered ascending by timestamp as ``(ts, hot_water_temp_c, gap_capped)``.
    Walks backward from the latest sample and stops immediately after including any row with
    ``gap_capped=True`` (which marks a discontinuity *before* that row, making it the start of
    the latest contiguous run).
    """
    if not samples:
        return None

    tail: list[tuple[datetime, float | None]] = []
    for ts, temp_c, gap_capped in reversed(samples):
        tail.append((ts, temp_c))
        if gap_capped:
            break

    tail.reverse()
    valid = [(ts, float(temp_c)) for ts, temp_c in tail if temp_c is not None]
    if len(valid) < 2:
        return None

    t0 = valid[0][0]
    span_s = (valid[-1][0] - t0).total_seconds()
    if span_s < min_span_s:
        return None

    xs = [(ts - t0).total_seconds() / 3600.0 for ts, _ in valid]
    ys = [val for _, val in valid]
    n = float(len(valid))
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n

    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom <= 0.0:
        return None
    numer = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True))
    rounded = round(numer / denom, 2)
    return 0.0 if rounded == 0.0 else rounded
