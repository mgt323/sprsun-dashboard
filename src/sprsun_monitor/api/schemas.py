"""Pydantic v2 HTTP/JSON response contracts for the Phase 3 FastAPI service."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    field_validator,
)

from sprsun_monitor.config import FoulingBand
from sprsun_monitor.energy.cop import FrostRiskLevel, LiveCopSnapshot
from sprsun_monitor.energy.models import ComponentPower, EnergySummary, PowerCalibration
from sprsun_monitor.energy.state import OperatingState
from sprsun_monitor.registers.schema import DeviceMetadata
from sprsun_monitor.storage.models import (
    AuditEventType,
    CalibrationPatch,
    CommandStatus,
    DiagnosticsBucketRow,
    DiagnosticsSummary,
    EnergyCalendarReport,
    EnergyTemperatureProfile,
    PollDiagnosticRow,
)


class HealthResponse(BaseModel):
    """Health and schema readiness response from `GET /health`."""

    status: Literal["ok", "degraded"]
    db_ok: bool
    schema_ok: bool
    latest_sample_ts: datetime | None = None
    sample_age_s: float | None = None


class RegisterMetadataItem(BaseModel):
    """Frontend-facing register catalog entry derived from `config/registers.yaml`."""

    key: str
    series_key: str | None = None
    name: str
    unit: str | None = None
    group: str
    verified: bool
    notes: str | None = None


class Fc02BitMetadataItem(BaseModel):
    """Ordered FC02 discrete input/output bit definition for raw bitmasks."""

    key: str
    label: str
    address: int
    mask_group: Literal["raw_fc02_0_14_mask", "raw_fc02_178_186_mask"]
    bit_offset: int
    verified: bool


class CopEstimationMetadata(BaseModel):
    """Configured hydraulic COP estimation assumptions exposed to UI clients."""

    is_estimated: Literal[True] = True
    estimated_flow_lpm: float
    glycol_heat_cap_wh_per_l_k: float


class WeatherMetadata(BaseModel):
    """Configured Open-Meteo weather summary exposed to UI clients."""

    model: str
    location_configured: bool
    poll_interval_s: int


class MetadataResponse(BaseModel):
    """Static device, register, FC02 bit, and display metadata from `GET /api/v1/metadata`."""

    device: DeviceMetadata
    display_timezone: str
    fast_interval_s: float
    fouling_bands_kw: list[FoulingBand]
    registers: list[RegisterMetadataItem]
    fc02_bits: list[Fc02BitMetadataItem]
    cop_estimation: CopEstimationMetadata
    weather: WeatherMetadata


class WeatherHourlyItem(BaseModel):
    """One hourly Open-Meteo observation or forecast point with frost-risk tier."""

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
    frost_risk: FrostRiskLevel
    model: str
    fetched_at: datetime | None = None


class CurrentWeatherSnapshot(WeatherHourlyItem):
    """Nearest hourly weather observation (`ts <= now_utc`) with staleness indicator."""

    is_stale: bool


class WeatherResponse(BaseModel):
    """Combined current, historical, and forecast response from `GET /api/v1/weather`."""

    start: datetime
    end: datetime
    tz: str
    current: CurrentWeatherSnapshot | None = None
    history: list[WeatherHourlyItem] = Field(default_factory=list)
    forecast: list[WeatherHourlyItem] = Field(default_factory=list)


class LiveTemperatures(BaseModel):
    """Instantaneous probe temperatures and derived hydraulic deltas (°C / K)."""

    inlet_temp_c: float | None = None
    outlet_temp_c: float | None = None
    outdoor_temp_c: float | None = None
    discharge_gas_temp_c: float | None = None
    suction_gas_temp_c: float | None = None
    hot_water_temp_c: float | None = None
    coil_temp_c: float | None = None
    evaporation_temp_c: float | None = None
    suction_superheat_k: float | None = None
    delta_t_c: float | None = None
    dhw_minus_outlet_c: float | None = None


class LivePressures(BaseModel):
    """Instantaneous refrigerant pressures (bar)."""

    discharge_pressure_bar: float | None = None
    suction_pressure_bar: float | None = None


class LiveActuators(BaseModel):
    """Instantaneous compressor, outdoor fan, and circulation pump states."""

    comp_req_capacity_pct: float | None = None
    comp_act_capacity_pct: float | None = None
    comp_act_speed_rps: float | None = None
    fan_output_pct: float | None = None
    dc_fan1_feedback_rpm: int | None = None
    dc_fan2_feedback_rpm: int | None = None
    fan_rpm: float | None = None
    pump_output_pct: float | None = None


class LiveResponse(BaseModel):
    """Latest operational snapshot from `GET /api/v1/live`."""

    has_data: bool
    ts: datetime | None = None
    sample_age_s: float | None = None
    is_stale: bool
    operating_state: OperatingState | None = None
    dhw_trend_c_per_h: float | None = None
    temperatures: LiveTemperatures | None = None
    pressures: LivePressures | None = None
    actuators: LiveActuators | None = None
    candidates: dict[str, int | float | bool] = Field(default_factory=dict)
    fc02: dict[str, bool | None] = Field(default_factory=dict)
    power_w: ComponentPower | None = None
    selected_model: Literal["vi", "direct"]
    ext_power_w: float | None = None
    latest_diagnostic: PollDiagnosticRow | None = None
    cop: LiveCopSnapshot | None = None
    weather: CurrentWeatherSnapshot | None = None


class SteppedRelaySeries(BaseModel):
    """Raw 0/1 stepped relay waveform for `6h`/`24h` telemetry."""

    values: list[int | None]


class DutyCycleRelaySeries(BaseModel):
    """Downsampled per-bucket relay duty cycle (%) and brief-pulse presence flag."""

    duty_pct: list[float | None]
    any_active: list[bool]


class RelayPayload(BaseModel):
    """Adaptive FC02 relay series payload."""

    mode: Literal["stepped", "duty_cycle"]
    bits: dict[str, SteppedRelaySeries | DutyCycleRelaySeries]


class TelemetrySeriesPayload(BaseModel):
    """Columnar telemetry series aligned 1:1 with `TelemetryResponse.ts`."""

    inlet_temp_c: list[float | None]
    outlet_temp_c: list[float | None]
    outdoor_temp_c: list[float | None]
    hot_water_temp_c: list[float | None]
    coil_temp_c: list[float | None]
    discharge_gas_temp_c: list[float | None]
    suction_gas_temp_c: list[float | None]
    evaporation_temp_c: list[float | None]
    suction_superheat_k: list[float | None]
    delta_t_c: list[float | None]
    dhw_minus_outlet_c: list[float | None]
    discharge_pressure_bar: list[float | None]
    suction_pressure_bar: list[float | None]
    comp_act_speed_rps: list[float | None]
    comp_req_capacity_pct: list[float | None]
    comp_act_capacity_pct: list[float | None]
    fan_rpm: list[float | None]
    pump_output_pct: list[float | None]
    unit_status_candidate: list[int | float | None] | None = None
    drive_temp_candidate: list[float | None] | None = None
    active_target_temp_candidate: list[float | None] | None = None
    power_total_w: list[float | None]
    power_comp_w: list[float | None]
    power_fan_w: list[float | None]
    power_pump_w: list[float | None]
    power_heaters_w: list[float | None]
    power_standby_w: list[float | None]
    ext_power_w: list[float | None]
    operating_state: list[OperatingState] | None = None


class TelemetryResponse(BaseModel):
    """Columnar telemetry time-series response from `GET /api/v1/telemetry`."""

    start: datetime
    end: datetime
    resolution: Literal["raw", "5m", "15m", "1h", "1d"]
    tz: str
    model: Literal["vi", "direct"]
    sample_count: int
    ts: list[datetime]
    gap_capped: list[bool] | None = None
    bucket_sample_counts: list[int] | None = None
    series: TelemetrySeriesPayload
    relays: RelayPayload


class EnergyResponse(EnergySummary):
    """Energy breakdown response extending `EnergySummary` with echoed `tz` and optional aux."""

    tz: str
    dhw_heater_kwh: float | None = None
    dhw_heater_active_hours: float | None = None
    dhw_heater_cycles: int | None = None
    dhw_heater_peak_w: float | None = None
    total_electric_with_heater_kwh: float | None = None


class EnergyTemperatureProfileResponse(EnergyTemperatureProfile):
    """Dual scatter payload from `GET /api/v1/energy/temperature-profile`."""


class EnergyCalendarResponse(EnergyCalendarReport):
    """Calendar month/year energy + outdoor temp rollup from `GET /api/v1/energy/calendar`."""


class FoulingBandSeries(BaseModel):
    """Daily median ΔT series and sample counts for one load band."""

    median_delta_t_c: list[float | None]
    sample_count: list[int]


class FoulingResponse(BaseModel):
    """Seasonal steady-state ΔT fouling trend response from `GET /api/v1/fouling`."""

    start: datetime
    end: datetime
    tz: str
    model: Literal["vi", "direct"]
    min_samples: int
    bands: list[FoulingBand]
    days: list[datetime]
    avg_outdoor_temp_c: list[float | None]
    series: dict[str, FoulingBandSeries]


class DiagnosticsResponse(BaseModel):
    """Poller and Elfin-EW11 link health response from `GET /api/v1/diagnostics`."""

    start: datetime
    end: datetime
    bucket: Literal["15m", "1h", "1d"]
    tz: str
    summary: DiagnosticsSummary
    series: list[DiagnosticsBucketRow]
    recent_errors: list[PollDiagnosticRow]


class EnrichedDiffEntry(BaseModel):
    """Single slow-tier `config_snapshots.diff` entry enriched from `config/registers.yaml`."""

    address_key: str
    fc: int | None = None
    address: int | None = None
    key: str | None = None
    name: str
    unit: str | None = None
    verified: bool = False
    old_raw: int | bool | None = None
    new_raw: int | bool | None = None
    old_decoded: int | float | bool | str | None = None
    new_decoded: int | float | bool | str | None = None


class ConfigSnapshotItem(BaseModel):
    """Single slow-tier configuration snapshot without bulky `blocks` JSONB."""

    ts: datetime
    fingerprint: str
    reason: Literal["startup", "changed", "audit"]
    poll_latency_ms: float
    recovered_retries: int
    diff: list[EnrichedDiffEntry]


class ConfigSnapshotsResponse(BaseModel):
    """Recent `config_snapshots` list from `GET /api/v1/config-snapshots`."""

    items: list[ConfigSnapshotItem]


class CalibrationResponse(PowerCalibration):
    """Read-only active `power_calibration` response from `GET /api/v1/calibration`."""


VerificationStatus = Literal[
    "ab_verified",
    "panel_matched",
    "stride_inferred",
    "telemetry_correlated",
]
ControlMode = Literal["modbus", "readonly_status", "manual_hardware"]


class WritePolicySchema(BaseModel):
    """Serializable view of `RegisterDef.write_policy`."""

    enabled: bool = False
    min_value: float | None = None
    max_value: float | None = None
    step: float | None = None
    allowed_values: list[int] | None = None
    side_effect_note: str | None = None


class SettingParamItem(BaseModel):
    """Single decoded read-only controller configuration parameter."""

    key: str
    name: str
    fc: int
    address: int
    register_count: int = 1
    data_type: str
    raw_value: int | bool | list[int] | None = None
    value: int | float | bool | str | None = None
    unit: str | None = None
    enum_label: str | None = None
    enum_values: dict[int, str] | None = None
    verification_status: VerificationStatus
    control_mode: ControlMode
    write_candidate: bool
    write_policy: WritePolicySchema | None = None
    screen: str | None = None
    notes: str | None = None


class EcoCurvePoint(BaseModel):
    """One ambient-temp / target-temp pair on an Eco weather curve (U11-U13)."""

    index: int
    x_param: SettingParamItem
    y_param: SettingParamItem
    x_c: float | None = None
    y_c: float | None = None


class LiveCurveOperatingPoint(BaseModel):
    """Latest controller operating point projected onto the U12 heating curve."""

    ts: datetime | None = None
    outdoor_temp_c: float | None = None
    inlet_temp_c: float | None = None
    active_target_temp_c: float | None = None


class CurvesSetpointsSection(BaseModel):
    """Base setpoints, Eco curves (U11-U13), and live calculated target (FC03@488)."""

    params: list[SettingParamItem] = Field(default_factory=list)
    cool: list[EcoCurvePoint] = Field(default_factory=list)
    heat: list[EcoCurvePoint] = Field(default_factory=list)
    hot_water: list[EcoCurvePoint] = Field(default_factory=list)
    active_target_temp_c: float | None = None
    live_operating_point: LiveCurveOperatingPoint = Field(
        default_factory=LiveCurveOperatingPoint
    )


class ControllerRtcPayload(BaseModel):
    """Carel C101 RTC buffer readout (refreshes on UI/clock events; read-only)."""

    year: int | None = None
    month: int | None = None
    day: int | None = None
    hour: int | None = None
    minute: int | None = None
    weekday: int | None = None
    formatted: str | None = None
    note: str
    params: list[SettingParamItem] = Field(default_factory=list)


class TimerDaySchedule(BaseModel):
    """One day of a weekly Carel ON/OFF timer (TIMER1 or TIMER2)."""

    day: Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    on_hour: int | None = None
    on_min: int | None = None
    off_hour: int | None = None
    off_min: int | None = None
    on_time: str | None = None
    off_time: str | None = None
    is_active: bool = False
    verification_status: VerificationStatus
    on_hour_addr: int
    off_hour_addr: int
    on_hour_param: SettingParamItem | None = None
    on_min_param: SettingParamItem | None = None
    off_hour_param: SettingParamItem | None = None
    off_min_param: SettingParamItem | None = None


class TimezoneSetpointItem(BaseModel):
    """Timezone 1-4 setpoint offset block (C105-C108)."""

    index: int
    screen: str
    cooling_temp: SettingParamItem
    heating_temp: SettingParamItem
    tank_temp: SettingParamItem


class ClockScheduleSection(BaseModel):
    """Controller RTC buffer, schedule enables, TIMER1/TIMER2 matrices, and Timezones."""

    rtc: ControllerRtcPayload
    enables: list[SettingParamItem] = Field(default_factory=list)
    timer1: list[TimerDaySchedule] = Field(default_factory=list)
    timer2: list[TimerDaySchedule] = Field(default_factory=list)
    timezones: list[TimezoneSetpointItem] = Field(default_factory=list)


class ManualHardwareSetting(BaseModel):
    """Boiler-room / hydraulic setting not exposed over Carel Modbus."""

    key: str
    name: str
    value: float | str
    unit: str | None = None
    control_mode: Literal["manual_hardware"] = "manual_hardware"
    notes: str | None = None


class SettingsGroups(BaseModel):
    """Six machine-neutral configuration groups ready for Phases 4c and 5."""

    power_mode: list[SettingParamItem] = Field(default_factory=list)
    curves_setpoints: CurvesSetpointsSection
    hysteresis_pid: list[SettingParamItem] = Field(default_factory=list)
    pump_hydraulics: list[SettingParamItem] = Field(default_factory=list)
    defrost_heaters: list[SettingParamItem] = Field(default_factory=list)
    clock_schedule: ClockScheduleSection


class SettingsResponse(BaseModel):
    """Read-only Carel configuration snapshot from `GET /api/v1/settings`."""

    has_snapshot: bool
    snapshot_ts: datetime | None = None
    reason: Literal["startup", "changed", "audit"] | None = None
    firmware_version: str | None = None
    is_partial_legacy: bool
    missing_blocks: list[str] = Field(default_factory=list)
    groups: SettingsGroups
    manual_hardware: list[ManualHardwareSetting] = Field(default_factory=list)


# =========================================================================
# Phase 4b Control & Calibration Contracts
# =========================================================================


class AllowlistItem(BaseModel):
    """Writable register metadata exposed by `GET /api/v1/control/status`."""

    register_key: str
    name: str
    fc: int
    address: int
    write_fc: Literal[5, 6]
    data_type: str
    unit: str | None = None
    scale: float
    offset: float
    enum_values: dict[int, str] | None = None
    write_policy: WritePolicySchema


class ControlStatusResponse(BaseModel):
    """Kill-switch, poller health, budgets, and allowlist from `GET /api/v1/control/status`."""

    control_enabled: bool
    poller_alive: bool
    latest_fast_age_s: float | None = None
    pending_count: int
    writes_last_hour: int
    max_writes_per_hour: int
    dry_runs_last_hour: int
    max_dry_runs_per_hour: int
    allowlist: list[AllowlistItem] = Field(default_factory=list)


def _reject_non_finite_value(value: bool | int | float) -> bool | int | float:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("value must be finite")
    return value


class ControlPreviewRequest(BaseModel):
    """Stateless preview request sent to `POST /api/v1/control/preview`."""

    register_key: str
    value: StrictBool | StrictInt | StrictFloat
    dry_run: bool = False

    @field_validator("value")
    @classmethod
    def _validate_finite(cls, value: bool | int | float) -> bool | int | float:
        return _reject_non_finite_value(value)


class ControlPreviewResponse(BaseModel):
    """Impact preview returned by `POST /api/v1/control/preview`."""

    register_key: str
    name: str
    fc: int
    address: int
    write_fc: Literal[5, 6]
    unit: str | None = None
    current_raw: bool | int
    current_value: bool | int | float | str | None = None
    target_raw: bool | int
    target_value: bool | int | float
    is_noop: bool
    dry_run: bool
    control_enabled: bool
    can_execute: bool
    expected_current_raw: bool | int
    snapshot_ts: datetime
    snapshot_age_s: float
    slow_poll_age_s: float | None = None
    warnings: list[str] = Field(default_factory=list)


class ControlCommandCreateRequest(BaseModel):
    """Explicitly confirmed write enqueue request sent to `POST /api/v1/control/commands`."""

    register_key: str
    value: StrictBool | StrictInt | StrictFloat
    expected_current_raw: StrictBool | StrictInt
    confirm: Literal[True]
    dry_run: bool = False
    ttl_s: int | None = Field(default=None, ge=10, le=300)
    source: str = Field(default="api", min_length=1, max_length=32)
    reason: str | None = Field(default=None, max_length=500)

    @field_validator("value")
    @classmethod
    def _validate_finite(cls, value: bool | int | float) -> bool | int | float:
        return _reject_non_finite_value(value)


class ControlCommandItem(BaseModel):
    """API representation of one `control_commands` row."""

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
    dry_run: bool
    source: str
    reason: str | None = None
    status: CommandStatus
    error_code: int | None = None
    error_message: str | None = None
    write_latency_ms: float | None = None
    verify_latency_ms: float | None = None


class ControlAuditItem(BaseModel):
    """API representation of one `control_audit_log` row."""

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


class ControlCommandDetailResponse(BaseModel):
    """Command record and ordered audit timeline from `GET /api/v1/control/commands/{id}`."""

    command: ControlCommandItem
    events: list[ControlAuditItem] = Field(default_factory=list)


class ControlCommandsListResponse(BaseModel):
    """List wrapper from `GET /api/v1/control/commands`."""

    items: list[ControlCommandItem] = Field(default_factory=list)


class ControlAuditListResponse(BaseModel):
    """List wrapper from `GET /api/v1/control/audit`."""

    items: list[ControlAuditItem] = Field(default_factory=list)


class CalibrationUpdateRequest(BaseModel):
    """Explicitly confirmed CAS update sent to `PUT /api/v1/calibration`."""

    patch: CalibrationPatch
    expected_updated_at: AwareDatetime
    confirm: Literal[True]


# =========================================================================
# Phase 4e Read-Only Auxiliary Device Contracts
# =========================================================================


class AuxPollDiagnosticItem(BaseModel):
    """Latest poll diagnostic entry for one auxiliary LAN device."""

    ts: datetime
    ok: bool
    latency_ms: float | None = None
    error_message: str | None = None


class AuxLiveDeviceItem(BaseModel):
    """Latest reading, freshness, and diagnostic for one configured auxiliary device."""

    device_key: str
    name: str
    role: str
    has_data: bool = False
    ts: datetime | None = None
    age_s: float | None = None
    stale: bool = True
    temp_c: float | None = None
    setpoint_c: float | None = None
    humidity_pct: float | None = None
    power_w: float | None = None
    voltage_v: float | None = None
    current_ma: float | None = None
    switch_on: bool | None = None
    is_heating: bool | None = None
    heating_threshold_w: float | None = None
    active_power_min_w: float | None = None
    last_diagnostic: AuxPollDiagnosticItem | None = None


class AuxLiveResponse(BaseModel):
    """Read-only live auxiliary device snapshot from `GET /api/v1/aux/live`."""

    has_data: bool
    devices: list[AuxLiveDeviceItem] = Field(default_factory=list)


class AuxHistoryPointItem(BaseModel):
    """One raw or time-bucketed point from `GET /api/v1/aux/history`."""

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


class AuxHistoryResponse(BaseModel):
    """Time-bucketed auxiliary history from `GET /api/v1/aux/history`."""

    start: datetime
    end: datetime
    tz: str
    bucket_minutes: int
    device_key: str | None = None
    role: str | None = None
    points: list[AuxHistoryPointItem] = Field(default_factory=list)
