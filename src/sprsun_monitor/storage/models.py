"""Shared storage row contracts and exceptions."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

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
