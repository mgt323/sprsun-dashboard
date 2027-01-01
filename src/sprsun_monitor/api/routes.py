"""Strictly read-only GET HTTP/JSON route handlers for Phase 3."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from sprsun_monitor.api.metadata import (
    build_fc02_bits_metadata,
    build_metadata_response,
    enrich_config_diff,
)
from sprsun_monitor.api.schemas import (
    AuxHistoryPointItem,
    AuxHistoryResponse,
    AuxLiveDeviceItem,
    AuxLiveResponse,
    AuxPollDiagnosticItem,
    CalibrationResponse,
    ConfigSnapshotItem,
    ConfigSnapshotsResponse,
    CurrentWeatherSnapshot,
    DiagnosticsResponse,
    DutyCycleRelaySeries,
    EnergyCalendarResponse,
    EnergyResponse,
    EnergyTemperatureProfileResponse,
    FoulingBandSeries,
    FoulingResponse,
    HealthResponse,
    LiveActuators,
    LivePressures,
    LiveResponse,
    LiveTemperatures,
    MetadataResponse,
    RelayPayload,
    SettingsResponse,
    SteppedRelaySeries,
    TelemetryResponse,
    TelemetrySeriesPayload,
    WeatherHourlyItem,
    WeatherResponse,
)
from sprsun_monitor.api.settings import build_settings_response
from sprsun_monitor.config import (
    ApiConfig,
    AuxConfig,
    AuxDevicesConfig,
    WeatherConfig,
    validate_iana_timezone,
)
from sprsun_monitor.energy.cop import classify_frost_risk, evaluate_live_cop
from sprsun_monitor.energy.integrator import (
    evaluate_basis_energy,
    evaluate_instantaneous_power,
    invert_comp_power_band_kw,
    resolve_fan_rpm,
)
from sprsun_monitor.energy.state import (
    OperatingState,
    classify_operating_state,
    compute_dhw_trend_c_per_h,
)
from sprsun_monitor.registers.schema import RegisterMap
from sprsun_monitor.storage.models import StorageUnavailableError, WeatherHourlyRow
from sprsun_monitor.storage.repository import telemetry_row_to_power_sample

router = APIRouter()

_PRESET_DELTAS: dict[str, timedelta] = {
    "6h": timedelta(hours=6),
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
    "90d": timedelta(days=90),
    "season": timedelta(days=180),
}
_FOULING_ALLOWED_PRESETS: frozenset[str] = frozenset({"30d", "90d", "season"})
_MAX_CUSTOM_SPAN = timedelta(days=400)

_EXPLICIT_TELEMETRY_SPAN_CAPS: dict[str, tuple[timedelta, str]] = {
    "raw": (timedelta(hours=48), "48h"),
    "5m": (timedelta(days=14), "14d"),
    "15m": (timedelta(days=45), "45d"),
    "1h": (timedelta(days=180), "180d"),
    "1d": (timedelta(days=400), "400d"),
}

_EXPLICIT_BUCKET_SPAN_CAPS: dict[str, tuple[timedelta, str]] = {
    "15m": (timedelta(days=45), "45d"),
    "1h": (timedelta(days=180), "180d"),
    "1d": (timedelta(days=400), "400d"),
}


def _get_state(request: Request) -> tuple[Any, RegisterMap, ApiConfig, Any]:
    state = request.app.state
    return state.repo, state.reg_map, state.api_cfg, state.now_fn


def _parse_iso_in_tz(value: str, tz_name: str, param_name: str) -> datetime:
    cleaned = value.strip()
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid ISO-8601 timestamp for {param_name!r}: {value!r}",
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(tz_name))
    return parsed.astimezone(UTC)


def _resolve_window(
    *,
    preset: str | None,
    start: str | None,
    end: str | None,
    tz: str | None,
    default_preset: str,
    allowed_presets: frozenset[str] | None,
    api_cfg: ApiConfig,
    now_utc: datetime,
) -> tuple[datetime, datetime, str]:
    validated_tz = validate_iana_timezone(tz if tz is not None else api_cfg.display_timezone)

    if preset is not None and (start is not None or end is not None):
        raise HTTPException(
            status_code=422,
            detail="Cannot combine 'preset' with 'start' or 'end'.",
        )
    if end is not None and start is None:
        raise HTTPException(
            status_code=422,
            detail="'end' requires 'start' to also be specified.",
        )

    if start is not None:
        start_utc = _parse_iso_in_tz(start, validated_tz, "start")
        end_utc = _parse_iso_in_tz(end, validated_tz, "end") if end is not None else now_utc
    else:
        chosen = (preset or default_preset).strip().lower()
        if chosen not in _PRESET_DELTAS:
            raise HTTPException(
                status_code=422,
                detail=f"Unsupported preset {chosen!r}; expected {', '.join(_PRESET_DELTAS)}.",
            )
        if allowed_presets is not None and chosen not in allowed_presets:
            allowed_str = ", ".join(sorted(allowed_presets))
            raise HTTPException(
                status_code=422,
                detail=f"Preset {chosen!r} is not supported here; expected {allowed_str}.",
            )
        end_utc = now_utc
        start_utc = end_utc - _PRESET_DELTAS[chosen]

    if start_utc >= end_utc:
        raise HTTPException(status_code=422, detail="'start' must be strictly earlier than 'end'.")

    if (end_utc - start_utc) > _MAX_CUSTOM_SPAN:
        raise HTTPException(
            status_code=422,
            detail="Requested time span exceeds maximum allowed 400 days.",
        )

    return start_utc, end_utc, validated_tz


def _resolve_telemetry_resolution(
    requested: Literal["auto", "raw", "5m", "15m", "1h", "1d"],
    span: timedelta,
) -> Literal["raw", "5m", "15m", "1h", "1d"]:
    if requested == "auto":
        if span <= timedelta(hours=36):
            return "raw"
        if span <= timedelta(days=10):
            return "15m"
        if span <= timedelta(days=45):
            return "1h"
        return "1d"

    max_span, label = _EXPLICIT_TELEMETRY_SPAN_CAPS[requested]
    if span > max_span:
        raise HTTPException(
            status_code=422,
            detail=f"Explicit resolution={requested!r} exceeds maximum allowed span of {label}.",
        )
    return requested


def _resolve_energy_bucket(
    requested: Literal["auto", "raw", "15m", "1h", "1d"],
    span: timedelta,
) -> Literal["raw", "15m", "1h", "1d"]:
    if requested == "auto":
        if span <= timedelta(hours=12):
            return "15m"
        if span <= timedelta(days=7):
            return "1h"
        return "1d"

    if requested == "raw":
        return "raw"

    max_span, label = _EXPLICIT_BUCKET_SPAN_CAPS[requested]
    if span > max_span:
        raise HTTPException(
            status_code=422,
            detail=f"Explicit bucket={requested!r} exceeds maximum allowed span of {label}.",
        )
    return requested


def _resolve_diagnostics_bucket(
    requested: Literal["auto", "15m", "1h", "1d"],
    span: timedelta,
) -> Literal["15m", "1h", "1d"]:
    if requested == "auto":
        if span <= timedelta(hours=12):
            return "15m"
        if span <= timedelta(days=7):
            return "1h"
        return "1d"

    max_span, label = _EXPLICIT_BUCKET_SPAN_CAPS[requested]
    if span > max_span:
        raise HTTPException(
            status_code=422,
            detail=f"Explicit bucket={requested!r} exceeds maximum allowed span of {label}.",
        )
    return requested


def _opt_diff(a: float | None, b: float | None) -> float | None:
    if a is None or b is None:
        return None
    return round(a - b, 3)


def _opt_candidate_num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _get_weather_cfg(request: Request) -> WeatherConfig:
    cfg = getattr(request.app.state, "weather_cfg", None)
    return cfg if isinstance(cfg, WeatherConfig) else WeatherConfig()


def _get_aux_state(request: Request) -> tuple[AuxConfig, AuxDevicesConfig]:
    aux_cfg = getattr(request.app.state, "aux_cfg", None)
    aux_devices = getattr(request.app.state, "aux_devices", None)
    return (
        aux_cfg if isinstance(aux_cfg, AuxConfig) else AuxConfig(),
        aux_devices if isinstance(aux_devices, AuxDevicesConfig) else AuxDevicesConfig(),
    )


def _resolve_aux_bucket_minutes(requested: int | None, span: timedelta) -> int:
    if requested is not None:
        return requested
    if span <= timedelta(hours=36):
        return 1
    if span <= timedelta(days=10):
        return 15
    if span <= timedelta(days=45):
        return 60
    return 1440


def _to_weather_item(row: WeatherHourlyRow) -> WeatherHourlyItem:
    return WeatherHourlyItem(
        ts=row.ts,
        temperature_2m=row.temperature_2m,
        relative_humidity_2m=row.relative_humidity_2m,
        dew_point_2m=row.dew_point_2m,
        cloud_cover=row.cloud_cover,
        wind_speed_10m=row.wind_speed_10m,
        precipitation=row.precipitation,
        weather_code=row.weather_code,
        shortwave_radiation=row.shortwave_radiation,
        direct_radiation=row.direct_radiation,
        diffuse_radiation=row.diffuse_radiation,
        surface_pressure=row.surface_pressure,
        frost_risk=classify_frost_risk(
            row.temperature_2m,
            row.relative_humidity_2m,
            row.dew_point_2m,
        ),
        model=row.model,
        fetched_at=row.fetched_at,
    )


def _to_current_weather(
    row: WeatherHourlyRow | None,
    now_utc: datetime,
    weather_cfg: WeatherConfig,
) -> CurrentWeatherSnapshot | None:
    if row is None:
        return None
    item = _to_weather_item(row)
    ts_stale = (now_utc - row.ts).total_seconds() > weather_cfg.stale_threshold_s
    fetch_stale = (
        row.fetched_at is None
        or (now_utc - row.fetched_at).total_seconds() > weather_cfg.stale_threshold_s
    )
    return CurrentWeatherSnapshot(**item.model_dump(), is_stale=(ts_stale or fetch_stale))


@router.get("/health", response_model=HealthResponse)
def get_health(request: Request) -> HealthResponse | JSONResponse:
    """Verify DB connectivity, schema readiness, and latest sample age."""
    repo, _reg_map, _api_cfg, now_fn = _get_state(request)
    try:
        db_ok, schema_ok = repo.ping()
        if not (db_ok and schema_ok):
            degraded = HealthResponse(
                status="degraded",
                db_ok=db_ok,
                schema_ok=schema_ok,
            )
            return JSONResponse(status_code=503, content=degraded.model_dump(mode="json"))

        latest = repo.fetch_latest_telemetry()
        now_utc = now_fn()
        latest_ts = latest.ts if latest is not None else None
        age_s = (
            max(0.0, round((now_utc - latest_ts).total_seconds(), 2))
            if latest_ts is not None
            else None
        )
        return HealthResponse(
            status="ok",
            db_ok=True,
            schema_ok=True,
            latest_sample_ts=latest_ts,
            sample_age_s=age_s,
        )
    except StorageUnavailableError:
        degraded = HealthResponse(status="degraded", db_ok=False, schema_ok=False)
        return JSONResponse(status_code=503, content=degraded.model_dump(mode="json"))


@router.get("/api/v1/metadata", response_model=MetadataResponse)
def get_metadata(request: Request) -> MetadataResponse:
    """Return register, FC02 bit, fouling band, COP, weather, and display timezone metadata."""
    repo, reg_map, api_cfg, _now_fn = _get_state(request)
    fast_interval_s = getattr(request.app.state, "fast_interval_s", 25.0)
    weather_cfg = _get_weather_cfg(request)
    cal = None
    try:
        cal = repo.get_active_calibration()
    except StorageUnavailableError:
        cal = None
    return build_metadata_response(
        reg_map,
        api_cfg,
        fast_interval_s=fast_interval_s,
        weather_cfg=weather_cfg,
        calibration=cal,
    )


@router.get("/api/v1/weather", response_model=WeatherResponse)
def get_weather(
    request: Request,
    preset: str | None = None,
    start: str | None = None,
    end: str | None = None,
    include_forecast: bool = True,
    forecast_hours: int = Query(default=48, ge=1, le=168),
    tz: str | None = None,
) -> WeatherResponse:
    """Return current, historical, and forecast Open-Meteo hourly weather rows."""
    repo, _reg_map, api_cfg, now_fn = _get_state(request)
    weather_cfg = _get_weather_cfg(request)
    now_utc = now_fn()
    start_utc, end_utc, validated_tz = _resolve_window(
        preset=preset,
        start=start,
        end=end,
        tz=tz,
        default_preset="24h",
        allowed_presets=None,
        api_cfg=api_cfg,
        now_utc=now_utc,
    )
    result = repo.query_weather(
        start_utc,
        end_utc,
        now_utc=now_utc,
        include_forecast=include_forecast,
        forecast_hours=forecast_hours,
    )
    return WeatherResponse(
        start=start_utc,
        end=end_utc,
        tz=validated_tz,
        current=_to_current_weather(result.current, now_utc, weather_cfg),
        history=[_to_weather_item(r) for r in result.history],
        forecast=[_to_weather_item(r) for r in result.forecast],
    )


@router.get("/api/v1/live", response_model=LiveResponse)
def get_live(
    request: Request,
    model: Literal["vi", "direct"] | None = None,
) -> LiveResponse:
    """Return latest telemetry snapshot, power breakdown, live COP, weather, and link status."""
    repo, reg_map, api_cfg, now_fn = _get_state(request)
    weather_cfg = _get_weather_cfg(request)
    now_utc = now_fn()
    snapshot = repo.fetch_live_snapshot(now_utc)
    cal = snapshot.calibration
    selected_model: Literal["vi", "direct"] = model or cal.default_comp_model
    current_weather = _to_current_weather(snapshot.current_weather, now_utc, weather_cfg)

    row = snapshot.latest_telemetry
    if row is None:
        return LiveResponse(
            has_data=False,
            is_stale=True,
            selected_model=selected_model,
            cop=None,
            weather=current_weather,
        )

    sample_age_s = max(0.0, round((now_utc - row.ts).total_seconds(), 2))
    is_stale = sample_age_s > api_cfg.stale_threshold_s

    sample = telemetry_row_to_power_sample(row)
    power_w = evaluate_instantaneous_power(sample, cal)
    fan_rpm = resolve_fan_rpm(sample)
    operating_state = classify_operating_state(
        row.comp_act_speed_rps,
        fan_rpm,
        row.pump_output_pct,
        row.raw_fc02_0_14_mask,
    )
    dhw_trend_c_per_h = compute_dhw_trend_c_per_h(snapshot.dhw_trend_samples)

    total_w = power_w.total_w_vi if selected_model == "vi" else power_w.total_w_direct
    comp_w = power_w.comp_w_vi if selected_model == "vi" else power_w.comp_w_direct
    live_cop = evaluate_live_cop(
        sample,
        operating_state=operating_state,
        inlet_temp_c=row.inlet_temp_c,
        outlet_temp_c=row.outlet_temp_c,
        hot_water_temp_c=row.hot_water_temp_c,
        discharge_gas_temp_c=row.discharge_gas_temp_c,
        evaporation_temp_c=row.evaporation_temp_c,
        candidates=row.candidates,
        total_w=total_w,
        comp_w=comp_w,
        flow_lpm=cal.estimated_flow_lpm,
        glycol_heat_cap_wh_per_l_k=cal.glycol_heat_cap_wh_per_l_k,
    )

    fc02_bits_meta = build_fc02_bits_metadata(reg_map)
    fc02_state: dict[str, bool | None] = {}
    for bit in fc02_bits_meta:
        mask = (
            row.raw_fc02_0_14_mask
            if bit.mask_group == "raw_fc02_0_14_mask"
            else row.raw_fc02_178_186_mask
        )
        fc02_state[bit.key] = None if mask is None else bool((mask >> bit.bit_offset) & 1)

    return LiveResponse(
        has_data=True,
        ts=row.ts,
        sample_age_s=sample_age_s,
        is_stale=is_stale,
        operating_state=operating_state,
        dhw_trend_c_per_h=dhw_trend_c_per_h,
        temperatures=LiveTemperatures(
            inlet_temp_c=row.inlet_temp_c,
            outlet_temp_c=row.outlet_temp_c,
            outdoor_temp_c=row.outdoor_temp_c,
            discharge_gas_temp_c=row.discharge_gas_temp_c,
            suction_gas_temp_c=row.suction_gas_temp_c,
            hot_water_temp_c=row.hot_water_temp_c,
            coil_temp_c=row.coil_temp_c,
            evaporation_temp_c=row.evaporation_temp_c,
            suction_superheat_k=row.suction_superheat_k,
            delta_t_c=_opt_diff(row.outlet_temp_c, row.inlet_temp_c),
            dhw_minus_outlet_c=_opt_diff(row.hot_water_temp_c, row.outlet_temp_c),
        ),
        pressures=LivePressures(
            discharge_pressure_bar=row.discharge_pressure_bar,
            suction_pressure_bar=row.suction_pressure_bar,
        ),
        actuators=LiveActuators(
            comp_req_capacity_pct=row.comp_req_capacity_pct,
            comp_act_capacity_pct=row.comp_act_capacity_pct,
            comp_act_speed_rps=row.comp_act_speed_rps,
            fan_output_pct=row.fan_output_pct,
            dc_fan1_feedback_rpm=row.dc_fan1_feedback_rpm,
            dc_fan2_feedback_rpm=row.dc_fan2_feedback_rpm,
            fan_rpm=fan_rpm,
            pump_output_pct=row.pump_output_pct,
        ),
        candidates=dict(row.candidates),
        fc02=fc02_state,
        power_w=power_w,
        selected_model=selected_model,
        ext_power_w=row.ext_power_w,
        latest_diagnostic=snapshot.latest_diagnostic,
        cop=live_cop,
        weather=current_weather,
    )


@router.get("/api/v1/telemetry", response_model=TelemetryResponse)
def get_telemetry(
    request: Request,
    preset: str | None = None,
    start: str | None = None,
    end: str | None = None,
    resolution: Literal["auto", "raw", "5m", "15m", "1h", "1d"] = "auto",
    model: Literal["vi", "direct"] | None = None,
    tz: str | None = None,
) -> TelemetryResponse:
    """Return columnar telemetry time series and adaptive FC02 relay timelines."""
    repo, reg_map, api_cfg, now_fn = _get_state(request)
    start_utc, end_utc, validated_tz = _resolve_window(
        preset=preset,
        start=start,
        end=end,
        tz=tz,
        default_preset="24h",
        allowed_presets=None,
        api_cfg=api_cfg,
        now_utc=now_fn(),
    )
    resolved_res = _resolve_telemetry_resolution(resolution, end_utc - start_utc)
    cal = repo.get_active_calibration()
    selected_model: Literal["vi", "direct"] = model or cal.default_comp_model
    fc02_bits_meta = build_fc02_bits_metadata(reg_map)

    if resolved_res == "raw":
        rows = repo.query_telemetry_raw(start_utc, end_utc)
        ts_list: list[datetime] = []
        gap_capped_list: list[bool] = []
        inlet: list[float | None] = []
        outlet: list[float | None] = []
        outdoor: list[float | None] = []
        hot_water: list[float | None] = []
        coil: list[float | None] = []
        discharge_gas: list[float | None] = []
        suction_gas: list[float | None] = []
        evap: list[float | None] = []
        superheat: list[float | None] = []
        delta_t: list[float | None] = []
        dhw_minus_out: list[float | None] = []
        disch_p: list[float | None] = []
        suct_p: list[float | None] = []
        comp_rps: list[float | None] = []
        comp_req: list[float | None] = []
        comp_act: list[float | None] = []
        fan_rpm_list: list[float | None] = []
        pump_pct: list[float | None] = []
        unit_status_cand: list[int | float | None] = []
        drive_temp_cand: list[float | None] = []
        active_target_cand: list[float | None] = []
        p_total: list[float | None] = []
        p_comp: list[float | None] = []
        p_fan: list[float | None] = []
        p_pump: list[float | None] = []
        p_heaters: list[float | None] = []
        p_standby: list[float | None] = []
        ext_p: list[float | None] = []
        op_states: list[OperatingState] = []
        relay_vals: dict[str, list[int | None]] = {b.key: [] for b in fc02_bits_meta}

        for r in rows:
            ts_list.append(r.ts)
            gap_capped_list.append(r.gap_capped)
            inlet.append(r.inlet_temp_c)
            outlet.append(r.outlet_temp_c)
            outdoor.append(r.outdoor_temp_c)
            hot_water.append(r.hot_water_temp_c)
            coil.append(r.coil_temp_c)
            discharge_gas.append(r.discharge_gas_temp_c)
            suction_gas.append(r.suction_gas_temp_c)
            evap.append(r.evaporation_temp_c)
            superheat.append(r.suction_superheat_k)
            delta_t.append(_opt_diff(r.outlet_temp_c, r.inlet_temp_c))
            dhw_minus_out.append(_opt_diff(r.hot_water_temp_c, r.outlet_temp_c))
            disch_p.append(r.discharge_pressure_bar)
            suct_p.append(r.suction_pressure_bar)
            comp_rps.append(r.comp_act_speed_rps)
            comp_req.append(r.comp_req_capacity_pct)
            comp_act.append(r.comp_act_capacity_pct)

            sample = telemetry_row_to_power_sample(r)
            fan_rpm_val = resolve_fan_rpm(sample)
            fan_rpm_list.append(fan_rpm_val)
            pump_pct.append(r.pump_output_pct)
            op_states.append(
                classify_operating_state(
                    r.comp_act_speed_rps,
                    fan_rpm_val,
                    r.pump_output_pct,
                    r.raw_fc02_0_14_mask,
                )
            )

            u_val = r.candidates.get("unit_status_candidate")
            unit_status_cand.append(
                u_val if (isinstance(u_val, (int, float)) and not isinstance(u_val, bool)) else None
            )
            drive_temp_cand.append(_opt_candidate_num(r.candidates.get("drive_temp_candidate")))
            active_target_cand.append(
                _opt_candidate_num(r.candidates.get("active_target_temp_candidate"))
            )

            pw = evaluate_instantaneous_power(sample, cal)
            comp_w = pw.comp_w_vi if selected_model == "vi" else pw.comp_w_direct
            total_w = pw.total_w_vi if selected_model == "vi" else pw.total_w_direct
            heaters_w = pw.chassis_heater_w + pw.crank_heater_w + pw.backup_heater_w

            p_total.append(round(total_w, 2))
            p_comp.append(round(comp_w, 2))
            p_fan.append(round(pw.fan_w, 2))
            p_pump.append(round(pw.pump_w, 2))
            p_heaters.append(round(heaters_w, 2))
            p_standby.append(round(pw.standby_w, 2))
            ext_p.append(r.ext_power_w)

            for bit in fc02_bits_meta:
                mask = (
                    r.raw_fc02_0_14_mask
                    if bit.mask_group == "raw_fc02_0_14_mask"
                    else r.raw_fc02_178_186_mask
                )
                relay_vals[bit.key].append(
                    None if mask is None else ((mask >> bit.bit_offset) & 1)
                )

        return TelemetryResponse(
            start=start_utc,
            end=end_utc,
            resolution="raw",
            tz=validated_tz,
            model=selected_model,
            sample_count=len(rows),
            ts=ts_list,
            gap_capped=gap_capped_list,
            bucket_sample_counts=None,
            series=TelemetrySeriesPayload(
                inlet_temp_c=inlet,
                outlet_temp_c=outlet,
                outdoor_temp_c=outdoor,
                hot_water_temp_c=hot_water,
                coil_temp_c=coil,
                discharge_gas_temp_c=discharge_gas,
                suction_gas_temp_c=suction_gas,
                evaporation_temp_c=evap,
                suction_superheat_k=superheat,
                delta_t_c=delta_t,
                dhw_minus_outlet_c=dhw_minus_out,
                discharge_pressure_bar=disch_p,
                suction_pressure_bar=suct_p,
                comp_act_speed_rps=comp_rps,
                comp_req_capacity_pct=comp_req,
                comp_act_capacity_pct=comp_act,
                fan_rpm=fan_rpm_list,
                pump_output_pct=pump_pct,
                unit_status_candidate=unit_status_cand,
                drive_temp_candidate=drive_temp_cand,
                active_target_temp_candidate=active_target_cand,
                power_total_w=p_total,
                power_comp_w=p_comp,
                power_fan_w=p_fan,
                power_pump_w=p_pump,
                power_heaters_w=p_heaters,
                power_standby_w=p_standby,
                ext_power_w=ext_p,
                operating_state=op_states,
            ),
            relays=RelayPayload(
                mode="stepped",
                bits={k: SteppedRelaySeries(values=v) for k, v in relay_vals.items()},
            ),
        )

    buckets = repo.query_telemetry_bucketed(
        start_utc, end_utc, resolved_res, tz=validated_tz
    )
    ts_list = []
    bucket_counts: list[int] = []
    inlet = []
    outlet = []
    outdoor = []
    hot_water = []
    coil = []
    discharge_gas = []
    suction_gas = []
    evap = []
    superheat = []
    delta_t = []
    dhw_minus_out = []
    disch_p = []
    suct_p = []
    comp_rps = []
    comp_req = []
    comp_act = []
    fan_rpm_list = []
    pump_pct = []
    p_total = []
    p_comp = []
    p_fan = []
    p_pump = []
    p_heaters = []
    p_standby = []
    ext_p = []
    relay_duty: dict[str, list[float | None]] = {b.key: [] for b in fc02_bits_meta}
    relay_any: dict[str, list[bool]] = {b.key: [] for b in fc02_bits_meta}

    for b in buckets:
        ts_list.append(b.bucket_start)
        bucket_counts.append(b.sample_count)
        inlet.append(b.inlet_temp_c)
        outlet.append(b.outlet_temp_c)
        outdoor.append(b.outdoor_temp_c)
        hot_water.append(b.hot_water_temp_c)
        coil.append(b.coil_temp_c)
        discharge_gas.append(b.discharge_gas_temp_c)
        suction_gas.append(b.suction_gas_temp_c)
        evap.append(b.evaporation_temp_c)
        superheat.append(b.suction_superheat_k)
        delta_t.append(_opt_diff(b.outlet_temp_c, b.inlet_temp_c))
        dhw_minus_out.append(_opt_diff(b.hot_water_temp_c, b.outlet_temp_c))
        disch_p.append(b.discharge_pressure_bar)
        suct_p.append(b.suction_pressure_bar)
        comp_rps.append(b.comp_act_speed_rps)
        comp_req.append(b.comp_req_capacity_pct)
        comp_act.append(b.comp_act_capacity_pct)
        fan_rpm_list.append(b.fan_rpm)
        pump_pct.append(b.pump_output_pct)
        ext_p.append(b.ext_power_w)

        if b.basis.valid_hours > 0.0:
            energy = evaluate_basis_energy(b.basis, cal)
            scale = 1000.0 / b.basis.valid_hours
            comp_kwh = energy.comp_kwh_vi if selected_model == "vi" else energy.comp_kwh_direct
            total_kwh = energy.total_kwh_vi if selected_model == "vi" else energy.total_kwh_direct
            heaters_kwh = (
                energy.chassis_heater_kwh + energy.crank_heater_kwh + energy.backup_heater_kwh
            )
            p_total.append(round(total_kwh * scale, 2))
            p_comp.append(round(comp_kwh * scale, 2))
            p_fan.append(round(energy.fan_kwh * scale, 2))
            p_pump.append(round(energy.pump_kwh * scale, 2))
            p_heaters.append(round(heaters_kwh * scale, 2))
            p_standby.append(round(energy.standby_kwh * scale, 2))
        else:
            p_total.append(None)
            p_comp.append(None)
            p_fan.append(None)
            p_pump.append(None)
            p_heaters.append(None)
            p_standby.append(None)

        for bit in fc02_bits_meta:
            stat = b.fc02_bits.get(bit.address)
            if stat is None:
                relay_duty[bit.key].append(None)
                relay_any[bit.key].append(False)
            else:
                relay_duty[bit.key].append(stat.duty_pct)
                relay_any[bit.key].append(stat.any_active)

    return TelemetryResponse(
        start=start_utc,
        end=end_utc,
        resolution=resolved_res,
        tz=validated_tz,
        model=selected_model,
        sample_count=sum(bucket_counts),
        ts=ts_list,
        gap_capped=None,
        bucket_sample_counts=bucket_counts,
        series=TelemetrySeriesPayload(
            inlet_temp_c=inlet,
            outlet_temp_c=outlet,
            outdoor_temp_c=outdoor,
            hot_water_temp_c=hot_water,
            coil_temp_c=coil,
            discharge_gas_temp_c=discharge_gas,
            suction_gas_temp_c=suction_gas,
            evaporation_temp_c=evap,
            suction_superheat_k=superheat,
            delta_t_c=delta_t,
            dhw_minus_outlet_c=dhw_minus_out,
            discharge_pressure_bar=disch_p,
            suction_pressure_bar=suct_p,
            comp_act_speed_rps=comp_rps,
            comp_req_capacity_pct=comp_req,
            comp_act_capacity_pct=comp_act,
            fan_rpm=fan_rpm_list,
            pump_output_pct=pump_pct,
            unit_status_candidate=None,
            drive_temp_candidate=None,
            active_target_temp_candidate=None,
            power_total_w=p_total,
            power_comp_w=p_comp,
            power_fan_w=p_fan,
            power_pump_w=p_pump,
            power_heaters_w=p_heaters,
            power_standby_w=p_standby,
            ext_power_w=ext_p,
            operating_state=None,
        ),
        relays=RelayPayload(
            mode="duty_cycle",
            bits={
                k: DutyCycleRelaySeries(duty_pct=relay_duty[k], any_active=relay_any[k])
                for k in relay_duty
            },
        ),
    )


@router.get("/api/v1/energy", response_model=EnergyResponse)
def get_energy(
    request: Request,
    preset: str | None = None,
    start: str | None = None,
    end: str | None = None,
    bucket: Literal["auto", "raw", "15m", "1h", "1d"] = "auto",
    model: Literal["vi", "direct"] | None = None,
    tz: str | None = None,
) -> EnergyResponse:
    """Return component kWh energy breakdown aligned to local-time daily buckets when `1d`."""
    repo, _reg_map, api_cfg, now_fn = _get_state(request)
    start_utc, end_utc, validated_tz = _resolve_window(
        preset=preset,
        start=start,
        end=end,
        tz=tz,
        default_preset="24h",
        allowed_presets=None,
        api_cfg=api_cfg,
        now_utc=now_fn(),
    )
    resolved_bucket = _resolve_energy_bucket(bucket, end_utc - start_utc)
    summary = repo.query_energy(
        start_utc,
        end_utc,
        bucket=resolved_bucket,
        model=model,
        tz=validated_tz,
    )
    _aux_cfg, aux_devices = _get_aux_state(request)
    plug_candidates = aux_devices.get_by_role("dhw_heater_plug")
    active_power_min_w = plug_candidates[0].active_power_min_w if plug_candidates else 50.0
    heating_threshold_w = (
        plug_candidates[0].heating_threshold_w
        if (plug_candidates and plug_candidates[0].heating_threshold_w is not None)
        else 500.0
    )
    heater = repo.query_dhw_heater_energy(
        start_utc,
        end_utc,
        active_power_min_w=active_power_min_w,
        heating_threshold_w=heating_threshold_w,
    )
    hp_total_kwh = (
        summary.totals.total_kwh_vi
        if summary.model == "vi"
        else summary.totals.total_kwh_direct
    )
    combined_kwh = (
        round(hp_total_kwh + heater.dhw_heater_kwh, 4)
        if heater.dhw_heater_kwh is not None
        else None
    )
    return EnergyResponse(
        **summary.model_dump(),
        tz=validated_tz,
        dhw_heater_kwh=heater.dhw_heater_kwh,
        dhw_heater_active_hours=heater.dhw_heater_active_hours,
        dhw_heater_cycles=heater.dhw_heater_cycles,
        dhw_heater_peak_w=heater.dhw_heater_peak_w,
        total_electric_with_heater_kwh=combined_kwh,
    )


@router.get("/api/v1/energy/temperature-profile", response_model=EnergyTemperatureProfileResponse)
def get_energy_temperature_profile(
    request: Request,
    preset: str | None = None,
    start: str | None = None,
    end: str | None = None,
    model: Literal["vi", "direct"] | None = None,
    tz: str | None = None,
) -> EnergyTemperatureProfileResponse:
    """Return clean active-heating power buckets and 1d energy signature vs. clean B3."""
    repo, _reg_map, api_cfg, now_fn = _get_state(request)
    now_utc = now_fn()
    start_utc, end_utc, validated_tz = _resolve_window(
        preset=preset,
        start=start,
        end=end,
        tz=tz,
        default_preset="24h",
        allowed_presets=None,
        api_cfg=api_cfg,
        now_utc=now_utc,
    )
    profile = repo.query_energy_temperature_profile(
        start_utc,
        end_utc,
        model=model,
        tz=validated_tz,
        now_utc=now_utc,
    )
    return EnergyTemperatureProfileResponse(**profile.model_dump())


@router.get("/api/v1/energy/calendar", response_model=EnergyCalendarResponse)
def get_energy_calendar(
    request: Request,
    mode: Literal["month", "year"] = "month",
    year: int | None = Query(default=None, ge=2020, le=2100),
    month: int | None = Query(default=None, ge=1, le=12),
    model: Literal["vi", "direct"] | None = None,
    tz: str | None = None,
) -> EnergyCalendarResponse:
    """Return DST-safe monthly (days 1..31) or yearly (months 1..12) kWh and outdoor temp."""
    repo, _reg_map, api_cfg, now_fn = _get_state(request)
    now_utc = now_fn()
    validated_tz = validate_iana_timezone(tz if tz is not None else api_cfg.display_timezone)
    now_local = now_utc.astimezone(ZoneInfo(validated_tz))
    resolved_year = year if year is not None else now_local.year
    resolved_month = (month if month is not None else now_local.month) if mode == "month" else None
    report = repo.query_energy_calendar(
        mode=mode,
        year=resolved_year,
        month=resolved_month,
        model=model,
        tz=validated_tz,
        now_utc=now_utc,
    )
    return EnergyCalendarResponse(**report.model_dump())


@router.get("/api/v1/fouling", response_model=FoulingResponse)
def get_fouling(
    request: Request,
    preset: str | None = None,
    start: str | None = None,
    end: str | None = None,
    model: Literal["vi", "direct"] | None = None,
    tz: str | None = None,
    min_samples: int | None = Query(default=None, ge=1, le=500),
) -> FoulingResponse:
    """Return daily steady-state median ΔT segmented by calibrated compressor load bands."""
    repo, _reg_map, api_cfg, now_fn = _get_state(request)
    start_utc, end_utc, validated_tz = _resolve_window(
        preset=preset,
        start=start,
        end=end,
        tz=tz,
        default_preset="season",
        allowed_presets=_FOULING_ALLOWED_PRESETS,
        api_cfg=api_cfg,
        now_utc=now_fn(),
    )
    effective_min = min_samples if min_samples is not None else api_cfg.fouling_min_samples
    cal = repo.get_active_calibration()
    selected_model: Literal["vi", "direct"] = model or cal.default_comp_model

    raw_bands = [
        (
            band.id,
            *invert_comp_power_band_kw(band.low_kw, band.high_kw, cal, selected_model),
        )
        for band in api_cfg.fouling_bands_kw
    ]
    day_rows = repo.query_fouling_daily(
        start_utc,
        end_utc,
        raw_bands,
        model=selected_model,
        tz=validated_tz,
        min_samples=effective_min,
    )

    days = [row.day_start for row in day_rows]
    avg_outdoor = [row.avg_outdoor_temp_c for row in day_rows]
    series: dict[str, FoulingBandSeries] = {}
    for band in api_cfg.fouling_bands_kw:
        medians: list[float | None] = []
        counts: list[int] = []
        for row in day_rows:
            stat = row.bands.get(band.id)
            medians.append(stat.median_delta_t_c if stat is not None else None)
            counts.append(stat.sample_count if stat is not None else 0)
        series[band.id] = FoulingBandSeries(median_delta_t_c=medians, sample_count=counts)

    return FoulingResponse(
        start=start_utc,
        end=end_utc,
        tz=validated_tz,
        model=selected_model,
        min_samples=effective_min,
        bands=list(api_cfg.fouling_bands_kw),
        days=days,
        avg_outdoor_temp_c=avg_outdoor,
        series=series,
    )


@router.get("/api/v1/diagnostics", response_model=DiagnosticsResponse)
def get_diagnostics(
    request: Request,
    preset: str | None = None,
    start: str | None = None,
    end: str | None = None,
    bucket: Literal["auto", "15m", "1h", "1d"] = "auto",
    error_limit: int = Query(default=50, ge=1, le=200),
    tz: str | None = None,
) -> DiagnosticsResponse:
    """Return poller/Elfin-EW11 link health metrics and recent error records."""
    repo, _reg_map, api_cfg, now_fn = _get_state(request)
    start_utc, end_utc, validated_tz = _resolve_window(
        preset=preset,
        start=start,
        end=end,
        tz=tz,
        default_preset="24h",
        allowed_presets=None,
        api_cfg=api_cfg,
        now_utc=now_fn(),
    )
    resolved_bucket = _resolve_diagnostics_bucket(bucket, end_utc - start_utc)
    report = repo.query_diagnostics(
        start_utc,
        end_utc,
        bucket=resolved_bucket,
        tz=validated_tz,
        error_limit=error_limit,
    )
    return DiagnosticsResponse(**report.model_dump(), tz=validated_tz)


@router.get("/api/v1/config-snapshots", response_model=ConfigSnapshotsResponse)
def get_config_snapshots(
    request: Request,
    limit: int = Query(default=30, ge=1, le=200),
    reason: Literal["startup", "changed", "audit"] | None = None,
) -> ConfigSnapshotsResponse:
    """Return recent slow-tier config snapshots with YAML-enriched diffs."""
    repo, reg_map, _api_cfg, _now_fn = _get_state(request)
    rows = repo.query_config_snapshots(limit=limit, reason=reason)
    items = [
        ConfigSnapshotItem(
            ts=row.ts,
            fingerprint=row.fingerprint,
            reason=row.reason,
            poll_latency_ms=row.poll_latency_ms,
            recovered_retries=row.recovered_retries,
            diff=enrich_config_diff(row.diff, reg_map),
        )
        for row in rows
    ]
    return ConfigSnapshotsResponse(items=items)


@router.get("/api/v1/calibration", response_model=CalibrationResponse)
def get_calibration(request: Request) -> CalibrationResponse:
    """Return the active `power_calibration` row in read-only format."""
    repo, _reg_map, _api_cfg, _now_fn = _get_state(request)
    cal = repo.get_active_calibration()
    return CalibrationResponse(**cal.model_dump())


@router.get("/api/v1/settings", response_model=SettingsResponse)
def get_settings(request: Request) -> SettingsResponse:
    """Return decoded latest Carel configuration snapshot and manual hardware settings."""
    repo, reg_map, api_cfg, _now_fn = _get_state(request)
    data = repo.fetch_latest_settings_snapshot()
    return build_settings_response(data, reg_map, api_cfg)


@router.get("/api/v1/aux/live", response_model=AuxLiveResponse)
def get_aux_live(request: Request) -> AuxLiveResponse:
    """Return latest reading, freshness, and diagnostic per configured auxiliary device."""
    repo, _reg_map, _api_cfg, now_fn = _get_state(request)
    aux_cfg, aux_devices = _get_aux_state(request)
    now_utc = now_fn()
    configured_keys = [d.device_key for d in aux_devices.devices]
    live_map = repo.fetch_aux_live(configured_keys or None)

    items: list[AuxLiveDeviceItem] = []
    any_data = False
    for dev in aux_devices.devices:
        state = live_map.get(dev.device_key)
        reading = state.latest_reading if state is not None else None
        diag = state.last_diagnostic if state is not None else None
        diag_item = (
            AuxPollDiagnosticItem(
                ts=diag.ts,
                ok=diag.ok,
                latency_ms=diag.latency_ms,
                error_message=diag.error_message,
            )
            if diag is not None
            else None
        )
        if reading is None:
            items.append(
                AuxLiveDeviceItem(
                    device_key=dev.device_key,
                    name=dev.name,
                    role=dev.role,
                    has_data=False,
                    stale=True,
                    heating_threshold_w=dev.heating_threshold_w,
                    active_power_min_w=dev.active_power_min_w,
                    last_diagnostic=diag_item,
                )
            )
            continue

        any_data = True
        age_s = max(0.0, round((now_utc - reading.ts).total_seconds(), 2))
        threshold_s = dev.stale_threshold_s or aux_cfg.stale_threshold_s
        items.append(
            AuxLiveDeviceItem(
                device_key=dev.device_key,
                name=dev.name,
                role=dev.role,
                has_data=True,
                ts=reading.ts,
                age_s=age_s,
                stale=age_s > threshold_s,
                temp_c=reading.temp_c,
                setpoint_c=reading.setpoint_c,
                humidity_pct=reading.humidity_pct,
                power_w=reading.power_w,
                voltage_v=reading.voltage_v,
                current_ma=reading.current_ma,
                switch_on=reading.switch_on,
                is_heating=reading.is_heating,
                heating_threshold_w=dev.heating_threshold_w,
                active_power_min_w=dev.active_power_min_w,
                last_diagnostic=diag_item,
            )
        )

    return AuxLiveResponse(has_data=any_data, devices=items)


@router.get("/api/v1/aux/history", response_model=AuxHistoryResponse)
def get_aux_history(
    request: Request,
    preset: str | None = None,
    start: str | None = None,
    end: str | None = None,
    from_ts: str | None = Query(default=None, alias="from"),
    to_ts: str | None = Query(default=None, alias="to"),
    device_key: str | None = None,
    role: str | None = None,
    bucket_minutes: int | None = Query(default=None, ge=1, le=1440),
    tz: str | None = None,
) -> AuxHistoryResponse:
    """Return raw or time-bucketed auxiliary telemetry history for chart overlays."""
    repo, _reg_map, api_cfg, now_fn = _get_state(request)
    if start is not None and from_ts is not None:
        raise HTTPException(status_code=422, detail="Cannot combine 'start' and 'from'.")
    if end is not None and to_ts is not None:
        raise HTTPException(status_code=422, detail="Cannot combine 'end' and 'to'.")
    resolved_start = start if start is not None else from_ts
    resolved_end = end if end is not None else to_ts
    start_utc, end_utc, validated_tz = _resolve_window(
        preset=preset,
        start=resolved_start,
        end=resolved_end,
        tz=tz,
        default_preset="24h",
        allowed_presets=None,
        api_cfg=api_cfg,
        now_utc=now_fn(),
    )
    resolved_bucket_min = _resolve_aux_bucket_minutes(bucket_minutes, end_utc - start_utc)
    rows = repo.query_aux_history(
        start_utc,
        end_utc,
        device_key=device_key,
        role=role,
        bucket_minutes=resolved_bucket_min,
    )
    return AuxHistoryResponse(
        start=start_utc,
        end=end_utc,
        tz=validated_tz,
        bucket_minutes=resolved_bucket_min,
        device_key=device_key,
        role=role,
        points=[AuxHistoryPointItem(**r.model_dump()) for r in rows],
    )
