"""Pooled read-only TimescaleDB repository for the Phase 3 FastAPI service."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Any, Literal

import psycopg
import psycopg_pool

from sprsun_monitor.config import validate_iana_timezone
from sprsun_monitor.energy.integrator import evaluate_basis_energy
from sprsun_monitor.energy.models import EnergySummary, PowerCalibration
from sprsun_monitor.energy.state import FC02_D03_DEFROST_BIT
from sprsun_monitor.storage.models import (
    ActivePowerBucketPoint,
    ConfigSnapshotRow,
    DailySignaturePoint,
    DiagnosticsBucketRow,
    DiagnosticsReport,
    DiagnosticsSummary,
    DiagnosticsTierSummary,
    EnergyTemperatureProfile,
    FoulingBandStat,
    FoulingDayRow,
    PollDiagnosticRow,
    RelayBitStats,
    StorageTimeoutError,
    StorageUnavailableError,
    TelemetryBucketRow,
    TelemetryFastRow,
)
from sprsun_monitor.storage.repository import (
    _BASIS_AND_COUNT_COLUMNS,
    _BUCKET_INTERVALS,
    _basis_from_row,
    _bucket_end_utc,
    _ensure_utc,
    _fetch_active_calibration,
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


def _opt_int(val: Any) -> int | None:
    return int(val) if val is not None else None


def _opt_bool(val: Any) -> bool | None:
    return bool(val) if val is not None else None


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

    def query_energy(
        self,
        start: datetime,
        end: datetime,
        *,
        bucket: Literal["raw", "15m", "1h", "1d"] = "raw",
        model: Literal["vi", "direct"] | None = None,
        tz: str | None = None,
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
    ) -> EnergyTemperatureProfile:
        """Query clean active-heating power buckets and 1d energy signature in one checkout."""
        validated_tz = validate_iana_timezone(tz)
        if model is not None and model not in ("vi", "direct"):
            raise ValueError(f"Unsupported compressor power model: {model!r}")

        start_utc = _ensure_utc(start)
        end_utc = _ensure_utc(end)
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
                    outdoor_temp_c,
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
                    outdoor_temp_c,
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
                ) / 60.0 AS defrost_minutes
            FROM tagged
            WHERE ts >= %s AND ts < %s
            GROUP BY 1
            ORDER BY 1
        """

        def _op(conn: Any) -> EnergyTemperatureProfile:
            cal = _fetch_active_calibration(conn)
            selected_model: Literal["vi", "direct"] = model or cal.default_comp_model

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
