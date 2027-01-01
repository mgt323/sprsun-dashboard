"""Pooled read-only TimescaleDB repository for the Phase 3 FastAPI service."""

from __future__ import annotations

import calendar
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

import psycopg
import psycopg_pool

from sprsun_monitor.config import validate_iana_timezone
from sprsun_monitor.energy.cop import evaluate_bucket_cop
from sprsun_monitor.energy.integrator import evaluate_basis_energy
from sprsun_monitor.energy.models import EnergySummary, PowerCalibration
from sprsun_monitor.energy.state import FC02_D03_DEFROST_BIT
from sprsun_monitor.storage.models import (
    ActivePowerBucketPoint,
    AuditEventType,
    AuxDeviceLiveState,
    AuxDeviceReadingRow,
    AuxHistoryBucketRow,
    AuxPollDiagnosticRow,
    CommandStatus,
    ConfigSnapshotRow,
    ControlAuditRow,
    ControlCommandRow,
    ControlQueueSummary,
    DailySignaturePoint,
    DhwHeaterEnergyStats,
    DiagnosticsBucketRow,
    DiagnosticsReport,
    DiagnosticsSummary,
    DiagnosticsTierSummary,
    EnergyCalendarBucket,
    EnergyCalendarReport,
    EnergyTemperatureProfile,
    FoulingBandStat,
    FoulingDayRow,
    LiveSnapshotData,
    PollDiagnosticRow,
    RelayBitStats,
    SettingsSnapshotData,
    StorageTimeoutError,
    StorageUnavailableError,
    TelemetryBucketRow,
    TelemetryFastRow,
    WeatherHourlyRow,
    WeatherQueryResult,
)
from sprsun_monitor.storage.repository import (
    _BASIS_AND_COUNT_COLUMNS,
    _BUCKET_INTERVALS,
    _CONTROL_AUDIT_SELECT_COLUMNS,
    _CONTROL_COMMAND_SELECT_COLUMNS,
    _LIVE_RATE_STATUSES,
    _basis_from_row,
    _bucket_end_utc,
    _control_audit_row_from_db,
    _control_command_row_from_db,
    _discharge_superheat_sql_expr,
    _ensure_utc,
    _fetch_active_calibration,
    _is_defrost_sql_expr,
    _opt_float,
    _query_energy_on_conn,
)

_TELEMETRY_BUCKET_INTERVALS: dict[str, str] = {
    "5m": "5 minutes",
    "15m": "15 minutes",
    "1h": "1 hour",
    "1d": "1 day",
}

_TELEMETRY_SELECT_COLUMNS = """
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
"""

_FC02_MASK0_BIT_COLS = ",\n    ".join(
    f"COUNT(*) FILTER (WHERE (raw_fc02_0_14_mask & (1 << {k})) <> 0) AS mask0_bit_{k}_on"
    for k in range(15)
)
_FC02_MASK178_BIT_COLS = ",\n    ".join(
    f"COUNT(*) FILTER (WHERE (raw_fc02_178_186_mask & (1 << {m})) <> 0) AS mask178_bit_{m}_on"
    for m in range(9)
)


_WEATHER_SELECT_COLUMNS = """
    ts,
    temperature_2m, relative_humidity_2m, dew_point_2m,
    cloud_cover, wind_speed_10m, precipitation, weather_code,
    shortwave_radiation, direct_radiation, diffuse_radiation,
    surface_pressure, model, fetched_at
"""

_MIN_WEATHER_HOURS_PER_DAY = 18


def _opt_int(val: Any) -> int | None:
    return int(val) if val is not None else None


def _opt_bool(val: Any) -> bool | None:
    return bool(val) if val is not None else None


def _weather_row_from_db(row: Sequence[Any]) -> WeatherHourlyRow:
    return WeatherHourlyRow(
        ts=_ensure_utc(row[0]),
        temperature_2m=_opt_float(row[1]),
        relative_humidity_2m=_opt_float(row[2]),
        dew_point_2m=_opt_float(row[3]),
        cloud_cover=_opt_float(row[4]),
        wind_speed_10m=_opt_float(row[5]),
        precipitation=_opt_float(row[6]),
        weather_code=_opt_int(row[7]),
        shortwave_radiation=_opt_float(row[8]),
        direct_radiation=_opt_float(row[9]),
        diffuse_radiation=_opt_float(row[10]),
        surface_pressure=_opt_float(row[11]),
        model=str(row[12]),
        fetched_at=_ensure_utc(row[13]) if row[13] is not None else None,
    )


