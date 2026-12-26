"""Synchronous psycopg v3 TimescaleDB repository for Phase 2 storage and energy queries."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Self

import psycopg
from psycopg.types.json import Jsonb

from sprsun_monitor.energy.integrator import evaluate_basis_energy
from sprsun_monitor.energy.models import (
    BasisIntegrals,
    EnergyBucket,
    EnergySummary,
    PowerCalibration,
    PowerSample,
)
from sprsun_monitor.storage.migrator import MigrationRunner
from sprsun_monitor.storage.models import (
    ConfigSnapshotRow,
    MigrationRecord,
    PollDiagnosticRow,
    StorageUnavailableError,
    TelemetryFastRow,
)

_BUCKET_INTERVALS: dict[str, tuple[str, timedelta]] = {
    "15m": ("15 minutes", timedelta(minutes=15)),
    "1h": ("1 hour", timedelta(hours=1)),
    "1d": ("1 day", timedelta(days=1)),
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

_BASIS_AGG_COLUMNS = """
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
    COUNT(*) FILTER (WHERE gap_capped),
    AVG(inlet_temp_c),
    AVG(outlet_temp_c),
    AVG(outdoor_temp_c),
    AVG(hot_water_temp_c),
    AVG(comp_act_speed_rps),
    AVG(poll_latency_ms)
"""


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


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

    def close(self) -> None:
        self._reset_conn()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _run_db(self, fn: Callable[[Any], Any]) -> Any:
        conn = self._get_conn()
        try:
            return fn(conn)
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
            do4 = bool((mask_0_14 >> 8) & 1) if mask_0_14 is not None else None
            do5 = bool((mask_0_14 >> 9) & 1) if mask_0_14 is not None else None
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

    def get_active_calibration(self) -> PowerCalibration:
        def _op(conn: Any) -> PowerCalibration:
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
                        default_comp_model
                    FROM power_calibration
                    ORDER BY is_active DESC, id DESC
                    LIMIT 1
                    """
                )
                row = cur.fetchone()
            if row is None:
                return PowerCalibration()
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
            )

        return self._run_db(_op)

    def query_energy(
        self,
        start: datetime,
        end: datetime,
        *,
        bucket: Literal["raw", "15m", "1h", "1d"] = "raw",
        model: Literal["vi", "direct"] | None = None,
    ) -> EnergySummary:
        start_utc = _ensure_utc(start)
        end_utc = _ensure_utc(end)
        cal = self.get_active_calibration()
        selected_model: Literal["vi", "direct"] = model or cal.default_comp_model

        if bucket == "raw":

            def _op_raw(conn: Any) -> Any:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT {_BASIS_AGG_COLUMNS}
                        FROM telemetry_fast
                        WHERE ts >= %s AND ts < %s
                        """,
                        (start_utc, end_utc),
                    )
                    return cur.fetchone()

            row = self._run_db(_op_raw)
            basis = _basis_from_row(row, offset=0)
            window_hours = (end_utc - start_utc).total_seconds() / 3600.0
            coverage_pct = (
                0.0
                if window_hours <= 0.0
                else min(100.0, (basis.valid_hours / window_hours) * 100.0)
            )
            return EnergySummary(
                start=start_utc,
                end=end_utc,
                model=selected_model,
                bucket="raw",
                totals=evaluate_basis_energy(basis, cal),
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
                buckets=[],
            )

        if bucket not in _BUCKET_INTERVALS:
            raise ValueError(f"Unsupported bucket {bucket!r}; expected raw|15m|1h|1d")
        pg_interval, delta = _BUCKET_INTERVALS[bucket]

        def _op_bucketed(conn: Any) -> list[Any]:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        time_bucket(%s::interval, ts) AS bucket_start,
                        {_BASIS_AGG_COLUMNS}
                    FROM telemetry_fast
                    WHERE ts >= %s AND ts < %s
                    GROUP BY 1
                    ORDER BY 1
                    """,
                    (pg_interval, start_utc, end_utc),
                )
                return list(cur.fetchall())

        rows = self._run_db(_op_bucketed)
        buckets: list[EnergyBucket] = []
        basis_list: list[BasisIntegrals] = []
        total_samples = 0
        total_gap_capped = 0

        for row in rows:
            b_start = _ensure_utc(row[0])
            b_end = b_start + delta
            basis = _basis_from_row(row, offset=1)
            basis_list.append(basis)
            sample_count = int(row[12] or 0)
            gap_capped_count = int(row[13] or 0)
            total_samples += sample_count
            total_gap_capped += gap_capped_count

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
                    energy=evaluate_basis_energy(basis, cal),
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
                )
            )

        total_basis = _sum_basis(basis_list)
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
            totals=evaluate_basis_energy(total_basis, cal),
            valid_hours=total_basis.valid_hours,
            coverage_pct=coverage_pct,
            sample_count=total_samples,
            gap_capped_count=total_gap_capped,
            compressor_run_hours=total_basis.compressor_run_hours,
            avg_inlet_temp_c=_weighted_avg([(b.avg_inlet_temp_c, b.sample_count) for b in buckets]),
            avg_outlet_temp_c=_weighted_avg(
                [(b.avg_outlet_temp_c, b.sample_count) for b in buckets]
            ),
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
            buckets=buckets,
        )
