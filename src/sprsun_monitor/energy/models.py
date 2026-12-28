"""Domain models for the virtual power model and trapezoidal basis integrals."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class PowerSample(BaseModel):
    """Instantaneous telemetry sample consumed by `BasisIntegrator`."""

    ts: datetime
    compressor_actual_speed_rps: float | None = None
    motor_power_kw: float | None = None
    motor_voltage_v: float | None = None
    motor_current_a: float | None = None
    dc_fan1_feedback_rpm: float | None = None
    dc_fan2_feedback_rpm: float | None = None
    fan_output_pct: float | None = None
    pump_output_pct: float | None = None
    do4_pump_candidate: bool | None = None
    do5_chassis_heater_candidate: bool | None = None
    do6_crank_heater: bool | None = None
    do9_backup_heater: bool | None = None


class BasisIntegrals(BaseModel):
    """Pre-integrated linear interval basis terms persisted on `telemetry_fast`."""

    interval_s: float | None = None
    gap_capped: bool = False
    valid_hours: float = 0.0
    compressor_run_hours: float = 0.0
    motor_kwh_raw: float = 0.0
    motor_vi_kvah: float = 0.0
    fan_on_hours: float = 0.0
    fan_cubic_hours: float = 0.0
    pump_on_hours: float = 0.0
    pump_cubic_hours: float = 0.0
    chassis_heater_hours: float = 0.0
    crank_heater_hours: float = 0.0
    backup_heater_hours: float = 0.0


class PowerCalibration(BaseModel):
    """Retroactively tunable virtual power model constants."""

    name: str = "default"
    inverter_efficiency: float = Field(default=0.95, gt=0.0, le=1.0)
    motor_pf: float = Field(default=0.92, gt=0.0, le=1.0)
    inverter_active_overhead_w: float = Field(default=25.0, ge=0.0)
    fan_idle_w: float = Field(default=5.0, ge=0.0)
    fan_max_w: float = Field(default=120.0, ge=0.0)
    fan_ref_rpm: float = Field(default=800.0, gt=0.0)
    pump_min_w: float = Field(default=15.0, ge=0.0)
    pump_var_w: float = Field(default=60.0, ge=0.0)
    chassis_heater_w: float = Field(default=0.0, ge=0.0)
    crank_heater_w: float = Field(default=40.0, ge=0.0)
    backup_heater_w: float = Field(default=3000.0, ge=0.0)
    standby_w: float = Field(default=18.0, ge=0.0)
    default_comp_model: Literal["vi", "direct"] = "vi"
    estimated_flow_lpm: float = Field(default=16.5, gt=0.0, le=200.0)
    glycol_heat_cap_wh_per_l_k: float = Field(default=1.07, gt=0.5, le=1.5)
    updated_at: datetime | None = None
    notes: str | None = None


class ComponentPower(BaseModel):
    """Evaluated instantaneous electrical power breakdown (Watts)."""

    comp_w_vi: float
    comp_w_direct: float
    fan_w: float
    pump_w: float
    chassis_heater_w: float
    crank_heater_w: float
    backup_heater_w: float
    standby_w: float
    total_w_vi: float
    total_w_direct: float


class ComponentEnergy(BaseModel):
    """Evaluated electrical energy breakdown (kWh) over an interval or window."""

    comp_kwh_vi: float
    comp_kwh_direct: float
    fan_kwh: float
    pump_kwh: float
    chassis_heater_kwh: float
    crank_heater_kwh: float
    backup_heater_kwh: float
    standby_kwh: float
    total_kwh_vi: float
    total_kwh_direct: float


class EnergyBucket(BaseModel):
    """Time-bucketed energy and operating summary."""

    bucket_start: datetime
    bucket_end: datetime
    energy: ComponentEnergy
    valid_hours: float
    coverage_pct: float
    sample_count: int
    gap_capped_count: int
    compressor_run_hours: float
    avg_inlet_temp_c: float | None = None
    avg_outlet_temp_c: float | None = None
    avg_outdoor_temp_c: float | None = None
    avg_hot_water_temp_c: float | None = None
    avg_comp_speed_rps: float | None = None
    avg_poll_latency_ms: float | None = None
    est_thermal_kwh_net: float | None = None
    est_thermal_kwh_heating_only: float | None = None
    est_scop: float | None = None
    avg_cop_carnot: float | None = None


class EnergySummary(BaseModel):
    """Top-level energy evaluation result for DB queries and JSONL replays."""

    start: datetime
    end: datetime
    model: Literal["vi", "direct"]
    bucket: Literal["raw", "15m", "1h", "1d"]
    totals: ComponentEnergy
    valid_hours: float
    coverage_pct: float
    sample_count: int
    gap_capped_count: int
    compressor_run_hours: float
    avg_inlet_temp_c: float | None = None
    avg_outlet_temp_c: float | None = None
    avg_outdoor_temp_c: float | None = None
    avg_hot_water_temp_c: float | None = None
    avg_comp_speed_rps: float | None = None
    avg_poll_latency_ms: float | None = None
    est_thermal_kwh_net: float | None = None
    est_thermal_kwh_heating_only: float | None = None
    est_scop: float | None = None
    avg_cop_carnot: float | None = None
    buckets: list[EnergyBucket] = Field(default_factory=list)
