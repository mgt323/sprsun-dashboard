"""Virtual power model, gap-capped trapezoidal basis integration, and JSONL replay."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from sprsun_monitor.energy.models import (
    BasisIntegrals,
    ComponentEnergy,
    ComponentPower,
    EnergySummary,
    PowerCalibration,
    PowerSample,
)
from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.recording.format import FrameRecord
from sprsun_monitor.recording.recorder import JsonlReader
from sprsun_monitor.registers.codec import decode_register
from sprsun_monitor.registers.schema import RegisterMap

_SQRT3 = math.sqrt(3.0)
_FAN_REF_BASE_RPM = 1000.0
_FAN_FALLBACK_MAX_RPM = 800.0


def is_compressor_active(sample: PowerSample) -> bool:
    """Return True strictly when compressor speed and inverter motor voltage are positive."""
    return (
        sample.compressor_actual_speed_rps is not None
        and sample.compressor_actual_speed_rps > 0.0
        and sample.motor_voltage_v is not None
        and sample.motor_voltage_v > 0.0
    )


def resolve_fan_rpm(sample: PowerSample) -> float:
    """Resolve active DC fan RPM using FW 2325 feedback precedence."""
    if sample.dc_fan2_feedback_rpm is not None and sample.dc_fan2_feedback_rpm > 0.0:
        return sample.dc_fan2_feedback_rpm
    if sample.dc_fan1_feedback_rpm is not None and sample.dc_fan1_feedback_rpm > 0.0:
        return sample.dc_fan1_feedback_rpm
    if sample.dc_fan2_feedback_rpm is not None or sample.dc_fan1_feedback_rpm is not None:
        return 0.0
    if sample.fan_output_pct is not None and sample.fan_output_pct > 0.0:
        return (sample.fan_output_pct / 100.0) * _FAN_FALLBACK_MAX_RPM
    return 0.0


def _instantaneous_basis(sample: PowerSample) -> dict[str, float]:
    active = is_compressor_active(sample)
    motor_kwh_raw = (sample.motor_power_kw or 0.0) if active else 0.0
    motor_vi_kvah = (
        (_SQRT3 * (sample.motor_voltage_v or 0.0) * (sample.motor_current_a or 0.0) / 1000.0)
        if active
        else 0.0
    )

    fan_rpm = resolve_fan_rpm(sample)
    fan_on = 1.0 if (fan_rpm > 0.0 or (sample.fan_output_pct or 0.0) > 0.0) else 0.0
    fan_cubic = (fan_rpm / _FAN_REF_BASE_RPM) ** 3 if fan_rpm > 0.0 else 0.0

    pump_pct = sample.pump_output_pct
    pump_on = (
        1.0
        if ((pump_pct is not None and pump_pct > 0.0) or bool(sample.do4_pump_candidate))
        else 0.0
    )
    if pump_pct is not None:
        clamped = min(1.0, max(0.0, pump_pct / 100.0))
        pump_cubic = clamped**3
    else:
        pump_cubic = 1.0 if sample.do4_pump_candidate is True else 0.0

    return {
        "compressor_run_hours": 1.0 if active else 0.0,
        "motor_kwh_raw": motor_kwh_raw,
        "motor_vi_kvah": motor_vi_kvah,
        "fan_on_hours": fan_on,
        "fan_cubic_hours": fan_cubic,
        "pump_on_hours": pump_on,
        "pump_cubic_hours": pump_cubic,
        "chassis_heater_hours": 1.0 if sample.do5_chassis_heater_candidate else 0.0,
        "crank_heater_hours": 1.0 if sample.do6_crank_heater else 0.0,
        "backup_heater_hours": 1.0 if sample.do9_backup_heater else 0.0,
    }


class BasisIntegrator:
    """Computes gap-capped trapezoidal basis integrals across consecutive samples."""

    def __init__(self, max_gap_s: float = 300.0) -> None:
        if max_gap_s <= 0.0:
            raise ValueError(f"max_gap_s must be > 0, got {max_gap_s}")
        self.max_gap_s = max_gap_s
        self._prev: PowerSample | None = None

    @property
    def previous_sample(self) -> PowerSample | None:
        return self._prev

    def seed(self, sample: PowerSample) -> None:
        """Seed the integrator baseline from persisted storage for restart continuity."""
        self._prev = sample

    def step(self, sample: PowerSample) -> BasisIntegrals:
        """Integrate the interval ending at `sample` and advance the previous sample."""
        prev = self._prev
        self._prev = sample
        if prev is None:
            return BasisIntegrals(interval_s=None, gap_capped=True)

        dt = (sample.ts - prev.ts).total_seconds()
        if dt <= 0.0 or dt > self.max_gap_s:
            return BasisIntegrals(interval_s=max(0.0, dt), gap_capped=True)

        dh = dt / 3600.0
        b0 = _instantaneous_basis(prev)
        b1 = _instantaneous_basis(sample)
        return BasisIntegrals(
            interval_s=dt,
            gap_capped=False,
            valid_hours=dh,
            compressor_run_hours=0.5
            * (b0["compressor_run_hours"] + b1["compressor_run_hours"])
            * dh,
            motor_kwh_raw=0.5 * (b0["motor_kwh_raw"] + b1["motor_kwh_raw"]) * dh,
            motor_vi_kvah=0.5 * (b0["motor_vi_kvah"] + b1["motor_vi_kvah"]) * dh,
            fan_on_hours=0.5 * (b0["fan_on_hours"] + b1["fan_on_hours"]) * dh,
            fan_cubic_hours=0.5 * (b0["fan_cubic_hours"] + b1["fan_cubic_hours"]) * dh,
            pump_on_hours=0.5 * (b0["pump_on_hours"] + b1["pump_on_hours"]) * dh,
            pump_cubic_hours=0.5 * (b0["pump_cubic_hours"] + b1["pump_cubic_hours"]) * dh,
            chassis_heater_hours=0.5
            * (b0["chassis_heater_hours"] + b1["chassis_heater_hours"])
            * dh,
            crank_heater_hours=0.5 * (b0["crank_heater_hours"] + b1["crank_heater_hours"]) * dh,
            backup_heater_hours=0.5 * (b0["backup_heater_hours"] + b1["backup_heater_hours"]) * dh,
        )


def evaluate_basis_energy(basis: BasisIntegrals, cal: PowerCalibration) -> ComponentEnergy:
    """Evaluate kWh component breakdown from summed basis integrals and calibration."""
    comp_overhead_kwh = (cal.inverter_active_overhead_w / 1000.0) * basis.compressor_run_hours
    comp_kwh_direct = basis.motor_kwh_raw / cal.inverter_efficiency + comp_overhead_kwh
    comp_kwh_vi = (
        basis.motor_vi_kvah * cal.motor_pf
    ) / cal.inverter_efficiency + comp_overhead_kwh

    fan_kwh = (cal.fan_idle_w / 1000.0) * basis.fan_on_hours + (cal.fan_max_w / 1000.0) * (
        (_FAN_REF_BASE_RPM / cal.fan_ref_rpm) ** 3
    ) * basis.fan_cubic_hours
    pump_kwh = (cal.pump_min_w / 1000.0) * basis.pump_on_hours + (
        cal.pump_var_w / 1000.0
    ) * basis.pump_cubic_hours
    chassis_heater_kwh = (cal.chassis_heater_w / 1000.0) * basis.chassis_heater_hours
    crank_heater_kwh = (cal.crank_heater_w / 1000.0) * basis.crank_heater_hours
    backup_heater_kwh = (cal.backup_heater_w / 1000.0) * basis.backup_heater_hours
    standby_kwh = (cal.standby_w / 1000.0) * basis.valid_hours

    aux_total = (
        fan_kwh
        + pump_kwh
        + chassis_heater_kwh
        + crank_heater_kwh
        + backup_heater_kwh
        + standby_kwh
    )
    return ComponentEnergy(
        comp_kwh_vi=comp_kwh_vi,
        comp_kwh_direct=comp_kwh_direct,
        fan_kwh=fan_kwh,
        pump_kwh=pump_kwh,
        chassis_heater_kwh=chassis_heater_kwh,
        crank_heater_kwh=crank_heater_kwh,
        backup_heater_kwh=backup_heater_kwh,
        standby_kwh=standby_kwh,
        total_kwh_vi=comp_kwh_vi + aux_total,
        total_kwh_direct=comp_kwh_direct + aux_total,
    )


def evaluate_instantaneous_power(sample: PowerSample, cal: PowerCalibration) -> ComponentPower:
    """Evaluate instantaneous electrical power (Watts) reusing `evaluate_basis_energy()`."""
    unit_basis = BasisIntegrals(valid_hours=1.0, **_instantaneous_basis(sample))
    kwh_per_hr = evaluate_basis_energy(unit_basis, cal)
    return ComponentPower(
        comp_w_vi=kwh_per_hr.comp_kwh_vi * 1000.0,
        comp_w_direct=kwh_per_hr.comp_kwh_direct * 1000.0,
        fan_w=kwh_per_hr.fan_kwh * 1000.0,
        pump_w=kwh_per_hr.pump_kwh * 1000.0,
        chassis_heater_w=kwh_per_hr.chassis_heater_kwh * 1000.0,
        crank_heater_w=kwh_per_hr.crank_heater_kwh * 1000.0,
        backup_heater_w=kwh_per_hr.backup_heater_kwh * 1000.0,
        standby_w=kwh_per_hr.standby_kwh * 1000.0,
        total_w_vi=kwh_per_hr.total_kwh_vi * 1000.0,
        total_w_direct=kwh_per_hr.total_kwh_direct * 1000.0,
    )


def invert_comp_power_band_kw(
    low_kw: float,
    high_kw: float,
    cal: PowerCalibration,
    model: Literal["vi", "direct"],
) -> tuple[float, float]:
    """Invert calibrated AC compressor kW bounds into raw SQL filter thresholds.

    Returns ``(low_raw, high_raw)`` where raw units are ``motor_power_kw`` for ``direct``
    and ``motor_voltage_v * motor_current_a`` (V*A) for ``vi``.
    """
    if low_kw < 0.0 or high_kw <= low_kw:
        raise ValueError(
            f"Invalid compressor power band: require 0 <= low_kw < high_kw, "
            f"got [{low_kw}, {high_kw})"
        )
    overhead_kw = cal.inverter_active_overhead_w / 1000.0
    if model == "direct":
        low_raw = max(0.0, (low_kw - overhead_kw) * cal.inverter_efficiency)
        high_raw = max(0.0, (high_kw - overhead_kw) * cal.inverter_efficiency)
        return (low_raw, high_raw)
    if model == "vi":
        denom = _SQRT3 * cal.motor_pf
        low_raw = max(0.0, ((low_kw - overhead_kw) * 1000.0 * cal.inverter_efficiency) / denom)
        high_raw = max(0.0, ((high_kw - overhead_kw) * 1000.0 * cal.inverter_efficiency) / denom)
        return (low_raw, high_raw)
    raise ValueError(f"Unsupported compressor power model: {model!r}")


def _mean_or_none(values: list[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def _as_float(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _as_bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    return None


def integrate_jsonl_replay(
    jsonl_path: Path,
    reg_map: RegisterMap,
    cal: PowerCalibration,
    *,
    max_gap_s: float = 300.0,
    start: datetime | None = None,
    end: datetime | None = None,
    model: Literal["vi", "direct"] | None = None,
) -> EnergySummary:
    """Compute energy summary offline directly from a recorded JSONL frame log."""
    selected_model: Literal["vi", "direct"] = model or cal.default_comp_model
    reader = JsonlReader(jsonl_path)

    cycles: dict[int, list[FrameRecord]] = {}
    for frame in reader.frames:
        cycles.setdefault(frame.cycle, []).append(frame)

    cycle_items: list[tuple[datetime, int, list[FrameRecord]]] = []
    for cycle_id, frames in cycles.items():
        ts = max(f.ts for f in frames)
        if start is not None and ts < start:
            continue
        if end is not None and ts >= end:
            continue
        cycle_items.append((ts, cycle_id, frames))

    cycle_items.sort(key=lambda item: (item[0], item[1]))

    integrator = BasisIntegrator(max_gap_s=max_gap_s)
    totals_basis = BasisIntegrals()
    gap_capped_count = 0

    inlet_vals: list[float] = []
    outlet_vals: list[float] = []
    outdoor_vals: list[float] = []
    dhw_vals: list[float] = []
    comp_speed_vals: list[float] = []
    latency_vals: list[float] = []

    for ts, _cycle_id, frames in cycle_items:
        slot_values: dict[tuple[FunctionCode, int], int | bool] = {}
        cycle_latency = 0.0
        for frame in frames:
            cycle_latency += frame.latency_ms
            if frame.values is not None:
                for offset, raw_val in enumerate(frame.values):
                    slot_values[(frame.fc, frame.address + offset)] = raw_val

        decoded: dict[str, object] = {}
        for reg in reg_map.registers:
            raw_slice: list[int | bool] = []
            complete = True
            for offset in range(reg.register_count):
                key = (reg.fc, reg.address + offset)
                if key not in slot_values:
                    complete = False
                    break
                raw_slice.append(slot_values[key])
            if complete:
                decoded[reg.key] = decode_register(reg, raw_slice).value

        sample = PowerSample(
            ts=ts,
            compressor_actual_speed_rps=_as_float(decoded.get("compressor_actual_speed_rps")),
            motor_power_kw=_as_float(decoded.get("motor_power_kw")),
            motor_voltage_v=_as_float(decoded.get("motor_voltage_v")),
            motor_current_a=_as_float(decoded.get("motor_current_a")),
            dc_fan1_feedback_rpm=_as_float(decoded.get("dc_fan1_feedback_rpm")),
            dc_fan2_feedback_rpm=_as_float(decoded.get("dc_fan2_feedback_rpm")),
            fan_output_pct=_as_float(decoded.get("fan_output_pct")),
            pump_output_pct=_as_float(decoded.get("pump_output_pct")),
            do4_pump_candidate=_as_bool(decoded.get("do4_pump_candidate")),
            do5_chassis_heater_candidate=_as_bool(decoded.get("do5_chassis_heater_candidate")),
            do6_crank_heater=_as_bool(decoded.get("do6_crank_heater")),
            do9_backup_heater=_as_bool(decoded.get("do9_backup_heater")),
        )
        step = integrator.step(sample)
        if step.gap_capped:
            gap_capped_count += 1
        totals_basis = BasisIntegrals(
            valid_hours=totals_basis.valid_hours + step.valid_hours,
            compressor_run_hours=totals_basis.compressor_run_hours + step.compressor_run_hours,
            motor_kwh_raw=totals_basis.motor_kwh_raw + step.motor_kwh_raw,
            motor_vi_kvah=totals_basis.motor_vi_kvah + step.motor_vi_kvah,
            fan_on_hours=totals_basis.fan_on_hours + step.fan_on_hours,
            fan_cubic_hours=totals_basis.fan_cubic_hours + step.fan_cubic_hours,
            pump_on_hours=totals_basis.pump_on_hours + step.pump_on_hours,
            pump_cubic_hours=totals_basis.pump_cubic_hours + step.pump_cubic_hours,
            chassis_heater_hours=totals_basis.chassis_heater_hours + step.chassis_heater_hours,
            crank_heater_hours=totals_basis.crank_heater_hours + step.crank_heater_hours,
            backup_heater_hours=totals_basis.backup_heater_hours + step.backup_heater_hours,
        )

        if (v := _as_float(decoded.get("inlet_temp"))) is not None:
            inlet_vals.append(v)
        if (v := _as_float(decoded.get("outlet_temp"))) is not None:
            outlet_vals.append(v)
        if (v := _as_float(decoded.get("outdoor_temp"))) is not None:
            outdoor_vals.append(v)
        if (v := _as_float(decoded.get("hot_water_temp"))) is not None:
            dhw_vals.append(v)
        if (v := sample.compressor_actual_speed_rps) is not None:
            comp_speed_vals.append(v)
        latency_vals.append(cycle_latency)

    if cycle_items:
        win_start = start or cycle_items[0][0]
        win_end = end or cycle_items[-1][0]
    else:
        fallback = datetime.now(UTC)
        win_start = start or fallback
        win_end = end or win_start

    window_hours = (win_end - win_start).total_seconds() / 3600.0
    coverage_pct = (
        0.0
        if window_hours <= 0.0
        else min(100.0, (totals_basis.valid_hours / window_hours) * 100.0)
    )

    return EnergySummary(
        start=win_start,
        end=win_end,
        model=selected_model,
        bucket="raw",
        totals=evaluate_basis_energy(totals_basis, cal),
        valid_hours=totals_basis.valid_hours,
        coverage_pct=coverage_pct,
        sample_count=len(cycle_items),
        gap_capped_count=gap_capped_count,
        compressor_run_hours=totals_basis.compressor_run_hours,
        avg_inlet_temp_c=_mean_or_none(inlet_vals),
        avg_outlet_temp_c=_mean_or_none(outlet_vals),
        avg_outdoor_temp_c=_mean_or_none(outdoor_vals),
        avg_hot_water_temp_c=_mean_or_none(dhw_vals),
        avg_comp_speed_rps=_mean_or_none(comp_speed_vals),
        avg_poll_latency_ms=_mean_or_none(latency_vals),
        buckets=[],
    )
