"""Shared storage row contracts and exceptions."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class StorageUnavailableError(RuntimeError):
    """Raised when the backing database is unreachable or disconnects transiently."""


class TelemetryFastRow(BaseModel):
    """One persisted fast-tier row matching `telemetry_fast`."""

    ts: datetime

    # Verified numeric telemetry (DOUBLE PRECISION)
    inlet_temp_c: float | None = None
    outlet_temp_c: float | None = None
    outdoor_temp_c: float | None = None
    discharge_gas_temp_c: float | None = None
    suction_gas_temp_c: float | None = None
    hot_water_temp_c: float | None = None
    coil_temp_c: float | None = None
    evaporation_temp_c: float | None = None
    suction_superheat_k: float | None = None
    discharge_pressure_bar: float | None = None
    suction_pressure_bar: float | None = None
    fan_output_pct: float | None = None
    pump_output_pct: float | None = None
    comp_req_capacity_pct: float | None = None
    comp_act_capacity_pct: float | None = None
    comp_act_speed_rps: float | None = None
    motor_power_kw: float | None = None
    motor_current_a: float | None = None

    # Verified integer telemetry (INTEGER)
    dc_fan1_output_rpm: int | None = None
    dc_fan1_feedback_rpm: int | None = None
    dc_fan2_output_rpm: int | None = None
    dc_fan2_feedback_rpm: int | None = None
    motor_voltage_v: int | None = None

    # Verified boolean discrete outputs (BOOLEAN)
    do2_fan_low_speed: bool | None = None
    do6_crank_heater: bool | None = None

    # Raw & unverified capture
    candidates: dict[str, int | float | bool] = Field(default_factory=dict)
    raw_fc02_0_14_mask: int | None = None
    raw_fc02_178_186_mask: int | None = None

    # Reserved future physical DIN energy meter hooks
    ext_power_w: float | None = None
    ext_energy_kwh: float | None = None

    # Pre-integrated trapezoidal basis columns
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

    # Per-cycle link diagnostics
    poll_latency_ms: float
    recovered_retries: int = 0
    error_count: int = 0


class PollDiagnosticRow(BaseModel):
    """Per-cycle health record matching `poll_diagnostics`."""

    ts: datetime
    tier: Literal["fast", "slow"]
    ok: bool
    poll_latency_ms: float
    batches_count: int
    recovered_retries: int = 0
    error_count: int = 0
    errors: dict[str, str] = Field(default_factory=dict)


class ConfigSnapshotRow(BaseModel):
    """Slow-tier configuration snapshot matching `config_snapshots`."""

    ts: datetime
    fingerprint: str
    reason: Literal["startup", "changed", "audit"]
    blocks: dict[str, list[int] | list[bool]]
    diff: dict[str, dict[str, int | bool]] = Field(default_factory=dict)
    poll_latency_ms: float
    recovered_retries: int = 0


class MigrationRecord(BaseModel):
    """Status entry for a numbered SQL migration file."""

    version: str
    checksum: str
    applied: bool
    applied_at: datetime | None = None
