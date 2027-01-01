"""Shared storage row contracts and exceptions."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from sprsun_monitor.energy.models import BasisIntegrals, PowerCalibration

# Canonical mapping from RegisterDef.key (config/registers.yaml) to TelemetryFastRow columns.
VERIFIED_FLOAT_FIELDS: dict[str, str] = {
    "inlet_temp": "inlet_temp_c",
    "outlet_temp": "outlet_temp_c",
    "outdoor_temp": "outdoor_temp_c",
    "discharge_gas_temp": "discharge_gas_temp_c",
    "suction_gas_temp": "suction_gas_temp_c",
    "hot_water_temp": "hot_water_temp_c",
    "coil_temp": "coil_temp_c",
    "evaporation_temp": "evaporation_temp_c",
    "suction_superheat": "suction_superheat_k",
    "discharge_pressure": "discharge_pressure_bar",
    "suction_pressure": "suction_pressure_bar",
    "fan_output_pct": "fan_output_pct",
    "pump_output_pct": "pump_output_pct",
    "compressor_required_capacity_pct": "comp_req_capacity_pct",
    "compressor_actual_capacity_pct": "comp_act_capacity_pct",
    "compressor_actual_speed_rps": "comp_act_speed_rps",
    "motor_power_kw": "motor_power_kw",
    "motor_current_a": "motor_current_a",
}

VERIFIED_INT_FIELDS: dict[str, str] = {
    "dc_fan1_output_rpm": "dc_fan1_output_rpm",
    "dc_fan1_feedback_rpm": "dc_fan1_feedback_rpm",
    "dc_fan2_output_rpm": "dc_fan2_output_rpm",
    "dc_fan2_feedback_rpm": "dc_fan2_feedback_rpm",
    "motor_voltage_v": "motor_voltage_v",
}

VERIFIED_BOOL_FIELDS: dict[str, str] = {
    "do2_fan_low_speed": "do2_fan_low_speed",
    "do6_crank_heater": "do6_crank_heater",
}


class StorageUnavailableError(RuntimeError):
    """Raised when the backing database is unreachable or disconnects transiently."""


class StorageTimeoutError(StorageUnavailableError):
    """Raised when a PostgreSQL statement is canceled due to statement_timeout."""


class ControlSchemaNotReadyError(StorageUnavailableError):
    """Raised when Phase 4b migration 003 tables/columns are not yet applied."""


class ControlQueueConflictError(RuntimeError):
    """Raised on active-register uniqueness collision or invalid cancel state transition."""


class ControlStaleStateError(RuntimeError):
    """Raised on snapshot or calibration compare-and-swap mismatch."""


class ControlRateLimitError(RuntimeError):
    """Raised when rolling 1-hour live or dry-run control budget is exhausted."""


class CalibrationNotFoundError(RuntimeError):
    """Raised when no active `power_calibration` row exists for update."""


CommandStatus = Literal[
    "queued",
    "executing",
    "succeeded",
    "dry_run_ok",
    "skipped_noop",
    "cancelled",
    "expired",
    "rejected_disabled",
    "rejected_rate_limit",
    "failed_stale_state",
    "failed_validation",
    "failed_modbus",
    "failed_verify_mismatch",
    "failed_ambiguous",
    "failed_interrupted",
]

AuditEventType = Literal[
    "enqueued",
    "claimed",
    "succeeded",
    "dry_run_ok",
    "skipped_noop",
    "cancelled",
    "expired",
    "rejected_disabled",
    "rejected_rate_limit",
    "failed_stale_state",
    "failed_validation",
    "failed_modbus",
    "failed_verify_mismatch",
    "failed_ambiguous",
    "failed_interrupted",
]

_CALIBRATION_NOT_NULL_FIELDS: frozenset[str] = frozenset(
    {
        "inverter_efficiency",
        "motor_pf",
        "inverter_active_overhead_w",
        "fan_idle_w",
        "fan_max_w",
        "fan_ref_rpm",
        "pump_min_w",
        "pump_var_w",
        "chassis_heater_w",
        "crank_heater_w",
        "backup_heater_w",
        "standby_w",
        "default_comp_model",
        "estimated_flow_lpm",
        "glycol_heat_cap_wh_per_l_k",
    }
)


class CalibrationPatch(BaseModel):
    """Validated partial update for the 16 editable `power_calibration` columns."""

    model_config = ConfigDict(extra="forbid")

    inverter_efficiency: float | None = Field(default=None, gt=0.0, le=1.0)
    motor_pf: float | None = Field(default=None, gt=0.0, le=1.0)
    inverter_active_overhead_w: float | None = Field(default=None, ge=0.0)
    fan_idle_w: float | None = Field(default=None, ge=0.0)
    fan_max_w: float | None = Field(default=None, ge=0.0)
    fan_ref_rpm: float | None = Field(default=None, gt=0.0)
    pump_min_w: float | None = Field(default=None, ge=0.0)
    pump_var_w: float | None = Field(default=None, ge=0.0)
    chassis_heater_w: float | None = Field(default=None, ge=0.0)
    crank_heater_w: float | None = Field(default=None, ge=0.0)
    backup_heater_w: float | None = Field(default=None, ge=0.0)
    standby_w: float | None = Field(default=None, ge=0.0)
    default_comp_model: Literal["vi", "direct"] | None = None
    estimated_flow_lpm: float | None = Field(default=None, gt=0.0, le=200.0)
    glycol_heat_cap_wh_per_l_k: float | None = Field(default=None, gt=0.5, le=1.5)
    notes: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def _validate_patch_fields(self) -> CalibrationPatch:
        if not self.model_fields_set:
            raise ValueError("Calibration patch must include at least one field")
        for field_name in self.model_fields_set:
            val = getattr(self, field_name)
            if field_name in _CALIBRATION_NOT_NULL_FIELDS and val is None:
                raise ValueError(f"Calibration field {field_name!r} cannot be null")
            if isinstance(val, float) and not math.isfinite(val):
                raise ValueError(f"Calibration field {field_name!r} must be finite")
        return self


class ControlCommandRow(BaseModel):
    """Persisted row matching `control_commands`."""

    id: int
    created_at: datetime
    expires_at: datetime
    claimed_at: datetime | None = None
    completed_at: datetime | None = None
    register_key: str
    fc: int
    address: int
    write_fc: int
    target_value: bool | int | float
    target_raw: bool | int
    expected_current_raw: bool | int
    pre_read_raw: bool | int | None = None
    post_read_raw: bool | int | None = None
    dry_run: bool = False
    source: str = "api"
    reason: str | None = None
    status: CommandStatus
    error_code: int | None = None
    error_message: str | None = None
    write_latency_ms: float | None = None
    verify_latency_ms: float | None = None


class ControlAuditRow(BaseModel):
    """Persisted row matching `control_audit_log`."""

    id: int
    ts: datetime
    command_id: int
    event_type: AuditEventType
    register_key: str
    fc: int
    address: int
    dry_run: bool
    source: str
    before_raw: bool | int | None = None
    target_raw: bool | int | None = None
    after_raw: bool | int | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class ControlQueueSummary(BaseModel):
    """Consolidated queue and poller liveness summary for `/api/v1/control/status` & `/preview`."""

    latest_fast_diag: PollDiagnosticRow | None = None
    latest_slow_ok_diag: PollDiagnosticRow | None = None
    pending_count: int = 0
    writes_last_hour: int = 0
    dry_runs_last_hour: int = 0
    active_live_registers: list[str] = Field(default_factory=list)
    active_dry_run_registers: list[str] = Field(default_factory=list)


class PendingCommandCompletion(BaseModel):
    """1-slot retry buffer held by `TwoTierPoller` when `complete_command()` hits DB outage."""

    command_id: int
    status: CommandStatus
    completed_at: datetime
    pre_read_raw: bool | int | None = None
    post_read_raw: bool | int | None = None
    error_code: int | None = None
    error_message: str | None = None
    write_latency_ms: float | None = None
    verify_latency_ms: float | None = None
    details: dict[str, Any] = Field(default_factory=dict)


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
    blocks: dict[str, list[int] | list[bool]] = Field(default_factory=dict)
    diff: dict[str, dict[str, int | bool]] = Field(default_factory=dict)
    poll_latency_ms: float
    recovered_retries: int = 0


class MigrationRecord(BaseModel):
    """Status entry for a numbered SQL migration file."""

    version: str
    checksum: str
    applied: bool
    applied_at: datetime | None = None


class RelayBitStats(BaseModel):
    """Bucketed FC02 discrete bit duty-cycle statistics."""

    duty_pct: float | None = None
    any_active: bool = False


class TelemetryBucketRow(BaseModel):
    """Downsampled telemetry bucket with averaged probes, summed basis, and FC02 duty cycles."""

    bucket_start: datetime
    bucket_end: datetime
    inlet_temp_c: float | None = None
    outlet_temp_c: float | None = None
    outdoor_temp_c: float | None = None
    hot_water_temp_c: float | None = None
    coil_temp_c: float | None = None
    discharge_gas_temp_c: float | None = None
    suction_gas_temp_c: float | None = None
    evaporation_temp_c: float | None = None
    suction_superheat_k: float | None = None
    discharge_pressure_bar: float | None = None
    suction_pressure_bar: float | None = None
    comp_act_speed_rps: float | None = None
    comp_req_capacity_pct: float | None = None
    comp_act_capacity_pct: float | None = None
    fan_rpm: float | None = None
    pump_output_pct: float | None = None
    ext_power_w: float | None = None
    basis: BasisIntegrals
    sample_count: int
    gap_capped_count: int
    fc02_bits: dict[int, RelayBitStats] = Field(default_factory=dict)


class FoulingBandStat(BaseModel):
    """Daily steady-state ΔT statistics for one compressor load band."""

    median_delta_t_c: float | None = None
    sample_count: int


class FoulingDayRow(BaseModel):
    """Daily steady-state plate heat exchanger fouling summary."""

    day_start: datetime
    avg_outdoor_temp_c: float | None = None
    bands: dict[str, FoulingBandStat] = Field(default_factory=dict)


class DiagnosticsTierSummary(BaseModel):
    """Aggregated link health summary for one poller tier."""

    total_cycles: int = 0
    ok_cycles: int = 0
    ok_rate_pct: float | None = None
    p50_latency_ms: float | None = None
    p95_latency_ms: float | None = None
    max_latency_ms: float | None = None
    total_recovered_retries: int = 0
    total_errors: int = 0


class DiagnosticsSummary(BaseModel):
    """Combined fast and slow poller tier health summaries."""

    fast: DiagnosticsTierSummary = Field(default_factory=DiagnosticsTierSummary)
    slow: DiagnosticsTierSummary = Field(default_factory=DiagnosticsTierSummary)


class DiagnosticsBucketRow(BaseModel):
    """Time-bucketed fast-tier poller/EW11 link metrics."""

    bucket_start: datetime
    bucket_end: datetime
    fast_cycles: int
    fast_failed: int
    avg_latency_ms: float | None = None
    max_latency_ms: float | None = None
    recovered_retries: int
    error_count: int


class DiagnosticsReport(BaseModel):
    """Complete poller/EW11 diagnostics response payload from storage."""

    start: datetime
    end: datetime
    bucket: Literal["15m", "1h", "1d"]
    summary: DiagnosticsSummary
    series: list[DiagnosticsBucketRow] = Field(default_factory=list)
    recent_errors: list[PollDiagnosticRow] = Field(default_factory=list)


class ActivePowerBucketPoint(BaseModel):
    """Clean active-heating power bucket versus outdoor B3 and return B1."""

    bucket_start: datetime
    clean_outdoor_temp_c: float
    avg_inlet_temp_c: float | None = None
    avg_comp_speed_rps: float | None = None
    avg_total_kw: float
    avg_comp_kw: float
    sample_count: int


class DailySignaturePoint(BaseModel):
    """Local-day energy total versus clean daily average outdoor temperature."""

    day_start: datetime
    coverage_pct: float
    is_complete: bool
    clean_outdoor_temp_c: float | None = None
    total_kwh: float
    comp_kwh: float
    comp_run_hours: float
    defrost_count: int
    defrost_minutes: float
    weather_temp_c: float | None = None
    weather_rh_pct: float | None = None
    weather_solar_wm2: float | None = None
    outdoor_temp_source: Literal["open_meteo", "b3_clean"] = "b3_clean"
    est_thermal_kwh_net: float | None = None
    est_thermal_kwh_heating_only: float | None = None
    est_scop: float | None = None
    avg_cop_carnot: float | None = None


class WeatherHourlyRow(BaseModel):
    """One hourly Open-Meteo row matching `weather_hourly`."""

    ts: datetime
    temperature_2m: float | None = None
    relative_humidity_2m: float | None = None
    dew_point_2m: float | None = None
    cloud_cover: float | None = None
    wind_speed_10m: float | None = None
    precipitation: float | None = None
    weather_code: int | None = None
    shortwave_radiation: float | None = None
    direct_radiation: float | None = None
    diffuse_radiation: float | None = None
    surface_pressure: float | None = None
    model: str
    fetched_at: datetime | None = None


class WeatherQueryResult(BaseModel):
    """Combined current, historical, and forecast weather rows from one DB checkout."""

    current: WeatherHourlyRow | None = None
    history: list[WeatherHourlyRow] = Field(default_factory=list)
    forecast: list[WeatherHourlyRow] = Field(default_factory=list)


class LiveSnapshotData(BaseModel):
    """Consolidated live-endpoint payload fetched on a single pool checkout."""

    calibration: PowerCalibration
    latest_telemetry: TelemetryFastRow | None = None
    dhw_trend_samples: list[tuple[datetime, float | None, bool]] = Field(default_factory=list)
    latest_diagnostic: PollDiagnosticRow | None = None
    current_weather: WeatherHourlyRow | None = None


class SettingsSnapshotData(BaseModel):
    """Consolidated read-only settings snapshot + live curve operating point."""

    snapshot: ConfigSnapshotRow | None = None
    calibration: PowerCalibration = Field(default_factory=PowerCalibration)
    latest_telemetry_ts: datetime | None = None
    outdoor_temp_c: float | None = None
    inlet_temp_c: float | None = None
    active_target_temp_c: float | None = None


class EnergyTemperatureProfile(BaseModel):
    """Dual dataset backing Active Power and Daily Energy Signature scatter plots."""

    start: datetime
    end: datetime
    daily_start: datetime
    daily_end: datetime
    tz: str
    model: Literal["vi", "direct"]
    bucket_size: Literal["15m", "1h"]
    active_power: list[ActivePowerBucketPoint] = Field(default_factory=list)
    daily_signature: list[DailySignaturePoint] = Field(default_factory=list)


class EnergyCalendarBucket(BaseModel):
    """Single day (month mode) or month (year mode) total energy and outdoor temp."""

    index: int
    period_start: datetime
    total_kwh: float | None = None
    avg_outdoor_temp_c: float | None = None
    outdoor_temp_source: Literal["open_meteo", "b3_clean"] | None = None
    coverage_pct: float = 0.0
    valid_hours: float = 0.0
    sample_count: int = 0


class EnergyCalendarReport(BaseModel):
    """Calendar month/year rollup backing the Energy & Outdoor Temp combo chart."""

    mode: Literal["month", "year"]
    year: int
    month: int | None = None
    tz: str
    model: Literal["vi", "direct"]
    available_years: list[int] = Field(default_factory=list)
    total_kwh: float = 0.0
    avg_outdoor_temp_c: float | None = None
    buckets: list[EnergyCalendarBucket] = Field(default_factory=list)


# =========================================================================
# Phase 4e Auxiliary LAN Device Contracts
# =========================================================================


class AuxDeviceReadingRow(BaseModel):
    """One persisted row matching `aux_device_readings`."""

    ts: datetime
    device_key: str
    role: str
    temp_c: float | None = None
    setpoint_c: float | None = None
    humidity_pct: float | None = None
    power_w: float | None = None
    voltage_v: float | None = None
    current_ma: float | None = None
    switch_on: bool | None = None
    is_heating: bool | None = None
    raw_dps: dict[str, Any] = Field(default_factory=dict)


class AuxPollDiagnosticRow(BaseModel):
    """One persisted row matching `aux_poll_diagnostics`."""

    ts: datetime
    device_key: str
    ok: bool
    latency_ms: float | None = None
    error_message: str | None = None


class AuxDeviceLiveState(BaseModel):
    """Latest reading paired with latest poll diagnostic for one auxiliary device."""

    device_key: str
    latest_reading: AuxDeviceReadingRow | None = None
    last_diagnostic: AuxPollDiagnosticRow | None = None


class AuxHistoryBucketRow(BaseModel):
    """Time-bucketed or raw auxiliary reading point for chart overlays."""

    ts: datetime
    device_key: str
    role: str
    indoor_temp_c: float | None = None
    setpoint_c: float | None = None
    humidity_pct: float | None = None
    power_w: float | None = None
    voltage_v: float | None = None
    current_ma: float | None = None
    is_heating: bool | None = None
    sample_count: int = 1


class DhwHeaterEnergyStats(BaseModel):
    """Trapezoidal energy accounting for the independent DHW immersion heater plug."""

    dhw_heater_kwh: float | None = None
    dhw_heater_active_hours: float | None = None
    dhw_heater_cycles: int | None = None
    dhw_heater_peak_w: float | None = None
    sample_count: int = 0