def _fetch_current_weather_on_conn(conn: Any, now_utc: datetime) -> WeatherHourlyRow | None:
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_WEATHER_SELECT_COLUMNS}
                FROM weather_hourly
                WHERE ts <= %s
                ORDER BY ts DESC
                LIMIT 1
                """,
                (_ensure_utc(now_utc),),
            )
            row = cur.fetchone()
        return _weather_row_from_db(row) if row is not None else None
    except psycopg.errors.UndefinedTable:
        return None


def _telemetry_row_from_db(row: Sequence[Any]) -> TelemetryFastRow:
    return TelemetryFastRow(
        ts=_ensure_utc(row[0]),
        inlet_temp_c=_opt_float(row[1]),
        outlet_temp_c=_opt_float(row[2]),
        outdoor_temp_c=_opt_float(row[3]),
        discharge_gas_temp_c=_opt_float(row[4]),
        suction_gas_temp_c=_opt_float(row[5]),
        hot_water_temp_c=_opt_float(row[6]),
        coil_temp_c=_opt_float(row[7]),
        evaporation_temp_c=_opt_float(row[8]),
        suction_superheat_k=_opt_float(row[9]),
        discharge_pressure_bar=_opt_float(row[10]),
        suction_pressure_bar=_opt_float(row[11]),
        fan_output_pct=_opt_float(row[12]),
        pump_output_pct=_opt_float(row[13]),
        comp_req_capacity_pct=_opt_float(row[14]),
        comp_act_capacity_pct=_opt_float(row[15]),
        comp_act_speed_rps=_opt_float(row[16]),
        motor_power_kw=_opt_float(row[17]),
        motor_current_a=_opt_float(row[18]),
        dc_fan1_output_rpm=_opt_int(row[19]),
        dc_fan1_feedback_rpm=_opt_int(row[20]),
        dc_fan2_output_rpm=_opt_int(row[21]),
        dc_fan2_feedback_rpm=_opt_int(row[22]),
        motor_voltage_v=_opt_int(row[23]),
        do2_fan_low_speed=_opt_bool(row[24]),
        do6_crank_heater=_opt_bool(row[25]),
        candidates=dict(row[26] or {}),
        raw_fc02_0_14_mask=_opt_int(row[27]),
        raw_fc02_178_186_mask=_opt_int(row[28]),
        ext_power_w=_opt_float(row[29]),
        ext_energy_kwh=_opt_float(row[30]),
        interval_s=_opt_float(row[31]),
        gap_capped=bool(row[32]),
        valid_hours=float(row[33] or 0.0),
        compressor_run_hours=float(row[34] or 0.0),
        motor_kwh_raw=float(row[35] or 0.0),
        motor_vi_kvah=float(row[36] or 0.0),
        fan_on_hours=float(row[37] or 0.0),
        fan_cubic_hours=float(row[38] or 0.0),
        pump_on_hours=float(row[39] or 0.0),
        pump_cubic_hours=float(row[40] or 0.0),
        chassis_heater_hours=float(row[41] or 0.0),
        crank_heater_hours=float(row[42] or 0.0),
        backup_heater_hours=float(row[43] or 0.0),
        poll_latency_ms=float(row[44] or 0.0),
        recovered_retries=int(row[45] or 0),
        error_count=int(row[46] or 0),
    )


def _diagnostic_row_from_db(row: Sequence[Any]) -> PollDiagnosticRow:
    return PollDiagnosticRow(
        ts=_ensure_utc(row[0]),
        tier=row[1],
        ok=bool(row[2]),
        poll_latency_ms=float(row[3]),
        batches_count=int(row[4]),
        recovered_retries=int(row[5] or 0),
        error_count=int(row[6] or 0),
        errors=dict(row[7] or {}),
    )


class ReadOnlyStorageRepository:
    """Strictly read-only pooled repository used by the FastAPI query layer.

    Pool open/close lifecycle is owned exclusively by the FastAPI lifespan manager.
    """

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    def _run_db(self, fn: Callable[[Any], Any]) -> Any:
        try:
            with self._pool.connection() as conn:
                return fn(conn)
        except psycopg.errors.QueryCanceled as exc:
            raise StorageTimeoutError(f"Database query timed out: {exc}") from exc
        except psycopg.errors.UndefinedTable as exc:
            raise StorageUnavailableError("Database schema not initialized") from exc
        except (
            psycopg.OperationalError,
            psycopg.InterfaceError,
            psycopg_pool.PoolTimeout,
        ) as exc:
            raise StorageUnavailableError(f"Database operation failed: {exc}") from exc

    def ping(self) -> tuple[bool, bool]:
        """Return ``(db_ok, schema_ok)`` verifying connectivity and `telemetry_fast` presence."""

        def _op(conn: Any) -> tuple[bool, bool]:
            with conn.cursor() as cur:
                cur.execute("SELECT 1, to_regclass('public.telemetry_fast') IS NOT NULL")
                row = cur.fetchone()
            if row is None:
                return (False, False)
            return (True, bool(row[1]))

        return self._run_db(_op)

    def get_active_calibration(self) -> PowerCalibration:
        """Fetch active `power_calibration` row with fallback ordering."""
        return self._run_db(_fetch_active_calibration)

    def fetch_latest_telemetry(self) -> TelemetryFastRow | None:
        """Return the most recent `telemetry_fast` row, or None when empty."""

        def _op(conn: Any) -> TelemetryFastRow | None:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT {_TELEMETRY_SELECT_COLUMNS}
                    FROM telemetry_fast
                    ORDER BY ts DESC
                    LIMIT 1
                    """
                )
                row = cur.fetchone()
            return _telemetry_row_from_db(row) if row is not None else None

        return self._run_db(_op)

    def fetch_latest_diagnostic(
        self,
        tier: Literal["fast", "slow"] = "fast",
    ) -> PollDiagnosticRow | None:
        """Return the most recent `poll_diagnostics` row for `tier`, or None."""

        def _op(conn: Any) -> PollDiagnosticRow | None:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        ts, tier, ok, poll_latency_ms, batches_count,
                        recovered_retries, error_count, errors
                    FROM poll_diagnostics
                    WHERE tier = %s
                    ORDER BY ts DESC
                    LIMIT 1
                    """,
                    (tier,),
                )
                row = cur.fetchone()
            return _diagnostic_row_from_db(row) if row is not None else None

        return self._run_db(_op)

    def fetch_dhw_trend_samples(
        self,
        end_ts: datetime,
        *,
        window_minutes: int = 60,
    ) -> list[tuple[datetime, float | None, bool]]:
        """Fetch bounded ``(ts, hot_water_temp_c, gap_capped)`` rows for trailing DHW slope."""
        if window_minutes < 1:
            raise ValueError(f"window_minutes must be >= 1, got {window_minutes}")
        end_utc = _ensure_utc(end_ts)
        start_utc = end_utc - timedelta(minutes=window_minutes)

        def _op(conn: Any) -> list[tuple[datetime, float | None, bool]]:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT ts, hot_water_temp_c, gap_capped
                    FROM telemetry_fast
                    WHERE ts >= %s AND ts <= %s
                    ORDER BY ts ASC
                    """,
                    (start_utc, end_utc),
                )
                return [
                    (_ensure_utc(row[0]), _opt_float(row[1]), bool(row[2]))
                    for row in cur.fetchall()
                ]

        return self._run_db(_op)

    def query_telemetry_raw(self, start: datetime, end: datetime) -> list[TelemetryFastRow]:
        """Fetch raw `telemetry_fast` rows in ``[start, end)`` ordered ascending by timestamp."""
        start_utc = _ensure_utc(start)
        end_utc = _ensure_utc(end)

        def _op(conn: Any) -> list[TelemetryFastRow]:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT {_TELEMETRY_SELECT_COLUMNS}
                    FROM telemetry_fast
                    WHERE ts >= %s AND ts < %s
                    ORDER BY ts ASC
                    """,
                    (start_utc, end_utc),
                )
                return [_telemetry_row_from_db(row) for row in cur.fetchall()]

        return self._run_db(_op)

    def query_telemetry_bucketed(
        self,
        start: datetime,
        end: datetime,
        bucket: Literal["5m", "15m", "1h", "1d"],
        *,
        tz: str | None = None,
    ) -> list[TelemetryBucketRow]:
        """Fetch downsampled telemetry with averaged probes, basis sums, and FC02 duty cycles."""
        if bucket not in _TELEMETRY_BUCKET_INTERVALS:
            raise ValueError(f"Unsupported telemetry bucket {bucket!r}; expected 5m|15m|1h|1d")
        validated_tz = validate_iana_timezone(tz) if tz is not None else None
        pg_interval = _TELEMETRY_BUCKET_INTERVALS[bucket]
        start_utc = _ensure_utc(start)
        end_utc = _ensure_utc(end)

        def _op(conn: Any) -> list[TelemetryBucketRow]:
            use_local_day = bucket == "1d" and validated_tz is not None
            bucket_expr = (
                "time_bucket(%s::interval, ts, %s)"
                if use_local_day
                else "time_bucket(%s::interval, ts)"
            )
            params: tuple[Any, ...] = (
                (pg_interval, validated_tz, start_utc, end_utc)
                if use_local_day
                else (pg_interval, start_utc, end_utc)
            )
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        {bucket_expr} AS bucket_start,
                        AVG(inlet_temp_c),
                        AVG(outlet_temp_c),
                        AVG(outdoor_temp_c),
                        AVG(hot_water_temp_c),
                        AVG(coil_temp_c),
                        AVG(discharge_gas_temp_c),
                        AVG(suction_gas_temp_c),
                        AVG(evaporation_temp_c),
                        AVG(suction_superheat_k),
                        AVG(discharge_pressure_bar),
                        AVG(suction_pressure_bar),
                        AVG(comp_act_speed_rps),
                        AVG(comp_req_capacity_pct),
                        AVG(comp_act_capacity_pct),
                        AVG(COALESCE(NULLIF(dc_fan2_feedback_rpm, 0), dc_fan1_feedback_rpm, 0)),
                        AVG(pump_output_pct),
                        AVG(ext_power_w),
                        {_BASIS_AND_COUNT_COLUMNS},
                        COUNT(raw_fc02_0_14_mask) AS mask0_n,
                        {_FC02_MASK0_BIT_COLS},
                        COUNT(raw_fc02_178_186_mask) AS mask178_n,
                        {_FC02_MASK178_BIT_COLS}
                    FROM telemetry_fast
                    WHERE ts >= %s AND ts < %s
                    GROUP BY 1
                    ORDER BY 1
                    """,
                    params,
                )
                rows = list(cur.fetchall())

            out: list[TelemetryBucketRow] = []
            for row in rows:
                b_start = _ensure_utc(row[0])
                b_end = _bucket_end_utc(b_start, bucket, validated_tz)
                basis = _basis_from_row(row, offset=18)
                sample_count = int(row[29] or 0)
                gap_capped_count = int(row[30] or 0)

                fc02_bits: dict[int, RelayBitStats] = {}
                mask0_n = int(row[31] or 0)
                for k in range(15):
                    on_count = int(row[32 + k] or 0)
                    if mask0_n == 0:
                        fc02_bits[k] = RelayBitStats(duty_pct=None, any_active=False)
                    else:
                        fc02_bits[k] = RelayBitStats(
                            duty_pct=round(100.0 * on_count / mask0_n, 2),
                            any_active=on_count > 0,
                        )

                mask178_n = int(row[47] or 0)
                for m in range(9):
                    addr = 178 + m
                    on_count = int(row[48 + m] or 0)
                    if mask178_n == 0:
                        fc02_bits[addr] = RelayBitStats(duty_pct=None, any_active=False)
                    else:
                        fc02_bits[addr] = RelayBitStats(
                            duty_pct=round(100.0 * on_count / mask178_n, 2),
                            any_active=on_count > 0,
                        )

                out.append(
                    TelemetryBucketRow(
                        bucket_start=b_start,
                        bucket_end=b_end,
                        inlet_temp_c=_opt_float(row[1]),
                        outlet_temp_c=_opt_float(row[2]),
                        outdoor_temp_c=_opt_float(row[3]),
                        hot_water_temp_c=_opt_float(row[4]),
                        coil_temp_c=_opt_float(row[5]),
                        discharge_gas_temp_c=_opt_float(row[6]),
                        suction_gas_temp_c=_opt_float(row[7]),
                        evaporation_temp_c=_opt_float(row[8]),
                        suction_superheat_k=_opt_float(row[9]),
                        discharge_pressure_bar=_opt_float(row[10]),
                        suction_pressure_bar=_opt_float(row[11]),
                        comp_act_speed_rps=_opt_float(row[12]),
                        comp_req_capacity_pct=_opt_float(row[13]),
                        comp_act_capacity_pct=_opt_float(row[14]),
                        fan_rpm=_opt_float(row[15]),
                        pump_output_pct=_opt_float(row[16]),
                        ext_power_w=_opt_float(row[17]),
                        basis=basis,
                        sample_count=sample_count,
                        gap_capped_count=gap_capped_count,
                        fc02_bits=fc02_bits,
                    )
                )
            return out

        return self._run_db(_op)

    def fetch_current_weather(self, now_utc: datetime) -> WeatherHourlyRow | None:
        """Return the nearest hourly weather row with `ts <= now_utc`, or None if missing."""
        return self._run_db(lambda conn: _fetch_current_weather_on_conn(conn, now_utc))

    def query_weather(
        self,
        start: datetime,
        end: datetime,
        *,
        now_utc: datetime,
        include_forecast: bool = True,
        forecast_hours: int = 48,
    ) -> WeatherQueryResult:
        """Fetch current, history, and optional forecast weather rows on one pool checkout."""
        if not (1 <= forecast_hours <= 168):
            raise ValueError(f"forecast_hours must be within 1..168, got {forecast_hours}")
        start_utc = _ensure_utc(start)
        end_utc = _ensure_utc(end)
        now_u = _ensure_utc(now_utc)
        history_end = min(end_utc, now_u)
        forecast_end = now_u + timedelta(hours=forecast_hours)

        def _op(conn: Any) -> WeatherQueryResult:
            try:
                current = _fetch_current_weather_on_conn(conn, now_u)
                history: list[WeatherHourlyRow] = []
                forecast: list[WeatherHourlyRow] = []
                with conn.cursor() as cur:
                    if start_utc <= history_end:
                        cur.execute(
                            f"""
                            SELECT {_WEATHER_SELECT_COLUMNS}
                            FROM weather_hourly
                            WHERE ts >= %s AND ts < %s AND ts <= %s
                            ORDER BY ts ASC
                            """,
                            (start_utc, end_utc, now_u),
                        )
                        history = [_weather_row_from_db(r) for r in cur.fetchall()]
                    if include_forecast:
                        cur.execute(
                            f"""
                            SELECT {_WEATHER_SELECT_COLUMNS}
                            FROM weather_hourly
                            WHERE ts > %s AND ts <= %s
                            ORDER BY ts ASC
                            """,
                            (now_u, forecast_end),
                        )
                        forecast = [_weather_row_from_db(r) for r in cur.fetchall()]
                return WeatherQueryResult(current=current, history=history, forecast=forecast)
            except psycopg.errors.UndefinedTable:
                return WeatherQueryResult()

        return self._run_db(_op)

    def fetch_live_snapshot(self, now_utc: datetime) -> LiveSnapshotData:
        """Fetch all `/api/v1/live` inputs on a single consolidated pool checkout."""
        now_u = _ensure_utc(now_utc)

        def _op(conn: Any) -> LiveSnapshotData:
            cal = _fetch_active_calibration(conn)
            latest_telemetry: TelemetryFastRow | None = None
            dhw_samples: list[tuple[datetime, float | None, bool]] = []
            latest_diag: PollDiagnosticRow | None = None

            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT {_TELEMETRY_SELECT_COLUMNS}
                    FROM telemetry_fast
                    ORDER BY ts DESC
                    LIMIT 1
                    """
                )
                t_row = cur.fetchone()
                if t_row is not None:
                    latest_telemetry = _telemetry_row_from_db(t_row)
                    start_dhw = latest_telemetry.ts - timedelta(minutes=60)
                    cur.execute(
                        """
                        SELECT ts, hot_water_temp_c, gap_capped
                        FROM telemetry_fast
                        WHERE ts >= %s AND ts <= %s
                        ORDER BY ts ASC
                        """,
                        (start_dhw, latest_telemetry.ts),
                    )
                    dhw_samples = [
                        (_ensure_utc(r[0]), _opt_float(r[1]), bool(r[2]))
                        for r in cur.fetchall()
                    ]
                    cur.execute(
                        """
                        SELECT
                            ts, tier, ok, poll_latency_ms, batches_count,
                            recovered_retries, error_count, errors
                        FROM poll_diagnostics
                        WHERE tier = 'fast'
                        ORDER BY ts DESC
                        LIMIT 1
                        """
                    )
                    d_row = cur.fetchone()
                    if d_row is not None:
                        latest_diag = _diagnostic_row_from_db(d_row)

            current_weather = _fetch_current_weather_on_conn(conn, now_u)
            return LiveSnapshotData(
                calibration=cal,
                latest_telemetry=latest_telemetry,
                dhw_trend_samples=dhw_samples,
                latest_diagnostic=latest_diag,
                current_weather=current_weather,
            )

        return self._run_db(_op)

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
        """Query energy summary executing calibration + energy SQL on a single pool checkout."""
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

    def query_fouling_daily(
        self,
        start: datetime,
        end: datetime,
        raw_bands: Sequence[tuple[str, float, float]],
        *,
        model: Literal["vi", "direct"],
        tz: str,
        min_samples: int = 10,
    ) -> list[FoulingDayRow]:
        """Compute daily steady-state median ΔT (`B2 - B1`) segmented by raw load bands."""
        validated_tz = validate_iana_timezone(tz)
        if model not in ("vi", "direct"):
            raise ValueError(f"Unsupported compressor power model: {model!r}")
        if min_samples < 1:
            raise ValueError(f"min_samples must be >= 1, got {min_samples}")
        if not raw_bands:
            raise ValueError("raw_bands must not be empty")

        start_utc = _ensure_utc(start)
        end_utc = _ensure_utc(end)
        lookback_start_utc = start_utc - timedelta(minutes=3)
        d03_bit = FC02_D03_DEFROST_BIT
        is_defrost_sql = _is_defrost_sql_expr(d03_bit)
        raw_load_expr = (
            "motor_power_kw" if model == "direct" else "(motor_voltage_v * motor_current_a)"
        )

        band_select_parts: list[str] = []
        band_params: list[float] = []
        for idx, (_band_id, low_raw, high_raw) in enumerate(raw_bands):
            band_select_parts.append(
                f"COUNT(*) FILTER (WHERE raw_load >= %s AND raw_load < %s) AS band_{idx}_n,\n"
                f"    PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY delta_t_c)\n"
                f"        FILTER (WHERE raw_load >= %s AND raw_load < %s) AS band_{idx}_median_dt"
            )
            band_params.extend([low_raw, high_raw, low_raw, high_raw])

        bands_sql = ",\n    ".join(band_select_parts)
        sql = f"""
            WITH windowed AS (
                SELECT
                    ts,
                    inlet_temp_c,
                    outlet_temp_c,
                    outdoor_temp_c,
                    hot_water_temp_c,
                    comp_act_speed_rps,
                    motor_voltage_v,
                    pump_output_pct,
                    dc_fan1_feedback_rpm,
                    dc_fan2_feedback_rpm,
                    {raw_load_expr} AS raw_load,
                    BOOL_OR({is_defrost_sql}) OVER (
                        ORDER BY ts
                        RANGE BETWEEN INTERVAL '3 minutes' PRECEDING AND CURRENT ROW
                    ) AS recent_defrost
                FROM telemetry_fast
                WHERE ts >= %s AND ts < %s
                  AND (
                      comp_act_speed_rps > 0
                      OR (COALESCE(raw_fc02_0_14_mask, 0) & (1 << {d03_bit})) <> 0
                  )
            ),
            steady AS (
                SELECT
                    time_bucket('1 day', ts, %s) AS day_start,
                    (outlet_temp_c - inlet_temp_c) AS delta_t_c,
                    outdoor_temp_c,
                    raw_load
                FROM windowed
                WHERE ts >= %s AND ts < %s
                  AND NOT COALESCE(recent_defrost, FALSE)
                  AND comp_act_speed_rps > 0
                  AND motor_voltage_v > 0
                  AND pump_output_pct > 0
                  AND COALESCE(NULLIF(dc_fan2_feedback_rpm, 0), dc_fan1_feedback_rpm, 0) > 0
                  AND outlet_temp_c > inlet_temp_c
                  AND outlet_temp_c >= hot_water_temp_c - 0.5
            )
            SELECT
                day_start,
                AVG(outdoor_temp_c) AS avg_outdoor_temp_c,
                {bands_sql}
            FROM steady
            GROUP BY 1
            ORDER BY 1
        """
        params: list[Any] = [
            lookback_start_utc,
            end_utc,
            validated_tz,
            start_utc,
            end_utc,
            *band_params,
        ]

        def _op(conn: Any) -> list[FoulingDayRow]:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                rows = list(cur.fetchall())

            out: list[FoulingDayRow] = []
            for row in rows:
                band_stats: dict[str, FoulingBandStat] = {}
                for idx, (band_id, low_raw, high_raw) in enumerate(raw_bands):
                    count = int(row[2 + 2 * idx] or 0)
                    raw_median = _opt_float(row[3 + 2 * idx])
                    masked_median = (
                        None if (count < min_samples or high_raw <= low_raw) else raw_median
                    )
                    band_stats[band_id] = FoulingBandStat(
                        median_delta_t_c=masked_median,
                        sample_count=count,
                    )
                out.append(
                    FoulingDayRow(
                        day_start=_ensure_utc(row[0]),
                        avg_outdoor_temp_c=_opt_float(row[1]),
                        bands=band_stats,
                    )
                )
            return out

        return self._run_db(_op)

    def query_energy_temperature_profile(
        self,
        start: datetime,
        end: datetime,
        *,
        model: Literal["vi", "direct"] | None = None,
        tz: str,
        flow_lpm: float | None = None,
        glycol_heat_cap_wh_per_l_k: float | None = None,
        now_utc: datetime | None = None,
    ) -> EnergyTemperatureProfile:
        """Query clean active-heating power buckets and 1d energy signature in one checkout."""
        validated_tz = validate_iana_timezone(tz)
        if model is not None and model not in ("vi", "direct"):
            raise ValueError(f"Unsupported compressor power model: {model!r}")

        start_utc = _ensure_utc(start)
        end_utc = _ensure_utc(end)
        effective_now_utc = _ensure_utc(now_utc) if now_utc is not None else datetime.now(UTC)
        span = end_utc - start_utc
        if span <= timedelta(days=7):
            bucket_size: Literal["15m", "1h"] = "15m"
            pg_interval = "15 minutes"
            min_samples = 5
        else:
            bucket_size = "1h"
            pg_interval = "1 hour"
            min_samples = 10

        active_lookback_utc = start_utc - timedelta(minutes=3)
        daily_end_utc = end_utc
        daily_start_utc = min(start_utc, end_utc - timedelta(days=30))
        if (daily_end_utc - daily_start_utc) > timedelta(days=400):
            daily_start_utc = daily_end_utc - timedelta(days=400)
        daily_lookback_utc = daily_start_utc - timedelta(minutes=10)

        d03_bit = FC02_D03_DEFROST_BIT
        is_defrost_sql = _is_defrost_sql_expr(d03_bit)
        superheat_sql = _discharge_superheat_sql_expr()

        active_sql = f"""
            WITH windowed AS (
                SELECT
                    ts,
                    outdoor_temp_c,
                    inlet_temp_c,
                    comp_act_speed_rps,
                    motor_voltage_v,
                    valid_hours,
                    compressor_run_hours,
                    motor_kwh_raw,
                    motor_vi_kvah,
                    fan_on_hours,
                    fan_cubic_hours,
                    pump_on_hours,
                    pump_cubic_hours,
                    chassis_heater_hours,
                    crank_heater_hours,
                    backup_heater_hours,
                    gap_capped,
                    MAX(CASE WHEN {is_defrost_sql} THEN ts END) OVER (
                        ORDER BY ts
                    ) AS last_defrost_ts
                FROM telemetry_fast
                WHERE ts >= %s AND ts < %s
                  AND (
                      comp_act_speed_rps > 0
                      OR (COALESCE(raw_fc02_0_14_mask, 0) & (1 << {d03_bit})) <> 0
                  )
            )
            SELECT
                time_bucket(%s::interval, ts) AS bucket_start,
                {_BASIS_AND_COUNT_COLUMNS},
                AVG(outdoor_temp_c),
                AVG(inlet_temp_c),
                AVG(comp_act_speed_rps)
            FROM windowed
            WHERE ts >= %s AND ts < %s
              AND comp_act_speed_rps > 0
              AND motor_voltage_v > 0
              AND (last_defrost_ts IS NULL OR ts > last_defrost_ts + INTERVAL '3 minutes')
            GROUP BY 1
            HAVING COUNT(*) >= %s
               AND COALESCE(SUM(valid_hours), 0.0) > 0.0
               AND AVG(outdoor_temp_c) IS NOT NULL
            ORDER BY 1
        """

        daily_sql = f"""
            WITH base AS (
                SELECT
                    ts,
                    inlet_temp_c,
                    outlet_temp_c,
                    outdoor_temp_c,
                    hot_water_temp_c,
                    discharge_gas_temp_c,
                    evaporation_temp_c,
                    comp_act_speed_rps,
                    motor_voltage_v,
                    pump_output_pct,
                    {superheat_sql} AS discharge_superheat_k,
                    interval_s,
                    gap_capped,
                    valid_hours,
                    compressor_run_hours,
                    motor_kwh_raw,
                    motor_vi_kvah,
                    fan_on_hours,
                    fan_cubic_hours,
                    pump_on_hours,
                    pump_cubic_hours,
                    chassis_heater_hours,
                    crank_heater_hours,
                    backup_heater_hours,
                    {is_defrost_sql} AS is_defrost
                FROM telemetry_fast
                WHERE ts >= %s AND ts < %s
            ),
            tagged AS (
                SELECT
                    ts,
                    inlet_temp_c,
                    outlet_temp_c,
                    outdoor_temp_c,
                    hot_water_temp_c,
                    discharge_gas_temp_c,
                    evaporation_temp_c,
                    comp_act_speed_rps,
                    motor_voltage_v,
                    pump_output_pct,
                    discharge_superheat_k,
                    interval_s,
                    gap_capped,
                    valid_hours,
                    compressor_run_hours,
                    motor_kwh_raw,
                    motor_vi_kvah,
                    fan_on_hours,
                    fan_cubic_hours,
                    pump_on_hours,
                    pump_cubic_hours,
                    chassis_heater_hours,
                    crank_heater_hours,
                    backup_heater_hours,
                    is_defrost,
                    MAX(CASE WHEN is_defrost THEN ts END) OVER (
                        ORDER BY ts
                    ) AS last_defrost_ts,
                    MAX(CASE WHEN is_defrost THEN ts END) OVER (
                        ORDER BY ts
                        ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                    ) AS prev_defrost_ts
                FROM base
            )
            SELECT
                time_bucket('1 day', ts, %s) AS day_start,
                {_BASIS_AND_COUNT_COLUMNS},
                AVG(outdoor_temp_c) FILTER (
                    WHERE last_defrost_ts IS NULL OR ts > last_defrost_ts + INTERVAL '3 minutes'
                ) AS clean_outdoor_temp_c,
                COUNT(*) FILTER (
                    WHERE is_defrost
                      AND (
                          prev_defrost_ts IS NULL
                          OR ts > prev_defrost_ts + INTERVAL '10 minutes'
                      )
                ) AS defrost_count,
                COALESCE(
                    SUM(COALESCE(interval_s, 0.0)) FILTER (WHERE is_defrost AND NOT gap_capped),
                    0.0
                ) / 60.0 AS defrost_minutes,
                COALESCE(
                    SUM((outlet_temp_c - inlet_temp_c) * valid_hours) FILTER (
                        WHERE NOT gap_capped
                          AND comp_act_speed_rps > 0
                          AND pump_output_pct > 0
                          AND outlet_temp_c IS NOT NULL
                          AND inlet_temp_c IS NOT NULL
                    ),
                    0.0
                ) AS net_delta_t_hours,
                COALESCE(
                    SUM((outlet_temp_c - inlet_temp_c) * valid_hours) FILTER (
                        WHERE NOT gap_capped
                          AND comp_act_speed_rps > 0
                          AND motor_voltage_v > 0
                          AND pump_output_pct > 0
                          AND NOT is_defrost
                          AND outlet_temp_c IS NOT NULL
                          AND inlet_temp_c IS NOT NULL
                          AND outlet_temp_c > inlet_temp_c
                          AND (hot_water_temp_c IS NULL OR outlet_temp_c >= hot_water_temp_c - 0.5)
                    ),
                    0.0
                ) AS heating_only_delta_t_hours,
                AVG(
                    ((discharge_gas_temp_c - discharge_superheat_k) + 273.15)
                    / NULLIF(
                        (discharge_gas_temp_c - discharge_superheat_k) - evaporation_temp_c,
                        0.0
                    )
                ) FILTER (
                    WHERE comp_act_speed_rps > 0
                      AND motor_voltage_v > 0
                      AND NOT is_defrost
                      AND (last_defrost_ts IS NULL OR ts > last_defrost_ts + INTERVAL '3 minutes')
                      AND discharge_gas_temp_c IS NOT NULL
                      AND evaporation_temp_c IS NOT NULL
                      AND discharge_superheat_k BETWEEN 0.0 AND 80.0
                      AND (
                          (discharge_gas_temp_c - discharge_superheat_k) - evaporation_temp_c
                      ) >= 5.0
                ) AS avg_cop_carnot
            FROM tagged
            WHERE ts >= %s AND ts < %s
            GROUP BY 1
            ORDER BY 1
        """

        def _op(conn: Any) -> EnergyTemperatureProfile:
            cal = _fetch_active_calibration(conn)
            selected_model: Literal["vi", "direct"] = model or cal.default_comp_model
            resolved_flow = flow_lpm if flow_lpm is not None else cal.estimated_flow_lpm
            resolved_heat_cap = (
                glycol_heat_cap_wh_per_l_k
                if glycol_heat_cap_wh_per_l_k is not None
                else cal.glycol_heat_cap_wh_per_l_k
            )

            with conn.cursor() as cur:
                cur.execute(
                    active_sql,
                    (
                        active_lookback_utc,
                        end_utc,
                        pg_interval,
                        start_utc,
                        end_utc,
                        min_samples,
                    ),
                )
                active_rows = list(cur.fetchall())

                cur.execute(
                    daily_sql,
                    (
                        daily_lookback_utc,
                        daily_end_utc,
                        validated_tz,
                        daily_start_utc,
                        daily_end_utc,
                    ),
                )
                daily_rows = list(cur.fetchall())

            weather_by_day: dict[datetime, tuple[int, float | None, float | None, float | None]] = (
                {}
            )
            if daily_rows:
                min_day_start_utc = min(_ensure_utc(r[0]) for r in daily_rows)
                weather_end_utc = min(daily_end_utc, effective_now_utc)
                if min_day_start_utc < weather_end_utc:
                    try:
                        with conn.cursor() as cur:
                            cur.execute(
                                """
                                SELECT
                                    time_bucket('1 day', ts, %s) AS day_start,
                                    COUNT(temperature_2m),
                                    AVG(temperature_2m),
                                    AVG(relative_humidity_2m),
                                    AVG(shortwave_radiation)
                                FROM weather_hourly
                                WHERE ts >= %s AND ts < %s
                                GROUP BY 1
                                """,
                                (validated_tz, min_day_start_utc, weather_end_utc),
                            )
                            for w_row in cur.fetchall():
                                w_day = _ensure_utc(w_row[0])
                                weather_by_day[w_day] = (
                                    int(w_row[1] or 0),
                                    _opt_float(w_row[2]),
                                    _opt_float(w_row[3]),
                                    _opt_float(w_row[4]),
                                )
                    except psycopg.errors.UndefinedTable:
                        weather_by_day = {}

            active_points: list[ActivePowerBucketPoint] = []
            for row in active_rows:
                basis = _basis_from_row(row, offset=1)
                sample_count = int(row[12] or 0)
                clean_b3 = _opt_float(row[14])
                if basis.valid_hours <= 0.0 or clean_b3 is None:
                    continue
                energy = evaluate_basis_energy(basis, cal)
                total_kwh = (
                    energy.total_kwh_vi if selected_model == "vi" else energy.total_kwh_direct
                )
                comp_kwh = energy.comp_kwh_vi if selected_model == "vi" else energy.comp_kwh_direct
                active_points.append(
                    ActivePowerBucketPoint(
                        bucket_start=_ensure_utc(row[0]),
                        clean_outdoor_temp_c=round(clean_b3, 2),
                        avg_inlet_temp_c=(
                            round(v, 2) if (v := _opt_float(row[15])) is not None else None
                        ),
                        avg_comp_speed_rps=(
                            round(v, 2) if (v := _opt_float(row[16])) is not None else None
                        ),
                        avg_total_kw=round(total_kwh / basis.valid_hours, 3),
                        avg_comp_kw=round(comp_kwh / basis.valid_hours, 3),
                        sample_count=sample_count,
                    )
                )

            daily_points: list[DailySignaturePoint] = []
            for row in daily_rows:
                day_start = _ensure_utc(row[0])
                day_end = _bucket_end_utc(day_start, "1d", validated_tz)
                expected_hours = (day_end - day_start).total_seconds() / 3600.0
                basis = _basis_from_row(row, offset=1)
                coverage_pct = (
                    round(min(100.0, (basis.valid_hours / expected_hours) * 100.0), 1)
                    if expected_hours > 0.0
                    else 0.0
                )
                energy = evaluate_basis_energy(basis, cal)
                total_kwh = (
                    energy.total_kwh_vi if selected_model == "vi" else energy.total_kwh_direct
                )
                comp_kwh = energy.comp_kwh_vi if selected_model == "vi" else energy.comp_kwh_direct
                clean_b3 = _opt_float(row[14])

                cop_metrics = evaluate_bucket_cop(
                    valid_hours=basis.valid_hours,
                    net_delta_t_hours=float(row[17] or 0.0),
                    heating_only_delta_t_hours=float(row[18] or 0.0),
                    total_elec_kwh=total_kwh,
                    avg_cop_carnot=_opt_float(row[19]),
                    flow_lpm=resolved_flow,
                    glycol_heat_cap_wh_per_l_k=resolved_heat_cap,
                )

                weather_entry = weather_by_day.get(day_start)
                if weather_entry is not None and weather_entry[0] >= _MIN_WEATHER_HOURS_PER_DAY:
                    _, w_temp, w_rh, w_solar = weather_entry
                    weather_temp_c = round(w_temp, 2) if w_temp is not None else None
                    weather_rh_pct = round(w_rh, 1) if w_rh is not None else None
                    weather_solar_wm2 = round(w_solar, 1) if w_solar is not None else None
                    outdoor_temp_source: Literal["open_meteo", "b3_clean"] = "open_meteo"
                else:
                    weather_temp_c = None
                    weather_rh_pct = None
                    weather_solar_wm2 = None
                    outdoor_temp_source = "b3_clean"

                daily_points.append(
                    DailySignaturePoint(
                        day_start=day_start,
                        coverage_pct=coverage_pct,
                        is_complete=coverage_pct >= 80.0,
                        clean_outdoor_temp_c=round(clean_b3, 2) if clean_b3 is not None else None,
                        total_kwh=round(total_kwh, 3),
                        comp_kwh=round(comp_kwh, 3),
                        comp_run_hours=round(basis.compressor_run_hours, 2),
                        defrost_count=int(row[15] or 0),
                        defrost_minutes=round(float(row[16] or 0.0), 1),
                        weather_temp_c=weather_temp_c,
                        weather_rh_pct=weather_rh_pct,
                        weather_solar_wm2=weather_solar_wm2,
                        outdoor_temp_source=outdoor_temp_source,
                        est_thermal_kwh_net=cop_metrics.est_thermal_kwh_net,
                        est_thermal_kwh_heating_only=cop_metrics.est_thermal_kwh_heating_only,
                        est_scop=cop_metrics.est_scop,
                        avg_cop_carnot=cop_metrics.avg_cop_carnot,
                    )
                )

            return EnergyTemperatureProfile(
                start=start_utc,
                end=end_utc,
                daily_start=daily_start_utc,
                daily_end=daily_end_utc,
                tz=validated_tz,
                model=selected_model,
                bucket_size=bucket_size,
                active_power=active_points,
                daily_signature=daily_points,
            )

        return self._run_db(_op)

    def query_energy_calendar(
        self,
        *,
        mode: Literal["month", "year"],
        year: int,
        month: int | None = None,
        model: Literal["vi", "direct"] | None = None,
        tz: str,
        now_utc: datetime | None = None,
    ) -> EnergyCalendarReport:
        """Query DST-safe calendar month (days 1..31) or year (months 1..12) energy & temp."""
        validated_tz = validate_iana_timezone(tz)
        tz_obj = ZoneInfo(validated_tz)
        effective_now_utc = _ensure_utc(now_utc) if now_utc is not None else datetime.now(UTC)
        current_local_year = effective_now_utc.astimezone(tz_obj).year

        if mode == "month":
            if month is None or not (1 <= month <= 12):
                raise ValueError(f"month must be 1..12 in month mode; got {month!r}")
            slot_count = calendar.monthrange(year, month)[1]
            local_start = datetime(year, month, 1, 0, 0, tzinfo=tz_obj)
            end_year = year + (1 if month == 12 else 0)
            end_month = 1 if month == 12 else month + 1
            local_end = datetime(end_year, end_month, 1, 0, 0, tzinfo=tz_obj)
            extract_part = "DAY"
            resolved_month: int | None = month
        else:
            slot_count = 12
            local_start = datetime(year, 1, 1, 0, 0, tzinfo=tz_obj)
            local_end = datetime(year + 1, 1, 1, 0, 0, tzinfo=tz_obj)
            extract_part = "MONTH"
            resolved_month = None

        start_utc = local_start.astimezone(UTC)
        end_utc = local_end.astimezone(UTC)
        weather_end_utc = min(end_utc, effective_now_utc)
        defrost_expr = _is_defrost_sql_expr(FC02_D03_DEFROST_BIT)

        telemetry_sql = f"""
            SELECT
                EXTRACT({extract_part} FROM ts AT TIME ZONE %s)::int AS slot_idx,
                {_BASIS_AND_COUNT_COLUMNS},
                AVG(outdoor_temp_c) FILTER (WHERE NOT ({defrost_expr})) AS clean_outdoor_temp_c
            FROM telemetry_fast
            WHERE ts >= %s AND ts < %s
            GROUP BY 1
            ORDER BY 1
        """

        weather_sql = f"""
            SELECT
                EXTRACT({extract_part} FROM ts AT TIME ZONE %s)::int AS slot_idx,
                COUNT(temperature_2m),
                AVG(temperature_2m)
            FROM weather_hourly
            WHERE ts >= %s AND ts < %s
            GROUP BY 1
            ORDER BY 1
        """

        def _op(conn: Any) -> EnergyCalendarReport:
            cal = _fetch_active_calibration(conn)
            selected_model: Literal["vi", "direct"] = model or cal.default_comp_model

            years_set: set[int] = {year, current_local_year}
            with conn.cursor() as cur:
                cur.execute("SELECT MIN(ts), MAX(ts) FROM telemetry_fast")
                bounds_row = cur.fetchone()
                if bounds_row and bounds_row[0] is not None and bounds_row[1] is not None:
                    min_y = _ensure_utc(bounds_row[0]).astimezone(tz_obj).year
                    max_y = _ensure_utc(bounds_row[1]).astimezone(tz_obj).year
                    for y in range(min_y, max(max_y, current_local_year) + 1):
                        years_set.add(y)

                cur.execute(telemetry_sql, (validated_tz, start_utc, end_utc))
                tel_by_slot: dict[int, Sequence[Any]] = {
                    int(r[0]): r for r in cur.fetchall() if r[0] is not None
                }

            weather_by_slot: dict[int, tuple[int, float | None]] = {}
            if start_utc < weather_end_utc:
                try:
                    with conn.cursor() as cur:
                        cur.execute(weather_sql, (validated_tz, start_utc, weather_end_utc))
                        for w_row in cur.fetchall():
                            if w_row[0] is not None:
                                weather_by_slot[int(w_row[0])] = (
                                    int(w_row[1] or 0),
                                    _opt_float(w_row[2]),
                                )
                except psycopg.errors.UndefinedTable:
                    weather_by_slot = {}

            buckets: list[EnergyCalendarBucket] = []
            total_kwh_sum = 0.0
            weighted_temp_sum = 0.0
            weighted_temp_w = 0.0
            plain_temps: list[float] = []

            for idx in range(1, slot_count + 1):
                if mode == "month":
                    assert resolved_month is not None
                    p_local_start = datetime(year, resolved_month, idx, 0, 0, tzinfo=tz_obj)
                    if idx < slot_count:
                        p_local_end = datetime(year, resolved_month, idx + 1, 0, 0, tzinfo=tz_obj)
                    else:
                        p_local_end = local_end
                else:
                    p_local_start = datetime(year, idx, 1, 0, 0, tzinfo=tz_obj)
                    if idx < 12:
                        p_local_end = datetime(year, idx + 1, 1, 0, 0, tzinfo=tz_obj)
                    else:
                        p_local_end = local_end

                p_start_utc = p_local_start.astimezone(UTC)
                p_end_utc = p_local_end.astimezone(UTC)
                expected_hours = max(1e-9, (p_end_utc - p_start_utc).total_seconds() / 3600.0)

                tel_row = tel_by_slot.get(idx)
                sample_count = 0
                valid_hours = 0.0
                bucket_kwh: float | None = None
                coverage_pct = 0.0
                b3_clean: float | None = None

                if tel_row is not None:
                    basis = _basis_from_row(tel_row, offset=1)
                    sample_count = int(tel_row[12] or 0)
                    valid_hours = basis.valid_hours
                    b3_clean = _opt_float(tel_row[14])
                    if sample_count > 0:
                        energy = evaluate_basis_energy(basis, cal)
                        raw_kwh = (
                            energy.total_kwh_vi
                            if selected_model == "vi"
                            else energy.total_kwh_direct
                        )
                        bucket_kwh = round(raw_kwh, 3)
                        total_kwh_sum += raw_kwh
                        coverage_pct = round(min(100.0, (valid_hours / expected_hours) * 100.0), 1)

                w_entry = weather_by_slot.get(idx)
                w_count = w_entry[0] if w_entry is not None else 0
                w_temp = w_entry[1] if w_entry is not None else None
                min_w = (
                    max(1, min(12, int(valid_hours * 0.5)))
                    if mode == "month"
                    else max(12, int(valid_hours * 0.5))
                )

                outdoor_temp_c: float | None = None
                outdoor_source: Literal["open_meteo", "b3_clean"] | None = None
                if w_temp is not None and (w_count >= min_w or (b3_clean is None and w_count >= 1)):
                    outdoor_temp_c = round(w_temp, 2)
                    outdoor_source = "open_meteo"
                elif b3_clean is not None:
                    outdoor_temp_c = round(b3_clean, 2)
                    outdoor_source = "b3_clean"

                if outdoor_temp_c is not None:
                    plain_temps.append(outdoor_temp_c)
                    if valid_hours > 0.0:
                        weighted_temp_sum += outdoor_temp_c * valid_hours
                        weighted_temp_w += valid_hours

                buckets.append(
                    EnergyCalendarBucket(
                        index=idx,
                        period_start=p_start_utc,
                        total_kwh=bucket_kwh,
                        avg_outdoor_temp_c=outdoor_temp_c,
                        outdoor_temp_source=outdoor_source,
                        coverage_pct=coverage_pct,
                        valid_hours=round(valid_hours, 2),
                        sample_count=sample_count,
                    )
                )

            if weighted_temp_w > 0.0:
                avg_outdoor_summary: float | None = round(weighted_temp_sum / weighted_temp_w, 2)
            elif plain_temps:
                avg_outdoor_summary = round(sum(plain_temps) / len(plain_temps), 2)
            else:
                avg_outdoor_summary = None

            return EnergyCalendarReport(
                mode=mode,
                year=year,
                month=resolved_month,
                tz=validated_tz,
                model=selected_model,
                available_years=sorted(years_set, reverse=True),
                total_kwh=round(total_kwh_sum, 3),
                avg_outdoor_temp_c=avg_outdoor_summary,
                buckets=buckets,
            )

        return self._run_db(_op)

    def query_diagnostics(
        self,
        start: datetime,
        end: datetime,
        *,
        bucket: Literal["15m", "1h", "1d"],
        tz: str | None = None,
        error_limit: int = 50,
    ) -> DiagnosticsReport:
        """Query poller/EW11 link health summary, bucketed fast series, and recent errors."""
        if bucket not in _BUCKET_INTERVALS:
            raise ValueError(f"Unsupported diagnostics bucket {bucket!r}; expected 15m|1h|1d")
        validated_tz = validate_iana_timezone(tz) if tz is not None else None
        if error_limit < 1:
            raise ValueError(f"error_limit must be >= 1, got {error_limit}")

        pg_interval, _delta = _BUCKET_INTERVALS[bucket]
        start_utc = _ensure_utc(start)
        end_utc = _ensure_utc(end)

        def _op(conn: Any) -> DiagnosticsReport:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        tier,
                        COUNT(*),
                        COUNT(*) FILTER (WHERE ok),
                        PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY poll_latency_ms),
                        PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY poll_latency_ms),
                        MAX(poll_latency_ms),
                        COALESCE(SUM(recovered_retries), 0),
                        COALESCE(SUM(error_count), 0)
                    FROM poll_diagnostics
                    WHERE ts >= %s AND ts < %s
                    GROUP BY tier
                    """,
                    (start_utc, end_utc),
                )
                tier_rows = list(cur.fetchall())

                tier_map: dict[str, DiagnosticsTierSummary] = {}
                for row in tier_rows:
                    tier_name = str(row[0])
                    total_cycles = int(row[1] or 0)
                    ok_cycles = int(row[2] or 0)
                    tier_map[tier_name] = DiagnosticsTierSummary(
                        total_cycles=total_cycles,
                        ok_cycles=ok_cycles,
                        ok_rate_pct=(
                            round(100.0 * ok_cycles / total_cycles, 2)
                            if total_cycles > 0
                            else None
                        ),
                        p50_latency_ms=_opt_float(row[3]) if total_cycles > 0 else None,
                        p95_latency_ms=_opt_float(row[4]) if total_cycles > 0 else None,
                        max_latency_ms=_opt_float(row[5]) if total_cycles > 0 else None,
                        total_recovered_retries=int(row[6] or 0),
                        total_errors=int(row[7] or 0),
                    )

                use_local_day = bucket == "1d" and validated_tz is not None
                bucket_expr = (
                    "time_bucket(%s::interval, ts, %s)"
                    if use_local_day
                    else "time_bucket(%s::interval, ts)"
                )
                series_params: tuple[Any, ...] = (
                    (pg_interval, validated_tz, start_utc, end_utc)
                    if use_local_day
                    else (pg_interval, start_utc, end_utc)
                )
                cur.execute(
                    f"""
                    SELECT
                        {bucket_expr} AS bucket_start,
                        COUNT(*),
                        COUNT(*) FILTER (WHERE NOT ok),
                        AVG(poll_latency_ms),
                        MAX(poll_latency_ms),
                        COALESCE(SUM(recovered_retries), 0),
                        COALESCE(SUM(error_count), 0)
                    FROM poll_diagnostics
                    WHERE ts >= %s AND ts < %s AND tier = 'fast'
                    GROUP BY 1
                    ORDER BY 1
                    """,
                    series_params,
                )
                series_rows = list(cur.fetchall())

                cur.execute(
                    """
                    SELECT
                        ts, tier, ok, poll_latency_ms, batches_count,
                        recovered_retries, error_count, errors
                    FROM poll_diagnostics
                    WHERE ts >= %s AND ts < %s
                      AND (NOT ok OR error_count > 0 OR recovered_retries > 0)
                    ORDER BY ts DESC
                    LIMIT %s
                    """,
                    (start_utc, end_utc, error_limit),
                )
                error_rows = list(cur.fetchall())

            series = [
                DiagnosticsBucketRow(
                    bucket_start=(b_start := _ensure_utc(row[0])),
                    bucket_end=_bucket_end_utc(b_start, bucket, validated_tz),
                    fast_cycles=int(row[1] or 0),
                    fast_failed=int(row[2] or 0),
                    avg_latency_ms=_opt_float(row[3]),
                    max_latency_ms=_opt_float(row[4]),
                    recovered_retries=int(row[5] or 0),
                    error_count=int(row[6] or 0),
                )
                for row in series_rows
            ]
            recent_errors = [_diagnostic_row_from_db(row) for row in error_rows]
            return DiagnosticsReport(
                start=start_utc,
                end=end_utc,
                bucket=bucket,
                summary=DiagnosticsSummary(
                    fast=tier_map.get("fast", DiagnosticsTierSummary()),
                    slow=tier_map.get("slow", DiagnosticsTierSummary()),
                ),
                series=series,
                recent_errors=recent_errors,
            )

        return self._run_db(_op)

    def query_config_snapshots(
        self,
        *,
        limit: int = 30,
        reason: Literal["startup", "changed", "audit"] | None = None,
    ) -> list[ConfigSnapshotRow]:
        """Fetch recent `config_snapshots` metadata + diffs, omitting bulky `blocks` JSONB."""
        if limit < 1:
            raise ValueError(f"limit must be >= 1, got {limit}")

        def _op(conn: Any) -> list[ConfigSnapshotRow]:
            with conn.cursor() as cur:
                if reason is not None:
                    cur.execute(
                        """
                        SELECT
                            ts, fingerprint, reason, diff,
                            poll_latency_ms, recovered_retries
                        FROM config_snapshots
                        WHERE reason = %s
                        ORDER BY ts DESC, id DESC
                        LIMIT %s
                        """,
                        (reason, limit),
                    )
                else:
                    cur.execute(
                        """
                        SELECT
                            ts, fingerprint, reason, diff,
                            poll_latency_ms, recovered_retries
                        FROM config_snapshots
                        ORDER BY ts DESC, id DESC
                        LIMIT %s
                        """,
                        (limit,),
                    )
                rows = list(cur.fetchall())
            return [
                ConfigSnapshotRow(
                    ts=_ensure_utc(row[0]),
                    fingerprint=str(row[1]),
                    reason=row[2],
                    blocks={},
                    diff=dict(row[3] or {}),
                    poll_latency_ms=float(row[4]),
                    recovered_retries=int(row[5] or 0),
                )
                for row in rows
            ]

        return self._run_db(_op)

    def fetch_latest_settings_snapshot(self) -> SettingsSnapshotData:
        """Fetch latest `config_snapshots` row (with `blocks`) and live curve operating point."""

        def _op(conn: Any) -> SettingsSnapshotData:
            cal = _fetch_active_calibration(conn)
            snapshot: ConfigSnapshotRow | None = None
            latest_ts: datetime | None = None
            outdoor_c: float | None = None
            inlet_c: float | None = None
            target_c: float | None = None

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
                s_row = cur.fetchone()
                if s_row is not None:
                    snapshot = ConfigSnapshotRow(
                        ts=_ensure_utc(s_row[0]),
                        fingerprint=str(s_row[1]),
                        reason=s_row[2],
                        blocks=dict(s_row[3] or {}),
                        diff=dict(s_row[4] or {}),
                        poll_latency_ms=float(s_row[5]),
                        recovered_retries=int(s_row[6] or 0),
                    )

                cur.execute(
                    """
                    SELECT ts, outdoor_temp_c, inlet_temp_c, candidates
                    FROM telemetry_fast
                    ORDER BY ts DESC
                    LIMIT 1
                    """
                )
                t_row = cur.fetchone()
                if t_row is not None:
                    latest_ts = _ensure_utc(t_row[0])
                    outdoor_c = _opt_float(t_row[1])
                    inlet_c = _opt_float(t_row[2])
                    candidates = dict(t_row[3] or {})
                    raw_target = candidates.get("active_target_temp_candidate")
                    if isinstance(raw_target, (int, float)) and not isinstance(raw_target, bool):
                        target_c = float(raw_target)

            return SettingsSnapshotData(
                snapshot=snapshot,
                calibration=cal,
                latest_telemetry_ts=latest_ts,
                outdoor_temp_c=outdoor_c,
                inlet_temp_c=inlet_c,
                active_target_temp_c=target_c,
            )

        return self._run_db(_op)

    def fetch_latest_config_snapshot(self) -> ConfigSnapshotRow | None:
        """Return the latest `config_snapshots` row including `blocks`, or None."""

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

    def get_control_queue_summary(self, now_utc: datetime) -> ControlQueueSummary:
        """Fetch latest fast diagnostic plus queue counts (safe pre-migration-003)."""
        now_u = _ensure_utc(now_utc)
        since_u = now_u - timedelta(hours=1)

        def _op(conn: Any) -> ControlQueueSummary:
            latest_diag: PollDiagnosticRow | None = None
            latest_slow_ok_diag: PollDiagnosticRow | None = None
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        ts, tier, ok, poll_latency_ms, batches_count,
                        recovered_retries, error_count, errors
                    FROM poll_diagnostics
                    WHERE tier = 'fast'
                    ORDER BY ts DESC
                    LIMIT 1
                    """
                )
                d_row = cur.fetchone()
                if d_row is not None:
                    latest_diag = _diagnostic_row_from_db(d_row)

                cur.execute(
                    """
                    SELECT
                        ts, tier, ok, poll_latency_ms, batches_count,
                        recovered_retries, error_count, errors
                    FROM poll_diagnostics
                    WHERE tier = 'slow' AND ok = TRUE
                    ORDER BY ts DESC
                    LIMIT 1
                    """
                )
                s_row = cur.fetchone()
                if s_row is not None:
                    latest_slow_ok_diag = _diagnostic_row_from_db(s_row)

            pending_count = 0
            writes_last_hour = 0
            dry_runs_last_hour = 0
            active_live: list[str] = []
            active_dry: list[str] = []
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT
                            COUNT(*) FILTER (WHERE status = 'queued' AND expires_at > %s),
                            COUNT(*) FILTER (
                                WHERE NOT dry_run
                                  AND COALESCE(completed_at, created_at) >= %s
                                  AND status IN ({_LIVE_RATE_STATUSES})
                                  AND (status <> 'queued' OR expires_at > %s)
                            ),
                            COUNT(*) FILTER (
                                WHERE dry_run AND created_at >= %s
                            )
                        FROM control_commands
                        """,
                        (now_u, since_u, now_u, since_u),
                    )
                    counts_row = cur.fetchone()
                    if counts_row is not None:
                        pending_count = int(counts_row[0] or 0)
                        writes_last_hour = int(counts_row[1] or 0)
                        dry_runs_last_hour = int(counts_row[2] or 0)

                    cur.execute(
                        """
                        SELECT register_key, dry_run
                        FROM control_commands
                        WHERE status IN ('queued', 'executing')
                          AND (status <> 'queued' OR expires_at > %s)
                        """,
                        (now_u,),
                    )
                    for reg_key, is_dry in cur.fetchall():
                        if is_dry:
                            active_dry.append(str(reg_key))
                        else:
                            active_live.append(str(reg_key))
            except psycopg.errors.UndefinedTable:
                pass

            return ControlQueueSummary(
                latest_fast_diag=latest_diag,
                latest_slow_ok_diag=latest_slow_ok_diag,
                pending_count=pending_count,
                writes_last_hour=writes_last_hour,
                dry_runs_last_hour=dry_runs_last_hour,
                active_live_registers=sorted(set(active_live)),
                active_dry_run_registers=sorted(set(active_dry)),
            )

        return self._run_db(_op)

    def list_control_commands(
        self,
        *,
        limit: int = 30,
        status: CommandStatus | None = None,
        register_key: str | None = None,
    ) -> list[ControlCommandRow]:
        """List recent control commands (returns [] when migration 003 is not yet applied)."""
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = %s")
            params.append(status)
        if register_key is not None:
            clauses.append("register_key = %s")
            params.append(register_key)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)

        def _op(conn: Any) -> list[ControlCommandRow]:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT {_CONTROL_COMMAND_SELECT_COLUMNS}
                        FROM control_commands
                        {where_sql}
                        ORDER BY created_at DESC, id DESC
                        LIMIT %s
                        """,
                        params,
                    )
                    return [_control_command_row_from_db(r) for r in cur.fetchall()]
            except psycopg.errors.UndefinedTable:
                return []

        return self._run_db(_op)

    def get_control_command_with_events(
        self,
        command_id: int,
    ) -> tuple[ControlCommandRow, list[ControlAuditRow]] | None:
        """Fetch one control command and its ordered audit events, or None."""

        def _op(conn: Any) -> tuple[ControlCommandRow, list[ControlAuditRow]] | None:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT {_CONTROL_COMMAND_SELECT_COLUMNS}
                        FROM control_commands
                        WHERE id = %s
                        """,
                        (command_id,),
                    )
                    row = cur.fetchone()
                    if row is None:
                        return None
                    cmd = _control_command_row_from_db(row)
                    cur.execute(
                        f"""
                        SELECT {_CONTROL_AUDIT_SELECT_COLUMNS}
                        FROM control_audit_log
                        WHERE command_id = %s
                        ORDER BY id ASC
                        """,
                        (command_id,),
                    )
                    events = [_control_audit_row_from_db(r) for r in cur.fetchall()]
                    return (cmd, events)
            except psycopg.errors.UndefinedTable:
                return None

        return self._run_db(_op)

    def list_control_audit(
        self,
        *,
        limit: int = 50,
        register_key: str | None = None,
        event_type: AuditEventType | None = None,
    ) -> list[ControlAuditRow]:
        """List immutable audit log events (returns [] pre-migration-003)."""
        clauses: list[str] = []
        params: list[Any] = []
        if register_key is not None:
            clauses.append("register_key = %s")
            params.append(register_key)
        if event_type is not None:
            clauses.append("event_type = %s")
            params.append(event_type)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)

        def _op(conn: Any) -> list[ControlAuditRow]:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT {_CONTROL_AUDIT_SELECT_COLUMNS}
                        FROM control_audit_log
                        {where_sql}
                        ORDER BY ts DESC, id DESC
                        LIMIT %s
                        """,
                        params,
                    )
                    return [_control_audit_row_from_db(r) for r in cur.fetchall()]
            except psycopg.errors.UndefinedTable:
                return []

        return self._run_db(_op)

    def fetch_aux_live(
        self,
        device_keys: Sequence[str] | None = None,
    ) -> dict[str, AuxDeviceLiveState]:
        """Fetch latest reading and latest diagnostic per aux device (safe pre-migration-004)."""
        keys_filter = list(device_keys) if device_keys is not None else None

        def _op(conn: Any) -> dict[str, AuxDeviceLiveState]:
            if keys_filter is not None and len(keys_filter) == 0:
                return {}
            states: dict[str, AuxDeviceLiveState] = {}
            try:
                with conn.cursor() as cur:
                    if keys_filter is not None:
                        cur.execute(
                            """
                            SELECT DISTINCT ON (device_key)
                                ts, device_key, role,
                                temp_c, setpoint_c, humidity_pct,
                                power_w, voltage_v, current_ma,
                                switch_on, is_heating, raw_dps
                            FROM aux_device_readings
                            WHERE device_key = ANY(%s)
                            ORDER BY device_key, ts DESC
                            """,
                            (keys_filter,),
                        )
                    else:
                        cur.execute(
                            """
                            SELECT DISTINCT ON (device_key)
                                ts, device_key, role,
                                temp_c, setpoint_c, humidity_pct,
                                power_w, voltage_v, current_ma,
                                switch_on, is_heating, raw_dps
                            FROM aux_device_readings
                            ORDER BY device_key, ts DESC
                            """
                        )
                    for row in cur.fetchall():
                        d_key = str(row[1])
                        reading = AuxDeviceReadingRow(
                            ts=_ensure_utc(row[0]),
                            device_key=d_key,
                            role=str(row[2]),
                            temp_c=_opt_float(row[3]),
                            setpoint_c=_opt_float(row[4]),
                            humidity_pct=_opt_float(row[5]),
                            power_w=_opt_float(row[6]),
                            voltage_v=_opt_float(row[7]),
                            current_ma=_opt_float(row[8]),
                            switch_on=_opt_bool(row[9]),
                            is_heating=_opt_bool(row[10]),
                            raw_dps=dict(row[11] or {}),
                        )
                        states[d_key] = AuxDeviceLiveState(
                            device_key=d_key,
                            latest_reading=reading,
                        )

                    if keys_filter is not None:
                        cur.execute(
                            """
                            SELECT DISTINCT ON (device_key)
                                ts, device_key, ok, latency_ms, error_message
                            FROM aux_poll_diagnostics
                            WHERE device_key = ANY(%s)
                            ORDER BY device_key, ts DESC, id DESC
                            """,
                            (keys_filter,),
                        )
                    else:
                        cur.execute(
                            """
                            SELECT DISTINCT ON (device_key)
                                ts, device_key, ok, latency_ms, error_message
                            FROM aux_poll_diagnostics
                            ORDER BY device_key, ts DESC, id DESC
                            """
                        )
                    for row in cur.fetchall():
                        d_key = str(row[1])
                        diag = AuxPollDiagnosticRow(
                            ts=_ensure_utc(row[0]),
                            device_key=d_key,
                            ok=bool(row[2]),
                            latency_ms=_opt_float(row[3]),
                            error_message=str(row[4]) if row[4] is not None else None,
                        )
                        if d_key in states:
                            states[d_key] = states[d_key].model_copy(
                                update={"last_diagnostic": diag}
                            )
                        else:
                            states[d_key] = AuxDeviceLiveState(
                                device_key=d_key,
                                last_diagnostic=diag,
                            )
                return states
            except psycopg.errors.UndefinedTable:
                return {}

        return self._run_db(_op)

    def query_aux_history(
        self,
        start: datetime,
        end: datetime,
        *,
        device_key: str | None = None,
        role: str | None = None,
        bucket_minutes: int = 1,
    ) -> list[AuxHistoryBucketRow]:
        """Query raw or time-bucketed auxiliary device history (returns [] pre-004)."""
        if bucket_minutes < 1 or bucket_minutes > 1440:
            raise ValueError(f"bucket_minutes must be within 1..1440, got {bucket_minutes}")
        start_utc = _ensure_utc(start)
        end_utc = _ensure_utc(end)

        clauses = ["ts >= %s", "ts < %s"]
        filter_params: list[Any] = [start_utc, end_utc]
        if device_key is not None:
            clauses.append("device_key = %s")
            filter_params.append(device_key)
        if role is not None:
            clauses.append("role = %s")
            filter_params.append(role)
        where_sql = " AND ".join(clauses)

        def _op(conn: Any) -> list[AuxHistoryBucketRow]:
            try:
                with conn.cursor() as cur:
                    if bucket_minutes <= 1:
                        cur.execute(
                            f"""
                            SELECT
                                ts, device_key, role,
                                temp_c, setpoint_c, humidity_pct,
                                power_w, voltage_v, current_ma,
                                is_heating, 1
                            FROM aux_device_readings
                            WHERE {where_sql}
                            ORDER BY ts ASC, device_key ASC
                            """,
                            filter_params,
                        )
                    else:
                        cur.execute(
                            f"""
                            SELECT
                                time_bucket(make_interval(mins => %s), ts) AS bucket_ts,
                                device_key,
                                role,
                                AVG(temp_c),
                                AVG(setpoint_c),
                                AVG(humidity_pct),
                                AVG(power_w),
                                AVG(voltage_v),
                                AVG(current_ma),
                                BOOL_OR(COALESCE(is_heating, FALSE)),
                                COUNT(*)
                            FROM aux_device_readings
                            WHERE {where_sql}
                            GROUP BY 1, 2, 3
                            ORDER BY 1 ASC, 2 ASC
                            """,
                            [bucket_minutes, *filter_params],
                        )
                    return [
                        AuxHistoryBucketRow(
                            ts=_ensure_utc(r[0]),
                            device_key=str(r[1]),
                            role=str(r[2]),
                            indoor_temp_c=_opt_float(r[3]),
                            setpoint_c=_opt_float(r[4]),
                            humidity_pct=_opt_float(r[5]),
                            power_w=_opt_float(r[6]),
                            voltage_v=_opt_float(r[7]),
                            current_ma=_opt_float(r[8]),
                            is_heating=_opt_bool(r[9]),
                            sample_count=int(r[10] or 0),
                        )
                        for r in cur.fetchall()
                    ]
            except psycopg.errors.UndefinedTable:
                return []

        return self._run_db(_op)

    def query_dhw_heater_energy(
        self,
        start: datetime,
        end: datetime,
        *,
        active_power_min_w: float = 50.0,
        heating_threshold_w: float = 500.0,
        max_gap_s: float = 300.0,
    ) -> DhwHeaterEnergyStats:
        """Compute DHW immersion heater energy via trapezoidal integration (safe pre-004).

        Excludes idle/BL0937 noise strictly below `active_power_min_w` while keeping raw
        readings unmodified in `aux_device_readings`.
        """
        start_utc = _ensure_utc(start)
        end_utc = _ensure_utc(end)

        def _op(conn: Any) -> DhwHeaterEnergyStats:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        WITH lagged AS (
                            SELECT
                                ts,
                                device_key,
                                power_w,
                                CASE
                                    WHEN power_w IS NOT NULL AND power_w >= %s THEN power_w
                                    ELSE 0.0
                                END AS eff_w,
                                CASE
                                    WHEN power_w IS NOT NULL AND power_w >= %s THEN TRUE
                                    ELSE FALSE
                                END AS is_heat,
                                LAG(ts) OVER (PARTITION BY device_key ORDER BY ts) AS prev_ts,
                                LAG(
                                    CASE
                                        WHEN power_w IS NOT NULL AND power_w >= %s THEN power_w
                                        ELSE 0.0
                                    END
                                ) OVER (PARTITION BY device_key ORDER BY ts) AS prev_eff_w,
                                LAG(
                                    CASE
                                        WHEN power_w IS NOT NULL AND power_w >= %s THEN TRUE
                                        ELSE FALSE
                                    END
                                ) OVER (PARTITION BY device_key ORDER BY ts) AS prev_is_heat
                            FROM aux_device_readings
                            WHERE role = 'dhw_heater_plug'
                              AND ts >= %s AND ts < %s
                        )
                        SELECT
                            COUNT(*),
                            COALESCE(
                                SUM(
                                    ((eff_w + prev_eff_w) * 0.5)
                                    * EXTRACT(EPOCH FROM (ts - prev_ts))
                                    / 3600000.0
                                ) FILTER (
                                    WHERE prev_ts IS NOT NULL
                                      AND EXTRACT(EPOCH FROM (ts - prev_ts)) > 0
                                      AND EXTRACT(EPOCH FROM (ts - prev_ts)) <= %s
                                ),
                                0.0
                            ),
                            COALESCE(
                                SUM(
                                    CASE
                                        WHEN is_heat AND COALESCE(prev_is_heat, FALSE) THEN 1.0
                                        WHEN is_heat OR COALESCE(prev_is_heat, FALSE) THEN 0.5
                                        ELSE 0.0
                                    END
                                    * EXTRACT(EPOCH FROM (ts - prev_ts)) / 3600.0
                                ) FILTER (
                                    WHERE prev_ts IS NOT NULL
                                      AND EXTRACT(EPOCH FROM (ts - prev_ts)) > 0
                                      AND EXTRACT(EPOCH FROM (ts - prev_ts)) <= %s
                                ),
                                0.0
                            ),
                            COALESCE(
                                COUNT(*) FILTER (
                                    WHERE is_heat
                                      AND (
                                          NOT COALESCE(prev_is_heat, FALSE)
                                          OR prev_ts IS NULL
                                          OR EXTRACT(EPOCH FROM (ts - prev_ts)) > %s
                                      )
                                ),
                                0
                            ),
                            MAX(eff_w)
                        FROM lagged
                        """,
                        (
                            active_power_min_w,
                            heating_threshold_w,
                            active_power_min_w,
                            heating_threshold_w,
                            start_utc,
                            end_utc,
                            max_gap_s,
                            max_gap_s,
                            max_gap_s,
                        ),
                    )
                    row = cur.fetchone()
                if row is None or int(row[0] or 0) == 0:
                    return DhwHeaterEnergyStats()
                return DhwHeaterEnergyStats(
                    dhw_heater_kwh=round(float(row[1] or 0.0), 4),
                    dhw_heater_active_hours=round(float(row[2] or 0.0), 3),
                    dhw_heater_cycles=int(row[3] or 0),
                    dhw_heater_peak_w=round(float(row[4] or 0.0), 1),
                    sample_count=int(row[0] or 0),
                )
            except psycopg.errors.UndefinedTable:
                return DhwHeaterEnergyStats()

        return self._run_db(_op)
