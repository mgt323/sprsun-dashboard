"""Synchronous psycopg v3 TimescaleDB repository for Phase 2 storage and energy queries."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Self
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb

from sprsun_monitor.config import POLLER_LEADER_LOCK_KEY, validate_iana_timezone
from sprsun_monitor.energy.cop import evaluate_bucket_cop
from sprsun_monitor.energy.integrator import evaluate_basis_energy
from sprsun_monitor.energy.models import (
    BasisIntegrals,
    EnergyBucket,
    EnergySummary,
    PowerCalibration,
    PowerSample,
)
from sprsun_monitor.energy.state import FC02_D03_DEFROST_BIT
from sprsun_monitor.storage.migrator import MigrationRunner
from sprsun_monitor.storage.models import (
    AuditEventType,
    AuxDeviceReadingRow,
    AuxPollDiagnosticRow,
    CommandStatus,
    ConfigSnapshotRow,
    ControlAuditRow,
    ControlCommandRow,
    MigrationRecord,
    PollDiagnosticRow,
    StorageTimeoutError,
    StorageUnavailableError,
    TelemetryFastRow,
    WeatherHourlyRow,
)

_BUCKET_INTERVALS: dict[str, tuple[str, timedelta]] = {
    "15m": ("15 minutes", timedelta(minutes=15)),
    "1h": ("1 hour", timedelta(hours=1)),
    "1d": ("1 day", timedelta(days=1)),
}

_ALL_BUCKET_DELTAS: dict[str, timedelta] = {
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "1h": timedelta(hours=1),
    "1d": timedelta(days=1),
}

_INSERT_TELEMETRY_SQL = """
INSERT INTO telemetry_fast (
    ts,
    inlet_temp_c, outlet_temp_c, outdoor_temp_c,
    discharge_gas_temp_c, suction_gas_temp_c, hot_water_temp_c,
    coil_temp_c, evaporation_temp_c, suction_superheat_k,
    discharge_pressure_bar, suction_pressure_bar,
    fan_output_pct, pump_output_pct,
    comp_req_capacity_pct, comp_act_capacity_pct, comp_act_speed_rps,
    motor_power_kw, motor_current_a,
    dc_fan1_output_rpm, dc_fan1_feedback_rpm,
    dc_fan2_output_rpm, dc_fan2_feedback_rpm,
    motor_voltage_v,
    do2_fan_low_speed, do6_crank_heater,
    candidates, raw_fc02_0_14_mask, raw_fc02_178_186_mask,
    ext_power_w, ext_energy_kwh,
    interval_s, gap_capped,
    valid_hours, compressor_run_hours,
    motor_kwh_raw, motor_vi_kvah,
    fan_on_hours, fan_cubic_hours,
    pump_on_hours, pump_cubic_hours,
    chassis_heater_hours, crank_heater_hours, backup_heater_hours,
    poll_latency_ms, recovered_retries, error_count
) VALUES (
    %s,
    %s, %s, %s,
    %s, %s, %s,
    %s, %s, %s,
    %s, %s,
    %s, %s,
    %s, %s, %s,
    %s, %s,
    %s, %s,
    %s, %s,
    %s,
    %s, %s,
    %s, %s, %s,
    %s, %s,
    %s, %s,
    %s, %s,
    %s, %s,
    %s, %s,
    %s, %s,
    %s, %s, %s,
    %s, %s, %s
) ON CONFLICT (ts) DO NOTHING
"""

_INSERT_DIAG_SQL = """
INSERT INTO poll_diagnostics (
    ts, tier, ok, poll_latency_ms, batches_count,
    recovered_retries, error_count, errors
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (ts, tier) DO NOTHING
"""

_INSERT_SNAPSHOT_SQL = """
INSERT INTO config_snapshots (
    ts, fingerprint, reason, blocks, diff,
    poll_latency_ms, recovered_retries
) VALUES (%s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (ts, reason) DO NOTHING
"""

_INSERT_AUX_READING_SQL = """
INSERT INTO aux_device_readings (
    ts, device_key, role,
    temp_c, setpoint_c, humidity_pct,
    power_w, voltage_v, current_ma,
    switch_on, is_heating, raw_dps
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (ts, device_key) DO NOTHING
"""

_INSERT_AUX_DIAG_SQL = """
INSERT INTO aux_poll_diagnostics (
    ts, device_key, ok, latency_ms, error_message
) VALUES (%s, %s, %s, %s, %s)
"""

_BASIS_AND_COUNT_COLUMNS = """
    COALESCE(SUM(valid_hours), 0.0),
    COALESCE(SUM(compressor_run_hours), 0.0),
    COALESCE(SUM(motor_kwh_raw), 0.0),
    COALESCE(SUM(motor_vi_kvah), 0.0),
    COALESCE(SUM(fan_on_hours), 0.0),
    COALESCE(SUM(fan_cubic_hours), 0.0),
    COALESCE(SUM(pump_on_hours), 0.0),
    COALESCE(SUM(pump_cubic_hours), 0.0),
    COALESCE(SUM(chassis_heater_hours), 0.0),
    COALESCE(SUM(crank_heater_hours), 0.0),
    COALESCE(SUM(backup_heater_hours), 0.0),
    COUNT(*),
    COUNT(*) FILTER (WHERE gap_capped)
"""

_BASIS_AGG_COLUMNS = f"""
    {_BASIS_AND_COUNT_COLUMNS},
    AVG(inlet_temp_c),
    AVG(outlet_temp_c),
    AVG(outdoor_temp_c),
    AVG(hot_water_temp_c),
    AVG(comp_act_speed_rps),
    AVG(poll_latency_ms)
"""


def _is_defrost_sql_expr(d03_bit: int) -> str:
    """Return shared SQL defrost predicate matching `resolve_fan_rpm()` NULL fallback."""
    return f"""(
        (COALESCE(raw_fc02_0_14_mask, 0) & (1 << {d03_bit})) <> 0
        OR (
            comp_act_speed_rps > 0
            AND (
                CASE
                    WHEN dc_fan2_feedback_rpm IS NOT NULL
                      OR dc_fan1_feedback_rpm IS NOT NULL
                    THEN COALESCE(
                        NULLIF(dc_fan2_feedback_rpm, 0),
                        dc_fan1_feedback_rpm,
                        0
                    )
                    ELSE COALESCE(fan_output_pct, 0)
                END
            ) = 0
        )
    )"""


def _discharge_superheat_sql_expr() -> str:
    """Extract numeric discharge superheat (K) from candidates JSONB safely."""
    return """(
        CASE
            WHEN jsonb_typeof(candidates->'discharge_superheat') = 'number'
                THEN (candidates->>'discharge_superheat')::double precision
            WHEN jsonb_typeof(candidates->'drive_temp_candidate') = 'number'
                THEN (candidates->>'drive_temp_candidate')::double precision
        END
    )"""


_IS_DEFROST_SQL = _is_defrost_sql_expr(FC02_D03_DEFROST_BIT)
_DISCHARGE_SUPERHEAT_SQL = _discharge_superheat_sql_expr()
_CONDENSING_TEMP_SQL = f"(discharge_gas_temp_c - {_DISCHARGE_SUPERHEAT_SQL})"
_CARNOT_VALID_FILTER_SQL = (
    f"comp_act_speed_rps > 0 AND motor_voltage_v > 0 AND NOT {_IS_DEFROST_SQL} "
    f"AND discharge_gas_temp_c IS NOT NULL AND evaporation_temp_c IS NOT NULL "
    f"AND {_DISCHARGE_SUPERHEAT_SQL} BETWEEN 0.0 AND 80.0 "
    f"AND ({_CONDENSING_TEMP_SQL} - evaporation_temp_c) >= 5.0"
)

_ENERGY_THERMAL_CARNOT_COLUMNS = f"""
    COALESCE(
        SUM((outlet_temp_c - inlet_temp_c) * valid_hours) FILTER (
            WHERE NOT gap_capped
              AND comp_act_speed_rps > 0
              AND pump_output_pct > 0
              AND outlet_temp_c IS NOT NULL
              AND inlet_temp_c IS NOT NULL
        ),
        0.0
    ),
    COALESCE(
        SUM((outlet_temp_c - inlet_temp_c) * valid_hours) FILTER (
            WHERE NOT gap_capped
              AND comp_act_speed_rps > 0
              AND motor_voltage_v > 0
              AND pump_output_pct > 0
              AND NOT {_IS_DEFROST_SQL}
              AND outlet_temp_c IS NOT NULL
              AND inlet_temp_c IS NOT NULL
              AND outlet_temp_c > inlet_temp_c
              AND (hot_water_temp_c IS NULL OR outlet_temp_c >= hot_water_temp_c - 0.5)
        ),
        0.0
    ),
    AVG(
        ({_CONDENSING_TEMP_SQL} + 273.15)
        / NULLIF({_CONDENSING_TEMP_SQL} - evaporation_temp_c, 0.0)
    ) FILTER (WHERE {_CARNOT_VALID_FILTER_SQL}),
    COUNT(*) FILTER (WHERE {_CARNOT_VALID_FILTER_SQL})
"""

_UPSERT_WEATHER_SQL = """
INSERT INTO weather_hourly (
    ts,
    temperature_2m, relative_humidity_2m, dew_point_2m,
    cloud_cover, wind_speed_10m, precipitation, weather_code,
    shortwave_radiation, direct_radiation, diffuse_radiation,
    surface_pressure, model, fetched_at
) VALUES (
    %s,
    %s, %s, %s,
    %s, %s, %s, %s,
    %s, %s, %s,
    %s, %s, %s
) ON CONFLICT (ts) DO UPDATE SET
    temperature_2m = EXCLUDED.temperature_2m,
    relative_humidity_2m = EXCLUDED.relative_humidity_2m,
    dew_point_2m = EXCLUDED.dew_point_2m,
    cloud_cover = EXCLUDED.cloud_cover,
    wind_speed_10m = EXCLUDED.wind_speed_10m,
    precipitation = EXCLUDED.precipitation,
    weather_code = EXCLUDED.weather_code,
    shortwave_radiation = EXCLUDED.shortwave_radiation,
    direct_radiation = EXCLUDED.direct_radiation,
    diffuse_radiation = EXCLUDED.diffuse_radiation,
    surface_pressure = EXCLUDED.surface_pressure,
    model = EXCLUDED.model,
    fetched_at = EXCLUDED.fetched_at
"""


def _has_any_weather_value(row: WeatherHourlyRow) -> bool:
    return any(
        val is not None
        for val in (
            row.temperature_2m,
            row.relative_humidity_2m,
            row.dew_point_2m,
            row.cloud_cover,
            row.wind_speed_10m,
            row.precipitation,
            row.weather_code,
            row.shortwave_radiation,
            row.direct_radiation,
            row.diffuse_radiation,
            row.surface_pressure,
        )
    )


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def extract_do4_do5(mask_0_14: int | None) -> tuple[bool | None, bool | None]:
    """Extract candidate D04 (bit 8) and D05 (bit 9) booleans from `raw_fc02_0_14_mask`."""
    if mask_0_14 is None:
        return (None, None)
    return (bool((mask_0_14 >> 8) & 1), bool((mask_0_14 >> 9) & 1))


def telemetry_row_to_power_sample(row: TelemetryFastRow) -> PowerSample:
    """Convert a persisted `TelemetryFastRow` into a `PowerSample` for instantaneous power."""
    do4, do5 = extract_do4_do5(row.raw_fc02_0_14_mask)
    return PowerSample(
        ts=_ensure_utc(row.ts),
        compressor_actual_speed_rps=row.comp_act_speed_rps,
        motor_power_kw=row.motor_power_kw,
        motor_voltage_v=float(row.motor_voltage_v) if row.motor_voltage_v is not None else None,
        motor_current_a=row.motor_current_a,
        dc_fan1_feedback_rpm=(
            float(row.dc_fan1_feedback_rpm) if row.dc_fan1_feedback_rpm is not None else None
        ),
        dc_fan2_feedback_rpm=(
            float(row.dc_fan2_feedback_rpm) if row.dc_fan2_feedback_rpm is not None else None
        ),
        fan_output_pct=row.fan_output_pct,
        pump_output_pct=row.pump_output_pct,
        do4_pump_candidate=do4,
        do5_chassis_heater_candidate=do5,
        do6_crank_heater=row.do6_crank_heater,
    )


def _bucket_end_utc(bucket_start: datetime, bucket: str, tz: str | None) -> datetime:
    """Compute UTC bucket end, preserving 23 h / 25 h DST days for local `1d` buckets."""
    b_start = _ensure_utc(bucket_start)
    if bucket == "1d" and tz is not None:
        zone = ZoneInfo(validate_iana_timezone(tz))
        local_start = b_start.astimezone(zone)
        local_end = datetime(
            local_start.year,
            local_start.month,
            local_start.day,
            tzinfo=zone,
        ) + timedelta(days=1)
        return local_end.astimezone(UTC)
    if bucket not in _ALL_BUCKET_DELTAS:
        raise ValueError(f"Unsupported bucket {bucket!r}")
    return b_start + _ALL_BUCKET_DELTAS[bucket]


_CONTROL_COMMAND_SELECT_COLUMNS = """
    id, created_at, expires_at, claimed_at, completed_at,
    register_key, fc, address, write_fc,
    target_value, target_raw, expected_current_raw,
    pre_read_raw, post_read_raw,
    dry_run, source, reason, status,
    error_code, error_message,
    write_latency_ms, verify_latency_ms
"""

_CONTROL_AUDIT_SELECT_COLUMNS = """
    id, ts, command_id, event_type,
    register_key, fc, address, dry_run, source,
    before_raw, target_raw, after_raw, details
"""

_LIVE_RATE_STATUSES = (
    "'queued', 'executing', 'succeeded', 'failed_verify_mismatch', 'failed_ambiguous'"
)


def _opt_jsonb(val: Any) -> Any:
    """Wrap non-None values in psycopg `Jsonb`; preserve Python `None` as SQL `NULL`."""
    return Jsonb(val) if val is not None else None


def _control_command_row_from_db(row: Sequence[Any]) -> ControlCommandRow:
    return ControlCommandRow(
        id=int(row[0]),
        created_at=_ensure_utc(row[1]),
        expires_at=_ensure_utc(row[2]),
        claimed_at=_ensure_utc(row[3]) if row[3] is not None else None,
        completed_at=_ensure_utc(row[4]) if row[4] is not None else None,
        register_key=str(row[5]),
        fc=int(row[6]),
        address=int(row[7]),
        write_fc=int(row[8]),
        target_value=row[9],
        target_raw=row[10],
        expected_current_raw=row[11],
        pre_read_raw=row[12],
        post_read_raw=row[13],
        dry_run=bool(row[14]),
        source=str(row[15]),
        reason=str(row[16]) if row[16] is not None else None,
        status=row[17],
        error_code=int(row[18]) if row[18] is not None else None,
        error_message=str(row[19]) if row[19] is not None else None,
        write_latency_ms=_opt_float(row[20]),
        verify_latency_ms=_opt_float(row[21]),
    )


def _control_audit_row_from_db(row: Sequence[Any]) -> ControlAuditRow:
    return ControlAuditRow(
        id=int(row[0]),
        ts=_ensure_utc(row[1]),
        command_id=int(row[2]),
        event_type=row[3],
        register_key=str(row[4]),
        fc=int(row[5]),
        address=int(row[6]),
        dry_run=bool(row[7]),
        source=str(row[8]),
        before_raw=row[9],
        target_raw=row[10],
        after_raw=row[11],
        details=dict(row[12] or {}),
    )


def _insert_audit_event_on_cur(
    cur: Any,
    *,
    ts: datetime,
    command_id: int,
    event_type: AuditEventType,
    register_key: str,
    fc: int,
    address: int,
    dry_run: bool,
    source: str,
    before_raw: bool | int | None,
    target_raw: bool | int | None,
    after_raw: bool | int | None,
    details: dict[str, Any] | None = None,
) -> None:
    cur.execute(
        """
        INSERT INTO control_audit_log (
            ts, command_id, event_type,
            register_key, fc, address, dry_run, source,
            before_raw, target_raw, after_raw, details
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            _ensure_utc(ts),
            command_id,
            event_type,
            register_key,
            fc,
            address,
            dry_run,
            source,
            _opt_jsonb(before_raw),
            _opt_jsonb(target_raw),
            _opt_jsonb(after_raw),
            Jsonb(details or {}),
        ),
    )


def _expire_queued_commands_on_cur(
    cur: Any,
    now_utc: datetime,
    *,
    register_key: str | None = None,
    dry_run: bool | None = None,
) -> int:
    now_u = _ensure_utc(now_utc)
    clauses = ["status = 'queued'", "expires_at <= %s"]
    params: list[Any] = [now_u, now_u]
    if register_key is not None:
        clauses.append("register_key = %s")
        params.append(register_key)
    if dry_run is not None:
        clauses.append("dry_run = %s")
        params.append(dry_run)
    where_sql = " AND ".join(clauses)
    cur.execute(
        f"""
        UPDATE control_commands
        SET status = 'expired', completed_at = %s
        WHERE {where_sql}
        RETURNING {_CONTROL_COMMAND_SELECT_COLUMNS}
        """,
        params,
    )
    expired_rows = [_control_command_row_from_db(r) for r in cur.fetchall()]
    for cmd in expired_rows:
        _insert_audit_event_on_cur(
            cur,
            ts=now_u,
            command_id=cmd.id,
            event_type="expired",
            register_key=cmd.register_key,
            fc=cmd.fc,
            address=cmd.address,
            dry_run=cmd.dry_run,
            source=cmd.source,
            before_raw=cmd.expected_current_raw,
            target_raw=cmd.target_raw,
            after_raw=None,
            details={"reason": "ttl_expired"},
        )
    return len(expired_rows)


def _fetch_active_calibration(conn: Any) -> PowerCalibration:
    """Fetch the active `power_calibration` row with safe pre-migration-003 fallback."""
    has_thermal_cols = True
    row: Any = None
    try:
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    name,
                    inverter_efficiency,
                    motor_pf,
                    inverter_active_overhead_w,
                    fan_idle_w,
                    fan_max_w,
                    fan_ref_rpm,
                    pump_min_w,
                    pump_var_w,
                    chassis_heater_w,
                    crank_heater_w,
                    backup_heater_w,
                    standby_w,
                    default_comp_model,
                    updated_at,
                    notes,
                    estimated_flow_lpm,
                    glycol_heat_cap_wh_per_l_k
                FROM power_calibration
                ORDER BY is_active DESC, id DESC
                LIMIT 1
                """
            )
            row = cur.fetchone()
    except psycopg.errors.UndefinedColumn:
        has_thermal_cols = False
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    name,
                    inverter_efficiency,
                    motor_pf,
                    inverter_active_overhead_w,
                    fan_idle_w,
                    fan_max_w,
                    fan_ref_rpm,
                    pump_min_w,
                    pump_var_w,
                    chassis_heater_w,
                    crank_heater_w,
                    backup_heater_w,
                    standby_w,
                    default_comp_model,
                    updated_at,
                    notes
                FROM power_calibration
                ORDER BY is_active DESC, id DESC
                LIMIT 1
                """
            )
            row = cur.fetchone()
    if row is None:
        return PowerCalibration()
    defaults = PowerCalibration()
    return PowerCalibration(
        name=str(row[0]),
        inverter_efficiency=float(row[1]),
        motor_pf=float(row[2]),
        inverter_active_overhead_w=float(row[3]),
        fan_idle_w=float(row[4]),
        fan_max_w=float(row[5]),
        fan_ref_rpm=float(row[6]),
        pump_min_w=float(row[7]),
        pump_var_w=float(row[8]),
        chassis_heater_w=float(row[9]),
        crank_heater_w=float(row[10]),
        backup_heater_w=float(row[11]),
        standby_w=float(row[12]),
        default_comp_model=row[13],
        updated_at=_ensure_utc(row[14]) if row[14] is not None else None,
        notes=str(row[15]) if row[15] is not None else None,
        estimated_flow_lpm=(
            float(row[16])
            if has_thermal_cols and row[16] is not None
            else defaults.estimated_flow_lpm
        ),
        glycol_heat_cap_wh_per_l_k=(
            float(row[17])
            if has_thermal_cols and row[17] is not None
            else defaults.glycol_heat_cap_wh_per_l_k
        ),
    )


def _query_energy_on_conn(
    conn: Any,
    start: datetime,
    end: datetime,
    *,
    bucket: Literal["raw", "15m", "1h", "1d"] = "raw",
    model: Literal["vi", "direct"] | None = None,
    tz: str | None = None,
    flow_lpm: float | None = None,
    glycol_heat_cap_wh_per_l_k: float | None = None,
) -> EnergySummary:
    """Run calibration lookup and energy aggregation on one checked-out connection."""
    validated_tz = validate_iana_timezone(tz) if tz is not None else None
    if bucket != "raw" and bucket not in _BUCKET_INTERVALS:
        raise ValueError(f"Unsupported bucket {bucket!r}; expected raw|15m|1h|1d")

    start_utc = _ensure_utc(start)
    end_utc = _ensure_utc(end)
    cal = _fetch_active_calibration(conn)
    selected_model: Literal["vi", "direct"] = model or cal.default_comp_model
    resolved_flow = flow_lpm if flow_lpm is not None else cal.estimated_flow_lpm
    resolved_heat_cap = (
        glycol_heat_cap_wh_per_l_k
        if glycol_heat_cap_wh_per_l_k is not None
        else cal.glycol_heat_cap_wh_per_l_k
    )

    if bucket == "raw":
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    {_BASIS_AGG_COLUMNS},
                    {_ENERGY_THERMAL_CARNOT_COLUMNS}
                FROM telemetry_fast
                WHERE ts >= %s AND ts < %s
                """,
                (start_utc, end_utc),
            )
            row = cur.fetchone()
        basis = _basis_from_row(row, offset=0)
        totals = evaluate_basis_energy(basis, cal)
        total_elec_kwh = totals.total_kwh_vi if selected_model == "vi" else totals.total_kwh_direct
        cop_metrics = evaluate_bucket_cop(
            valid_hours=basis.valid_hours,
            net_delta_t_hours=float(row[19] or 0.0),
            heating_only_delta_t_hours=float(row[20] or 0.0),
            total_elec_kwh=total_elec_kwh,
            avg_cop_carnot=_opt_float(row[21]),
            flow_lpm=resolved_flow,
            glycol_heat_cap_wh_per_l_k=resolved_heat_cap,
        )
        window_hours = (end_utc - start_utc).total_seconds() / 3600.0
        coverage_pct = (
            0.0 if window_hours <= 0.0 else min(100.0, (basis.valid_hours / window_hours) * 100.0)
        )
        return EnergySummary(
            start=start_utc,
            end=end_utc,
            model=selected_model,
            bucket="raw",
            totals=totals,
            valid_hours=basis.valid_hours,
            coverage_pct=coverage_pct,
            sample_count=int(row[11] or 0),
            gap_capped_count=int(row[12] or 0),
            compressor_run_hours=basis.compressor_run_hours,
            avg_inlet_temp_c=_opt_float(row[13]),
            avg_outlet_temp_c=_opt_float(row[14]),
            avg_outdoor_temp_c=_opt_float(row[15]),
            avg_hot_water_temp_c=_opt_float(row[16]),
            avg_comp_speed_rps=_opt_float(row[17]),
            avg_poll_latency_ms=_opt_float(row[18]),
            est_thermal_kwh_net=cop_metrics.est_thermal_kwh_net,
            est_thermal_kwh_heating_only=cop_metrics.est_thermal_kwh_heating_only,
            est_scop=cop_metrics.est_scop,
            avg_cop_carnot=cop_metrics.avg_cop_carnot,
            buckets=[],
        )

    pg_interval, _delta = _BUCKET_INTERVALS[bucket]
    with conn.cursor() as cur:
        if bucket == "1d" and validated_tz is not None:
            cur.execute(
                f"""
                SELECT
                    time_bucket(%s::interval, ts, %s) AS bucket_start,
                    {_BASIS_AGG_COLUMNS},
                    {_ENERGY_THERMAL_CARNOT_COLUMNS}
                FROM telemetry_fast
                WHERE ts >= %s AND ts < %s
                GROUP BY 1
                ORDER BY 1
                """,
                (pg_interval, validated_tz, start_utc, end_utc),
            )
        else:
            cur.execute(
                f"""
                SELECT
                    time_bucket(%s::interval, ts) AS bucket_start,
                    {_BASIS_AGG_COLUMNS},
                    {_ENERGY_THERMAL_CARNOT_COLUMNS}
                FROM telemetry_fast
                WHERE ts >= %s AND ts < %s
                GROUP BY 1
                ORDER BY 1
                """,
                (pg_interval, start_utc, end_utc),
            )
        rows = list(cur.fetchall())

    buckets: list[EnergyBucket] = []
    basis_list: list[BasisIntegrals] = []
    total_samples = 0
    total_gap_capped = 0
    total_net_dt_h = 0.0
    total_heat_dt_h = 0.0
    carnot_weighted_pairs: list[tuple[float | None, int]] = []

    for row in rows:
        b_start = _ensure_utc(row[0])
        b_end = _bucket_end_utc(b_start, bucket, validated_tz)
        basis = _basis_from_row(row, offset=1)
        basis_list.append(basis)
        sample_count = int(row[12] or 0)
        gap_capped_count = int(row[13] or 0)
        total_samples += sample_count
        total_gap_capped += gap_capped_count

        b_energy = evaluate_basis_energy(basis, cal)
        b_elec_kwh = (
            b_energy.total_kwh_vi if selected_model == "vi" else b_energy.total_kwh_direct
        )
        b_net_dt_h = float(row[20] or 0.0)
        b_heat_dt_h = float(row[21] or 0.0)
        b_carnot = _opt_float(row[22])
        b_carnot_n = int(row[23] or 0)
        total_net_dt_h += b_net_dt_h
        total_heat_dt_h += b_heat_dt_h
        carnot_weighted_pairs.append((b_carnot, b_carnot_n))

        b_cop = evaluate_bucket_cop(
            valid_hours=basis.valid_hours,
            net_delta_t_hours=b_net_dt_h,
            heating_only_delta_t_hours=b_heat_dt_h,
            total_elec_kwh=b_elec_kwh,
            avg_cop_carnot=b_carnot,
            flow_lpm=resolved_flow,
            glycol_heat_cap_wh_per_l_k=resolved_heat_cap,
        )

        clipped_start = max(start_utc, b_start)
        clipped_end = min(end_utc, b_end)
        b_window_h = (clipped_end - clipped_start).total_seconds() / 3600.0
        b_cov = (
            0.0 if b_window_h <= 0.0 else min(100.0, (basis.valid_hours / b_window_h) * 100.0)
        )
        buckets.append(
            EnergyBucket(
                bucket_start=b_start,
                bucket_end=b_end,
                energy=b_energy,
                valid_hours=basis.valid_hours,
                coverage_pct=b_cov,
                sample_count=sample_count,
                gap_capped_count=gap_capped_count,
                compressor_run_hours=basis.compressor_run_hours,
                avg_inlet_temp_c=_opt_float(row[14]),
                avg_outlet_temp_c=_opt_float(row[15]),
                avg_outdoor_temp_c=_opt_float(row[16]),
                avg_hot_water_temp_c=_opt_float(row[17]),
                avg_comp_speed_rps=_opt_float(row[18]),
                avg_poll_latency_ms=_opt_float(row[19]),
                est_thermal_kwh_net=b_cop.est_thermal_kwh_net,
                est_thermal_kwh_heating_only=b_cop.est_thermal_kwh_heating_only,
                est_scop=b_cop.est_scop,
                avg_cop_carnot=b_cop.avg_cop_carnot,
            )
        )

    total_basis = _sum_basis(basis_list)
    totals = evaluate_basis_energy(total_basis, cal)
    total_elec_kwh = totals.total_kwh_vi if selected_model == "vi" else totals.total_kwh_direct
    total_cop = evaluate_bucket_cop(
        valid_hours=total_basis.valid_hours,
        net_delta_t_hours=total_net_dt_h,
        heating_only_delta_t_hours=total_heat_dt_h,
        total_elec_kwh=total_elec_kwh,
        avg_cop_carnot=_weighted_avg(carnot_weighted_pairs),
        flow_lpm=resolved_flow,
        glycol_heat_cap_wh_per_l_k=resolved_heat_cap,
    )
    window_hours = (end_utc - start_utc).total_seconds() / 3600.0
    coverage_pct = (
        0.0
        if window_hours <= 0.0
        else min(100.0, (total_basis.valid_hours / window_hours) * 100.0)
    )

    return EnergySummary(
        start=start_utc,
        end=end_utc,
        model=selected_model,
        bucket=bucket,
        totals=totals,
        valid_hours=total_basis.valid_hours,
        coverage_pct=coverage_pct,
        sample_count=total_samples,
        gap_capped_count=total_gap_capped,
        compressor_run_hours=total_basis.compressor_run_hours,
        avg_inlet_temp_c=_weighted_avg([(b.avg_inlet_temp_c, b.sample_count) for b in buckets]),
        avg_outlet_temp_c=_weighted_avg([(b.avg_outlet_temp_c, b.sample_count) for b in buckets]),
        avg_outdoor_temp_c=_weighted_avg(
            [(b.avg_outdoor_temp_c, b.sample_count) for b in buckets]
        ),
        avg_hot_water_temp_c=_weighted_avg(
            [(b.avg_hot_water_temp_c, b.sample_count) for b in buckets]
        ),
        avg_comp_speed_rps=_weighted_avg(
            [(b.avg_comp_speed_rps, b.sample_count) for b in buckets]
        ),
        avg_poll_latency_ms=_weighted_avg(
            [(b.avg_poll_latency_ms, b.sample_count) for b in buckets]
        ),
        est_thermal_kwh_net=total_cop.est_thermal_kwh_net,
        est_thermal_kwh_heating_only=total_cop.est_thermal_kwh_heating_only,
        est_scop=total_cop.est_scop,
        avg_cop_carnot=total_cop.avg_cop_carnot,
        buckets=buckets,
    )


def _basis_from_row(row: Sequence[Any], offset: int = 0) -> BasisIntegrals:
    return BasisIntegrals(
        valid_hours=float(row[offset + 0] or 0.0),
        compressor_run_hours=float(row[offset + 1] or 0.0),
        motor_kwh_raw=float(row[offset + 2] or 0.0),
        motor_vi_kvah=float(row[offset + 3] or 0.0),
        fan_on_hours=float(row[offset + 4] or 0.0),
        fan_cubic_hours=float(row[offset + 5] or 0.0),
        pump_on_hours=float(row[offset + 6] or 0.0),
        pump_cubic_hours=float(row[offset + 7] or 0.0),
        chassis_heater_hours=float(row[offset + 8] or 0.0),
        crank_heater_hours=float(row[offset + 9] or 0.0),
        backup_heater_hours=float(row[offset + 10] or 0.0),
    )


def _sum_basis(items: Sequence[BasisIntegrals]) -> BasisIntegrals:
    return BasisIntegrals(
        valid_hours=sum(b.valid_hours for b in items),
        compressor_run_hours=sum(b.compressor_run_hours for b in items),
        motor_kwh_raw=sum(b.motor_kwh_raw for b in items),
        motor_vi_kvah=sum(b.motor_vi_kvah for b in items),
        fan_on_hours=sum(b.fan_on_hours for b in items),
        fan_cubic_hours=sum(b.fan_cubic_hours for b in items),
        pump_on_hours=sum(b.pump_on_hours for b in items),
        pump_cubic_hours=sum(b.pump_cubic_hours for b in items),
        chassis_heater_hours=sum(b.chassis_heater_hours for b in items),
        crank_heater_hours=sum(b.crank_heater_hours for b in items),
        backup_heater_hours=sum(b.backup_heater_hours for b in items),
    )


def _weighted_avg(pairs: Sequence[tuple[float | None, int]]) -> float | None:
    total_w = 0
    total_sum = 0.0
    for val, weight in pairs:
        if val is not None and weight > 0:
            total_sum += val * weight
            total_w += weight
    if total_w == 0:
        return None
    return total_sum / total_w


def _opt_float(val: Any) -> float | None:
    return float(val) if val is not None else None


class StorageRepository:
    """Synchronous TimescaleDB repository implementing `StorageSink`."""

    def __init__(
        self,
        dsn: str,
        *,
        connect_timeout_s: int = 5,
        statement_timeout_ms: int = 5000,
        connect_fn: Callable[..., Any] | None = None,
        migrator: MigrationRunner | None = None,
    ) -> None:
        self._dsn = dsn
        self._connect_timeout_s = connect_timeout_s
        self._statement_timeout_ms = statement_timeout_ms
        self._connect_fn = connect_fn or psycopg.connect
        self._migrator = migrator or MigrationRunner()
        self._conn: Any | None = None
        self._leader_conn: Any | None = None

    def _get_conn(self) -> Any:
        if self._conn is None or getattr(self._conn, "closed", False):
            try:
                self._conn = self._connect_fn(
                    self._dsn,
                    autocommit=True,
                    connect_timeout=self._connect_timeout_s,
                    options=f"-c statement_timeout={self._statement_timeout_ms}",
                )
            except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
                self._conn = None
                raise StorageUnavailableError(f"Database connection failed: {exc}") from exc
        return self._conn

    def _reset_conn(self) -> None:
        if self._conn is not None:
            with contextlib.suppress(Exception):
                self._conn.close()
            self._conn = None

    def release_leader_lock(self) -> None:
        """Close the dedicated leader-lock connection, releasing the session advisory lock."""
        if self._leader_conn is not None:
            with contextlib.suppress(Exception):
                self._leader_conn.close()
            self._leader_conn = None

    def acquire_leader_lock(self) -> bool:
        """Acquire the poller leader session advisory lock on a dedicated connection."""
        self.release_leader_lock()
        try:
            conn = self._connect_fn(
                self._dsn,
                autocommit=True,
                connect_timeout=self._connect_timeout_s,
                options=f"-c statement_timeout={self._statement_timeout_ms}",
            )
        except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
            raise StorageUnavailableError(f"Leader lock connection failed: {exc}") from exc
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_try_advisory_lock(%s)", (POLLER_LEADER_LOCK_KEY,))
                row = cur.fetchone()
            acquired = bool(row and row[0])
        except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
            with contextlib.suppress(Exception):
                conn.close()
            raise StorageUnavailableError(f"Leader lock query failed: {exc}") from exc
        if not acquired:
            with contextlib.suppress(Exception):
                conn.close()
            return False
        self._leader_conn = conn
        return True

    def ensure_leader_lock(self) -> bool:
        """Check leader connection liveness via SELECT 1; reconnect and re-acquire only on drop."""
        if self._leader_conn is not None and not getattr(self._leader_conn, "closed", False):
            try:
                with self._leader_conn.cursor() as cur:
                    cur.execute("SELECT 1")
                return True
            except (psycopg.OperationalError, psycopg.InterfaceError):
                self.release_leader_lock()
        return self.acquire_leader_lock()

    def close(self) -> None:
        self.release_leader_lock()
        self._reset_conn()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _run_db(self, fn: Callable[[Any], Any]) -> Any:
        conn = self._get_conn()
        try:
            return fn(conn)
        except psycopg.errors.QueryCanceled as exc:
            raise StorageTimeoutError(f"Database query timed out: {exc}") from exc
        except psycopg.errors.UndefinedTable as exc:
            raise StorageUnavailableError("Database schema not initialized") from exc
        except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
            self._reset_conn()
            raise StorageUnavailableError(f"Database operation failed: {exc}") from exc

    def migrate(self) -> list[str]:
        return list(self._run_db(self._migrator.migrate))

    def migration_status(self) -> list[MigrationRecord]:
        return list(self._run_db(self._migrator.status))

    def fetch_latest_power_sample(self) -> PowerSample | None:
        def _op(conn: Any) -> PowerSample | None:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        ts,
                        comp_act_speed_rps,
                        motor_power_kw,
                        motor_voltage_v,
                        motor_current_a,
                        dc_fan1_feedback_rpm,
                        dc_fan2_feedback_rpm,
                        fan_output_pct,
                        pump_output_pct,
                        raw_fc02_0_14_mask,
                        do6_crank_heater
                    FROM telemetry_fast
                    ORDER BY ts DESC
                    LIMIT 1
                    """
                )
                row = cur.fetchone()
            if row is None:
                return None
            mask_0_14 = int(row[9]) if row[9] is not None else None
            do4, do5 = extract_do4_do5(mask_0_14)
            return PowerSample(
                ts=_ensure_utc(row[0]),
                compressor_actual_speed_rps=_opt_float(row[1]),
                motor_power_kw=_opt_float(row[2]),
                motor_voltage_v=_opt_float(row[3]),
                motor_current_a=_opt_float(row[4]),
                dc_fan1_feedback_rpm=_opt_float(row[5]),
                dc_fan2_feedback_rpm=_opt_float(row[6]),
                fan_output_pct=_opt_float(row[7]),
                pump_output_pct=_opt_float(row[8]),
                do4_pump_candidate=do4,
                do5_chassis_heater_candidate=do5,
                do6_crank_heater=bool(row[10]) if row[10] is not None else None,
            )

        return self._run_db(_op)

    def fetch_latest_timestamp(self) -> datetime | None:
        def _op(conn: Any) -> datetime | None:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT GREATEST(
                        (SELECT MAX(ts) FROM telemetry_fast),
                        (SELECT MAX(ts) FROM poll_diagnostics)
                    )
                    """
                )
                row = cur.fetchone()
            if row is None or row[0] is None:
                return None
            return _ensure_utc(row[0])

        return self._run_db(_op)

    def fetch_latest_config_snapshot(self) -> ConfigSnapshotRow | None:
        def _op(conn: Any) -> ConfigSnapshotRow | None:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        ts, fingerprint, reason, blocks, diff,
                        poll_latency_ms, recovered_retries
                    FROM config_snapshots
                    ORDER BY ts DESC, id DESC
                    LIMIT 1
                    """
                )
                row = cur.fetchone()
            if row is None:
                return None
            return ConfigSnapshotRow(
                ts=_ensure_utc(row[0]),
                fingerprint=str(row[1]),
                reason=row[2],
                blocks=dict(row[3] or {}),
                diff=dict(row[4] or {}),
                poll_latency_ms=float(row[5]),
                recovered_retries=int(row[6]),
            )

        return self._run_db(_op)

    def persist_batch(
        self,
        telemetry: Sequence[TelemetryFastRow],
        diagnostics: Sequence[PollDiagnosticRow],
        snapshots: Sequence[ConfigSnapshotRow],
    ) -> None:
        if not telemetry and not diagnostics and not snapshots:
            return

        def _op(conn: Any) -> None:
            with conn.transaction(), conn.cursor() as cur:
                for row in telemetry:
                    cur.execute(
                        _INSERT_TELEMETRY_SQL,
                        (
                            row.ts,
                            row.inlet_temp_c,
                            row.outlet_temp_c,
                            row.outdoor_temp_c,
                            row.discharge_gas_temp_c,
                            row.suction_gas_temp_c,
                            row.hot_water_temp_c,
                            row.coil_temp_c,
                            row.evaporation_temp_c,
                            row.suction_superheat_k,
                            row.discharge_pressure_bar,
                            row.suction_pressure_bar,
                            row.fan_output_pct,
                            row.pump_output_pct,
                            row.comp_req_capacity_pct,
                            row.comp_act_capacity_pct,
                            row.comp_act_speed_rps,
                            row.motor_power_kw,
                            row.motor_current_a,
                            row.dc_fan1_output_rpm,
                            row.dc_fan1_feedback_rpm,
                            row.dc_fan2_output_rpm,
                            row.dc_fan2_feedback_rpm,
                            row.motor_voltage_v,
                            row.do2_fan_low_speed,
                            row.do6_crank_heater,
                            Jsonb(row.candidates),
                            row.raw_fc02_0_14_mask,
                            row.raw_fc02_178_186_mask,
                            row.ext_power_w,
                            row.ext_energy_kwh,
                            row.interval_s,
                            row.gap_capped,
                            row.valid_hours,
                            row.compressor_run_hours,
                            row.motor_kwh_raw,
                            row.motor_vi_kvah,
                            row.fan_on_hours,
                            row.fan_cubic_hours,
                            row.pump_on_hours,
                            row.pump_cubic_hours,
                            row.chassis_heater_hours,
                            row.crank_heater_hours,
                            row.backup_heater_hours,
                            row.poll_latency_ms,
                            row.recovered_retries,
                            row.error_count,
                        ),
                    )
                for diag in diagnostics:
                    cur.execute(
                        _INSERT_DIAG_SQL,
                        (
                            diag.ts,
                            diag.tier,
                            diag.ok,
                            diag.poll_latency_ms,
                            diag.batches_count,
                            diag.recovered_retries,
                            diag.error_count,
                            Jsonb(diag.errors),
                        ),
                    )
                for snap in snapshots:
                    cur.execute(
                        _INSERT_SNAPSHOT_SQL,
                        (
                            snap.ts,
                            snap.fingerprint,
                            snap.reason,
                            Jsonb(snap.blocks),
                            Jsonb(snap.diff),
                            snap.poll_latency_ms,
                            snap.recovered_retries,
                        ),
                    )

        self._run_db(_op)

    def upsert_weather_hourly(self, rows: Sequence[WeatherHourlyRow]) -> int:
        """Idempotently upsert hourly Open-Meteo rows, skipping entries with all-null values."""
        valid_rows = [row for row in rows if _has_any_weather_value(row)]
        if not valid_rows:
            return 0
        fallback_fetched_at = datetime.now(UTC)

        def _op(conn: Any) -> int:
            with conn.transaction(), conn.cursor() as cur:
                for row in valid_rows:
                    cur.execute(
                        _UPSERT_WEATHER_SQL,
                        (
                            _ensure_utc(row.ts),
                            row.temperature_2m,
                            row.relative_humidity_2m,
                            row.dew_point_2m,
                            row.cloud_cover,
                            row.wind_speed_10m,
                            row.precipitation,
                            row.weather_code,
                            row.shortwave_radiation,
                            row.direct_radiation,
                            row.diffuse_radiation,
                            row.surface_pressure,
                            row.model,
                            _ensure_utc(row.fetched_at)
                            if row.fetched_at is not None
                            else fallback_fetched_at,
                        ),
                    )
            return len(valid_rows)

        return int(self._run_db(_op))

    def persist_aux_cycle(
        self,
        readings: Sequence[AuxDeviceReadingRow],
        diagnostics: Sequence[AuxPollDiagnosticRow],
    ) -> None:
        """Persist one auxiliary polling cycle (readings + diagnostics) transactionally."""
        if not readings and not diagnostics:
            return

        def _op(conn: Any) -> None:
            with conn.transaction(), conn.cursor() as cur:
                for row in readings:
                    cur.execute(
                        _INSERT_AUX_READING_SQL,
                        (
                            _ensure_utc(row.ts),
                            row.device_key,
                            row.role,
                            row.temp_c,
                            row.setpoint_c,
                            row.humidity_pct,
                            row.power_w,
                            row.voltage_v,
                            row.current_ma,
                            row.switch_on,
                            row.is_heating,
                            Jsonb(row.raw_dps),
                        ),
                    )
                for diag in diagnostics:
                    cur.execute(
                        _INSERT_AUX_DIAG_SQL,
                        (
                            _ensure_utc(diag.ts),
                            diag.device_key,
                            diag.ok,
                            diag.latency_ms,
                            diag.error_message,
                        ),
                    )

        self._run_db(_op)

    def recover_interrupted_commands(self, now_utc: datetime) -> int:
        """Unconditionally mark leftover `executing` commands as `failed_interrupted`."""
        now_u = _ensure_utc(now_utc)

        def _op(conn: Any) -> int:
            with conn.transaction(), conn.cursor() as cur:
                cur.execute(
                    f"""
                    UPDATE control_commands
                    SET status = 'failed_interrupted',
                        completed_at = %s,
                        error_message = 'Poller restarted while command was executing'
                    WHERE status = 'executing'
                    RETURNING {_CONTROL_COMMAND_SELECT_COLUMNS}
                    """,
                    (now_u,),
                )
                rows = [_control_command_row_from_db(r) for r in cur.fetchall()]
                for cmd in rows:
                    _insert_audit_event_on_cur(
                        cur,
                        ts=now_u,
                        command_id=cmd.id,
                        event_type="failed_interrupted",
                        register_key=cmd.register_key,
                        fc=cmd.fc,
                        address=cmd.address,
                        dry_run=cmd.dry_run,
                        source=cmd.source,
                        before_raw=cmd.expected_current_raw,
                        target_raw=cmd.target_raw,
                        after_raw=None,
                        details={"error_message": cmd.error_message},
                    )
                return len(rows)

        return int(self._run_db(_op))

    def expire_queued_commands(self, now_utc: datetime) -> int:
        """Expire all overdue `queued` control commands."""

        def _op(conn: Any) -> int:
            with conn.transaction(), conn.cursor() as cur:
                return _expire_queued_commands_on_cur(cur, now_utc)

        return int(self._run_db(_op))

    def claim_next_command(self, now_utc: datetime) -> ControlCommandRow | None:
        """Atomically claim the oldest non-expired `queued` command using SKIP LOCKED."""
        now_u = _ensure_utc(now_utc)

        def _op(conn: Any) -> ControlCommandRow | None:
            with conn.transaction(), conn.cursor() as cur:
                cur.execute(
                    f"""
                    WITH next_cmd AS (
                        SELECT id AS command_id
                        FROM control_commands
                        WHERE status = 'queued' AND expires_at > %s
                        ORDER BY created_at ASC, id ASC
                        LIMIT 1
                        FOR UPDATE SKIP LOCKED
                    )
                    UPDATE control_commands c
                    SET status = 'executing', claimed_at = %s
                    FROM next_cmd
                    WHERE c.id = next_cmd.command_id
                    RETURNING {_CONTROL_COMMAND_SELECT_COLUMNS}
                    """,
                    (now_u, now_u),
                )
                row = cur.fetchone()
                if row is None:
                    return None
                cmd = _control_command_row_from_db(row)
                _insert_audit_event_on_cur(
                    cur,
                    ts=now_u,
                    command_id=cmd.id,
                    event_type="claimed",
                    register_key=cmd.register_key,
                    fc=cmd.fc,
                    address=cmd.address,
                    dry_run=cmd.dry_run,
                    source=cmd.source,
                    before_raw=cmd.expected_current_raw,
                    target_raw=cmd.target_raw,
                    after_raw=None,
                    details={},
                )
                return cmd

        return self._run_db(_op)

    def count_recent_live_writes(
        self,
        since_utc: datetime,
        *,
        exclude_command_id: int | None = None,
        include_queued: bool = True,
        now_utc: datetime | None = None,
    ) -> int:
        """Count live commands consuming the rolling hourly EEPROM write budget."""
        since_u = _ensure_utc(since_utc)
        now_u = _ensure_utc(now_utc) if now_utc is not None else datetime.now(UTC)

        def _op(conn: Any) -> int:
            clauses = [
                "NOT dry_run",
                "COALESCE(completed_at, created_at) >= %s",
            ]
            params: list[Any] = [since_u]
            if include_queued:
                clauses.append(
                    f"(status IN ({_LIVE_RATE_STATUSES}) AND "
                    "(status <> 'queued' OR expires_at > %s))"
                )
                params.append(now_u)
            else:
                clauses.append(
                    "status IN ('executing', 'succeeded', 'failed_verify_mismatch', "
                    "'failed_ambiguous')"
                )
            if exclude_command_id is not None:
                clauses.append("id <> %s")
                params.append(exclude_command_id)
            where_sql = " AND ".join(clauses)
            with conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) FROM control_commands WHERE {where_sql}", params)
                row = cur.fetchone()
            return int(row[0] or 0) if row is not None else 0

        return int(self._run_db(_op))

    def complete_command(
        self,
        command_id: int,
        status: CommandStatus,
        completed_at: datetime,
        *,
        pre_read_raw: bool | int | None = None,
        post_read_raw: bool | int | None = None,
        error_code: int | None = None,
        error_message: str | None = None,
        write_latency_ms: float | None = None,
        verify_latency_ms: float | None = None,
        details: dict[str, Any] | None = None,
    ) -> ControlCommandRow:
        """Persist terminal command status and append the canonical audit log event."""
        done_u = _ensure_utc(completed_at)

        def _op(conn: Any) -> ControlCommandRow:
            with conn.transaction(), conn.cursor() as cur:
                cur.execute(
                    f"""
                    UPDATE control_commands
                    SET status = %s,
                        completed_at = %s,
                        pre_read_raw = %s,
                        post_read_raw = %s,
                        error_code = %s,
                        error_message = %s,
                        write_latency_ms = %s,
                        verify_latency_ms = %s
                    WHERE id = %s
                    RETURNING {_CONTROL_COMMAND_SELECT_COLUMNS}
                    """,
                    (
                        status,
                        done_u,
                        _opt_jsonb(pre_read_raw),
                        _opt_jsonb(post_read_raw),
                        error_code,
                        error_message,
                        write_latency_ms,
                        verify_latency_ms,
                        command_id,
                    ),
                )
                row = cur.fetchone()
                if row is None:
                    raise StorageUnavailableError(f"Control command {command_id} not found")
                cmd = _control_command_row_from_db(row)

                if status in ("succeeded", "failed_verify_mismatch", "failed_ambiguous"):
                    before_raw: bool | int | None = pre_read_raw
                    after_raw: bool | int | None = post_read_raw
                elif status in (
                    "skipped_noop",
                    "dry_run_ok",
                    "failed_stale_state",
                    "failed_modbus",
                ):
                    before_raw = (
                        pre_read_raw if pre_read_raw is not None else cmd.expected_current_raw
                    )
                    after_raw = None
                else:
                    before_raw = cmd.expected_current_raw
                    after_raw = None

                merged_details: dict[str, Any] = {
                    "error_code": error_code,
                    "error_message": error_message,
                    "write_latency_ms": write_latency_ms,
                    "verify_latency_ms": verify_latency_ms,
                    **(details or {}),
                }
                _insert_audit_event_on_cur(
                    cur,
                    ts=done_u,
                    command_id=cmd.id,
                    event_type=status,  # type: ignore[arg-type]
                    register_key=cmd.register_key,
                    fc=cmd.fc,
                    address=cmd.address,
                    dry_run=cmd.dry_run,
                    source=cmd.source,
                    before_raw=before_raw,
                    target_raw=cmd.target_raw,
                    after_raw=after_raw,
                    details=merged_details,
                )
                return cmd

        return self._run_db(_op)

    def get_active_calibration(self) -> PowerCalibration:
        return self._run_db(_fetch_active_calibration)

    def query_energy(
        self,
        start: datetime,
        end: datetime,
        *,
        bucket: Literal["raw", "15m", "1h", "1d"] = "raw",
        model: Literal["vi", "direct"] | None = None,
        tz: str | None = None,
        flow_lpm: float | None = None,
        glycol_heat_cap_wh_per_l_k: float | None = None,
    ) -> EnergySummary:
        if tz is not None:
            validate_iana_timezone(tz)
        if bucket != "raw" and bucket not in _BUCKET_INTERVALS:
            raise ValueError(f"Unsupported bucket {bucket!r}; expected raw|15m|1h|1d")
        return self._run_db(
            lambda conn: _query_energy_on_conn(
                conn,
                start,
                end,
                bucket=bucket,
                model=model,
                tz=tz,
                flow_lpm=flow_lpm,
                glycol_heat_cap_wh_per_l_k=glycol_heat_cap_wh_per_l_k,
            )
        )
