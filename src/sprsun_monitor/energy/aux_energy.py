"""Pure trapezoidal energy integration for auxiliary DHW immersion heater telemetry."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from sprsun_monitor.storage.models import DhwHeaterEnergyStats


def integrate_dhw_heater_samples(
    samples: Sequence[tuple[datetime, float | None, bool | None]],
    *,
    active_power_min_w: float = 50.0,
    heating_threshold_w: float = 500.0,
    max_gap_s: float = 300.0,
) -> DhwHeaterEnergyStats:
    """Integrate ordered ``(ts, power_w, _is_heating_ignored)`` samples trapezoidally.

    Excludes idle/BL0937 noise strictly below `active_power_min_w` (`eff_w = 0.0`).
    Determines active heating strictly from `power_w >= heating_threshold_w`.
    Matches `ReadOnlyStorageRepository.query_dhw_heater_energy()` SQL identically.
    """
    if not samples:
        return DhwHeaterEnergyStats()

    ordered = sorted(samples, key=lambda item: item[0])
    kwh = 0.0
    active_hours = 0.0
    cycles = 0
    peak_w = 0.0

    prev_ts: datetime | None = None
    prev_eff_w = 0.0
    prev_is_heat = False

    for ts, power_w, _ignored_flag in ordered:
        eff_w = float(power_w) if (power_w is not None and power_w >= active_power_min_w) else 0.0
        is_heat = bool(power_w is not None and power_w >= heating_threshold_w)
        if eff_w > peak_w:
            peak_w = eff_w

        dt_s: float | None = None
        if prev_ts is not None:
            dt_s = (ts - prev_ts).total_seconds()
            if 0.0 < dt_s <= max_gap_s:
                kwh += 0.5 * (prev_eff_w + eff_w) * dt_s / 3_600_000.0
                if is_heat and prev_is_heat:
                    edge_w = 1.0
                elif is_heat or prev_is_heat:
                    edge_w = 0.5
                else:
                    edge_w = 0.0
                active_hours += edge_w * dt_s / 3_600.0

        if is_heat and (not prev_is_heat or dt_s is None or dt_s > max_gap_s):
            cycles += 1

        prev_ts = ts
        prev_eff_w = eff_w
        prev_is_heat = is_heat

    return DhwHeaterEnergyStats(
        dhw_heater_kwh=round(kwh, 4),
        dhw_heater_active_hours=round(active_hours, 3),
        dhw_heater_cycles=cycles,
        dhw_heater_peak_w=round(peak_w, 1),
        sample_count=len(ordered),
    )
