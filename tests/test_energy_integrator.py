"""Unit tests for the virtual power model, basis integrator, and JSONL replay."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sprsun_monitor.energy import (
    BasisIntegrals,
    BasisIntegrator,
    ComponentPower,
    PowerCalibration,
    PowerSample,
    evaluate_basis_energy,
    evaluate_instantaneous_power,
    integrate_jsonl_replay,
    invert_comp_power_band_kw,
    is_compressor_active,
    resolve_fan_rpm,
)
from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.recording.format import FrameRecord, SessionHeader, TargetInfo
from sprsun_monitor.registers.schema import DataType, PollTier, RegisterDef, RegisterMap


def _ts(offset_s: float) -> datetime:
    return datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC) + timedelta(seconds=offset_s)


def _sum_basis(items: list[BasisIntegrals]) -> BasisIntegrals:
    return BasisIntegrals(
        valid_hours=sum(i.valid_hours for i in items),
        compressor_run_hours=sum(i.compressor_run_hours for i in items),
        motor_kwh_raw=sum(i.motor_kwh_raw for i in items),
        motor_vi_kvah=sum(i.motor_vi_kvah for i in items),
        fan_on_hours=sum(i.fan_on_hours for i in items),
        fan_cubic_hours=sum(i.fan_cubic_hours for i in items),
        pump_on_hours=sum(i.pump_on_hours for i in items),
        pump_cubic_hours=sum(i.pump_cubic_hours for i in items),
        chassis_heater_hours=sum(i.chassis_heater_hours for i in items),
        crank_heater_hours=sum(i.crank_heater_hours for i in items),
        backup_heater_hours=sum(i.backup_heater_hours for i in items),
    )


def test_idle_current_offset_and_voltage_zero_gate_compressor() -> None:
    idle_speed_zero = PowerSample(
        ts=_ts(0),
        compressor_actual_speed_rps=0.0,
        motor_power_kw=0.2,
        motor_voltage_v=136.0,
        motor_current_a=0.2,
    )
    idle_voltage_zero = PowerSample(
        ts=_ts(60),
        compressor_actual_speed_rps=45.0,
        motor_power_kw=1.2,
        motor_voltage_v=0.0,
        motor_current_a=0.2,
    )
    missing_fields = PowerSample(ts=_ts(120))
    active = PowerSample(
        ts=_ts(180),
        compressor_actual_speed_rps=45.0,
        motor_power_kw=1.4,
        motor_voltage_v=136.0,
        motor_current_a=5.9,
    )

    assert is_compressor_active(idle_speed_zero) is False
    assert is_compressor_active(idle_voltage_zero) is False
    assert is_compressor_active(missing_fields) is False
    assert is_compressor_active(active) is True

    integrator = BasisIntegrator(max_gap_s=300.0)
    b0 = integrator.step(idle_speed_zero)
    b1 = integrator.step(idle_voltage_zero)
    b2 = integrator.step(missing_fields)

    assert b0.gap_capped is True
    assert b0.valid_hours == 0.0
    assert b1.gap_capped is False
    assert b1.valid_hours == pytest.approx(60.0 / 3600.0)
    assert b1.compressor_run_hours == 0.0
    assert b1.motor_kwh_raw == 0.0
    assert b1.motor_vi_kvah == 0.0
    assert b2.compressor_run_hours == 0.0
    assert b2.motor_vi_kvah == 0.0


def test_active_compressor_vi_and_direct_energy_trapezoidal() -> None:
    s0 = PowerSample(
        ts=_ts(0),
        compressor_actual_speed_rps=50.0,
        motor_power_kw=1.4,
        motor_voltage_v=136.0,
        motor_current_a=5.9,
    )
    s1 = PowerSample(
        ts=_ts(180),
        compressor_actual_speed_rps=50.0,
        motor_power_kw=1.4,
        motor_voltage_v=136.0,
        motor_current_a=5.9,
    )
    integrator = BasisIntegrator(max_gap_s=300.0)
    integrator.step(s0)
    b = integrator.step(s1)

    dh = 180.0 / 3600.0
    expected_kva = math.sqrt(3.0) * 136.0 * 5.9 / 1000.0
    assert b.compressor_run_hours == pytest.approx(dh)
    assert b.motor_kwh_raw == pytest.approx(1.4 * dh)
    assert b.motor_vi_kvah == pytest.approx(expected_kva * dh)

    cal = PowerCalibration()
    energy = evaluate_basis_energy(b, cal)
    overhead = (cal.inverter_active_overhead_w / 1000.0) * dh
    assert energy.comp_kwh_direct == pytest.approx(1.4 * dh / cal.inverter_efficiency + overhead)
    assert energy.comp_kwh_vi == pytest.approx(
        (expected_kva * dh * cal.motor_pf) / cal.inverter_efficiency + overhead
    )
    assert energy.standby_kwh == pytest.approx((cal.standby_w / 1000.0) * dh)
    assert energy.total_kwh_vi == pytest.approx(energy.comp_kwh_vi + energy.standby_kwh)
    assert energy.total_kwh_direct == pytest.approx(energy.comp_kwh_direct + energy.standby_kwh)


def test_fan_rpm_precedence_and_retroactive_ref_rpm_calibration() -> None:
    assert (
        resolve_fan_rpm(
            PowerSample(ts=_ts(0), dc_fan1_feedback_rpm=0, dc_fan2_feedback_rpm=450)
        )
        == 450
    )
    assert (
        resolve_fan_rpm(
            PowerSample(ts=_ts(0), dc_fan1_feedback_rpm=320, dc_fan2_feedback_rpm=0)
        )
        == 320
    )
    assert (
        resolve_fan_rpm(
            PowerSample(
                ts=_ts(0),
                dc_fan1_feedback_rpm=0,
                dc_fan2_feedback_rpm=0,
                fan_output_pct=60.0,
            )
        )
        == 0.0
    )
    assert (
        resolve_fan_rpm(
            PowerSample(
                ts=_ts(0),
                dc_fan1_feedback_rpm=None,
                dc_fan2_feedback_rpm=None,
                fan_output_pct=50.0,
            )
        )
        == pytest.approx(400.0)
    )

    s0 = PowerSample(ts=_ts(0), dc_fan2_feedback_rpm=800.0)
    s1 = PowerSample(ts=_ts(300), dc_fan2_feedback_rpm=800.0)
    integrator = BasisIntegrator(max_gap_s=300.0)
    integrator.step(s0)
    b = integrator.step(s1)

    dh = 300.0 / 3600.0
    assert b.fan_on_hours == pytest.approx(dh)
    assert b.fan_cubic_hours == pytest.approx(((800.0 / 1000.0) ** 3) * dh)

    cal_800 = PowerCalibration(fan_idle_w=0.0, fan_max_w=100.0, fan_ref_rpm=800.0, standby_w=0.0)
    assert evaluate_basis_energy(b, cal_800).fan_kwh == pytest.approx(0.1 * dh)

    # Halving fan_ref_rpm scales cubic power up by 8x retroactively without rewriting basis.
    cal_400 = cal_800.model_copy(update={"fan_ref_rpm": 400.0})
    assert evaluate_basis_energy(b, cal_400).fan_kwh == pytest.approx(0.8 * dh)


def test_pump_and_heaters_basis_and_defaults() -> None:
    s0 = PowerSample(
        ts=_ts(0),
        pump_output_pct=50.0,
        do4_pump_candidate=True,
        do5_chassis_heater_candidate=True,
        do6_crank_heater=True,
        do9_backup_heater=False,
    )
    s1 = PowerSample(
        ts=_ts(300),
        pump_output_pct=None,
        do4_pump_candidate=True,
        do5_chassis_heater_candidate=True,
        do6_crank_heater=True,
        do9_backup_heater=True,
    )
    integrator = BasisIntegrator(max_gap_s=300.0)
    integrator.step(s0)
    b = integrator.step(s1)

    dh = 300.0 / 3600.0
    assert b.pump_on_hours == pytest.approx(dh)
    assert b.pump_cubic_hours == pytest.approx(0.5 * (0.5**3 + 1.0) * dh)
    assert b.chassis_heater_hours == pytest.approx(dh)
    assert b.crank_heater_hours == pytest.approx(dh)
    assert b.backup_heater_hours == pytest.approx(0.5 * dh)

    cal_default = PowerCalibration()
    assert cal_default.chassis_heater_w == 0.0
    energy = evaluate_basis_energy(b, cal_default)
    assert energy.chassis_heater_kwh == 0.0
    assert energy.crank_heater_kwh == pytest.approx((40.0 / 1000.0) * dh)
    assert energy.backup_heater_kwh == pytest.approx((3000.0 / 1000.0) * 0.5 * dh)


def test_gap_cap_boundary_and_seed_continuity() -> None:
    integrator = BasisIntegrator(max_gap_s=300.0)
    integrator.seed(PowerSample(ts=_ts(0), do6_crank_heater=True))

    # Exactly max_gap_s (300 s) is valid.
    at_limit = integrator.step(PowerSample(ts=_ts(300), do6_crank_heater=True))
    assert at_limit.gap_capped is False
    assert at_limit.interval_s == pytest.approx(300.0)
    assert at_limit.valid_hours == pytest.approx(300.0 / 3600.0)
    assert at_limit.crank_heater_hours == pytest.approx(300.0 / 3600.0)

    # 301 s exceeds max_gap_s and must be zeroed.
    over_limit = integrator.step(PowerSample(ts=_ts(601), do6_crank_heater=True))
    assert over_limit.gap_capped is True
    assert over_limit.interval_s == pytest.approx(301.0)
    assert over_limit.valid_hours == 0.0
    assert over_limit.crank_heater_hours == 0.0

    # Next sample integrates from ts=601.
    after_gap = integrator.step(PowerSample(ts=_ts(661), do6_crank_heater=True))
    assert after_gap.gap_capped is False
    assert after_gap.valid_hours == pytest.approx(60.0 / 3600.0)


def test_integrate_jsonl_replay_synthetic_fw2325(tmp_path: Path) -> None:
    reg_map = RegisterMap(
        registers=[
            RegisterDef(
                key="inlet_temp",
                name="Inlet",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=188,
                data_type=DataType.INT16,
                scale=0.1,
                poll_tier=PollTier.FAST,
            ),
            RegisterDef(
                key="outlet_temp",
                name="Outlet",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=189,
                data_type=DataType.INT16,
                scale=0.1,
                poll_tier=PollTier.FAST,
            ),
            RegisterDef(
                key="compressor_actual_speed_rps",
                name="Comp RPS",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=205,
                data_type=DataType.UINT16,
                scale=0.1,
                poll_tier=PollTier.FAST,
            ),
            RegisterDef(
                key="motor_power_kw",
                name="Motor Power",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=333,
                data_type=DataType.UINT16,
                scale=0.1,
                poll_tier=PollTier.FAST,
            ),
            RegisterDef(
                key="motor_voltage_v",
                name="Motor Voltage",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=334,
                data_type=DataType.UINT16,
                scale=1.0,
                poll_tier=PollTier.FAST,
            ),
            RegisterDef(
                key="motor_current_a",
                name="Motor Current",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=335,
                data_type=DataType.UINT16,
                scale=0.1,
                poll_tier=PollTier.FAST,
            ),
        ]
    )

    jsonl_path = tmp_path / "synthetic_fw2325.jsonl"
    header = SessionHeader(
        session_id="synth1",
        started_at=_ts(0),
        target=TargetInfo(host="mock", port=0, unit_id=1, framer="tcp", transport_kind="mock"),
    )
    lines = [header.model_dump_json()]
    seq = 0
    for cycle, offset_s, comp_rps, power_raw, volt, curr_raw in [
        (0, 0, 500, 14, 136, 59),
        (1, 60, 500, 14, 136, 59),
        (2, 120, 0, 0, 0, 2),  # idle with 0.2 A offset
    ]:
        f1 = FrameRecord(
            seq=seq,
            cycle=cycle,
            ts=_ts(offset_s),
            monotonic_ms=offset_s * 1000.0,
            fc=FunctionCode.HOLDING_REGISTERS,
            address=188,
            count=18,
            values=[350, 400] + [0] * 15 + [comp_rps],
            latency_ms=40.0,
        )
        seq += 1
        f2 = FrameRecord(
            seq=seq,
            cycle=cycle,
            ts=_ts(offset_s + 1),
            monotonic_ms=(offset_s + 1) * 1000.0,
            fc=FunctionCode.HOLDING_REGISTERS,
            address=333,
            count=3,
            values=[power_raw, volt, curr_raw],
            latency_ms=35.0,
        )
        seq += 1
        lines.append(f1.model_dump_json())
        lines.append(f2.model_dump_json())

    jsonl_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    summary = integrate_jsonl_replay(jsonl_path, reg_map, PowerCalibration(), max_gap_s=300.0)
    assert summary.sample_count == 3
    assert summary.gap_capped_count == 1
    assert summary.bucket == "raw"
    assert summary.valid_hours == pytest.approx(120.0 / 3600.0)
    assert summary.coverage_pct == pytest.approx(100.0)
    assert summary.avg_inlet_temp_c == pytest.approx(35.0)
    assert summary.avg_outlet_temp_c == pytest.approx(40.0)
    assert summary.avg_poll_latency_ms == pytest.approx(75.0)
    # 1st interval (60s): active->active = 60s; 2nd interval (60s): active->idle = 30s
    assert summary.compressor_run_hours == pytest.approx(90.0 / 3600.0)
    assert summary.totals.total_kwh_vi > 0.0
    assert summary.totals.total_kwh_direct > 0.0


def test_evaluate_instantaneous_power_parity_idle_and_fixed_pump() -> None:
    cal = PowerCalibration(pump_min_w=93.0, pump_var_w=0.0)

    # Active heating sample with fan2 precedence and fixed-speed Speed 3 pump (93 W)
    active = PowerSample(
        ts=_ts(0),
        compressor_actual_speed_rps=52.0,
        motor_power_kw=1.4,
        motor_voltage_v=136.0,
        motor_current_a=5.9,
        dc_fan1_feedback_rpm=0.0,
        dc_fan2_feedback_rpm=450.0,
        pump_output_pct=100.0,
        do6_crank_heater=True,
    )
    power = evaluate_instantaneous_power(active, cal)
    assert isinstance(power, ComponentPower)
    assert power.pump_w == pytest.approx(93.0)
    assert power.crank_heater_w == pytest.approx(cal.crank_heater_w)
    assert power.standby_w == pytest.approx(cal.standby_w)
    assert power.fan_w > cal.fan_idle_w

    # Exact parity with 1-hour constant trapezoidal integration * 1000
    integrator = BasisIntegrator(max_gap_s=3600.0)
    integrator.step(active)
    basis_1h = integrator.step(active.model_copy(update={"ts": _ts(3600)}))
    energy_1h = evaluate_basis_energy(basis_1h, cal)
    assert power.comp_w_vi == pytest.approx(energy_1h.comp_kwh_vi * 1000.0)
    assert power.comp_w_direct == pytest.approx(energy_1h.comp_kwh_direct * 1000.0)
    assert power.fan_w == pytest.approx(energy_1h.fan_kwh * 1000.0)
    assert power.pump_w == pytest.approx(energy_1h.pump_kwh * 1000.0)
    assert power.chassis_heater_w == pytest.approx(energy_1h.chassis_heater_kwh * 1000.0)
    assert power.crank_heater_w == pytest.approx(energy_1h.crank_heater_kwh * 1000.0)
    assert power.backup_heater_w == pytest.approx(energy_1h.backup_heater_kwh * 1000.0)
    assert power.standby_w == pytest.approx(energy_1h.standby_kwh * 1000.0)
    assert power.total_w_vi == pytest.approx(energy_1h.total_kwh_vi * 1000.0)
    assert power.total_w_direct == pytest.approx(energy_1h.total_kwh_direct * 1000.0)

    # Idle sample with 0.2 A current offset is gated to 0 W compressor
    idle = PowerSample(
        ts=_ts(60),
        compressor_actual_speed_rps=0.0,
        motor_power_kw=0.2,
        motor_voltage_v=136.0,
        motor_current_a=0.2,
        pump_output_pct=0.0,
    )
    idle_power = evaluate_instantaneous_power(idle, cal)
    assert idle_power.comp_w_vi == 0.0
    assert idle_power.comp_w_direct == 0.0
    assert idle_power.pump_w == 0.0
    assert idle_power.fan_w == 0.0
    assert idle_power.total_w_vi == pytest.approx(cal.standby_w)
    assert idle_power.total_w_direct == pytest.approx(cal.standby_w)


def test_invert_comp_power_band_kw_roundtrip_and_validation() -> None:
    cal = PowerCalibration(
        inverter_efficiency=0.94,
        motor_pf=0.91,
        inverter_active_overhead_w=30.0,
    )

    with pytest.raises(ValueError, match="0 <= low_kw < high_kw"):
        invert_comp_power_band_kw(-0.1, 1.0, cal, "vi")
    with pytest.raises(ValueError, match="0 <= low_kw < high_kw"):
        invert_comp_power_band_kw(1.2, 1.2, cal, "direct")
    with pytest.raises(ValueError, match="0 <= low_kw < high_kw"):
        invert_comp_power_band_kw(1.5, 1.0, cal, "vi")

    # Clamps below inverter_active_overhead_w (0.03 kW) to 0.0
    assert invert_comp_power_band_kw(0.0, 0.02, cal, "direct") == (0.0, 0.0)
    assert invert_comp_power_band_kw(0.0, 0.02, cal, "vi") == (0.0, 0.0)

    # Round-trip consistency for direct model
    low_dir, high_dir = invert_comp_power_band_kw(0.8, 1.2, cal, "direct")
    for bound_kw, raw_kw in ((0.8, low_dir), (1.2, high_dir)):
        sample = PowerSample(
            ts=_ts(0),
            compressor_actual_speed_rps=40.0,
            motor_voltage_v=200.0,
            motor_power_kw=raw_kw,
        )
        assert evaluate_instantaneous_power(sample, cal).comp_w_direct / 1000.0 == pytest.approx(
            bound_kw
        )

    # Round-trip consistency for vi model (raw = V * I)
    low_va, high_va = invert_comp_power_band_kw(1.2, 1.8, cal, "vi")
    for bound_kw, raw_va in ((1.2, low_va), (1.8, high_va)):
        sample = PowerSample(
            ts=_ts(0),
            compressor_actual_speed_rps=50.0,
            motor_voltage_v=150.0,
            motor_current_a=raw_va / 150.0,
        )
        assert evaluate_instantaneous_power(sample, cal).comp_w_vi / 1000.0 == pytest.approx(
            bound_kw
        )
