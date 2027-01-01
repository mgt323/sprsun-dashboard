"""Offline unit tests for MigrationRunner and StorageRepository with stub cursors."""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import psycopg_pool
import pytest

from sprsun_monitor.storage.migrator import MigrationChecksumError, MigrationRunner
from sprsun_monitor.storage.models import (
    StorageTimeoutError,
    StorageUnavailableError,
    WeatherHourlyRow,
)
from sprsun_monitor.storage.read_repository import ReadOnlyStorageRepository
from sprsun_monitor.storage.repository import StorageRepository


class StubCursor:
    def __init__(self, conn: StubConnection) -> None:
        self._conn = conn
        self._results: list[Any] = []

    def __enter__(self) -> StubCursor:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self._conn.executed.append((sql.strip(), params))
        if self._conn.handler is not None:
            self._results = list(self._conn.handler(sql, params))
        else:
            self._results = []

    def fetchone(self) -> Any:
        return self._results.pop(0) if self._results else None

    def fetchall(self) -> list[Any]:
        rows = list(self._results)
        self._results.clear()
        return rows


class StubConnection:
    def __init__(self, handler: Any = None) -> None:
        self.handler = handler
        self.executed: list[tuple[str, Any]] = []
        self.closed = False

    def cursor(self) -> StubCursor:
        return StubCursor(self)

    @contextlib.contextmanager
    def transaction(self) -> Any:
        yield self

    def close(self) -> None:
        self.closed = True


def test_migration_runner_discovers_applies_skips_and_detects_drift() -> None:
    runner = MigrationRunner()
    discovered = runner.discover()
    assert [m.version for m in discovered] == [
        "001_initial_schema.sql",
        "002_weather_hourly.sql",
        "003_control_and_calibration.sql",
        "004_aux_devices.sql",
    ]
    assert all(len(m.checksum) == 64 for m in discovered)

    applied_rows: dict[str, tuple[str, datetime]] = {}
    t_now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)

    def handler(sql: str, params: Any) -> list[Any]:
        if "SELECT to_regclass" in sql:
            return [("schema_migrations",) if applied_rows else (None,)]
        if "SELECT version, checksum, applied_at FROM schema_migrations" in sql:
            return [(v, c, ts) for v, (c, ts) in applied_rows.items()]
        if "SELECT version, checksum FROM schema_migrations" in sql:
            return [(v, c) for v, (c, _ts) in applied_rows.items()]
        if "INSERT INTO schema_migrations" in sql:
            ver, chk = params
            applied_rows[ver] = (chk, t_now)
            return []
        return []

    conn = StubConnection(handler)

    # Before migrate: pending
    st_before = runner.status(conn)
    assert len(st_before) == 4
    assert all(s.applied is False for s in st_before)

    # First migrate applies 001, 002, 003, and 004
    applied = runner.migrate(conn)
    assert applied == [
        "001_initial_schema.sql",
        "002_weather_hourly.sql",
        "003_control_and_calibration.sql",
        "004_aux_devices.sql",
    ]
    assert any("pg_advisory_xact_lock" in sql for sql, _ in conn.executed)

    # Second migrate is idempotent
    assert runner.migrate(conn) == []
    st_after = runner.status(conn)
    assert all(s.applied is True for s in st_after)

    # Tampered checksum raises MigrationChecksumError
    applied_rows["001_initial_schema.sql"] = ("deadbeef", t_now)
    with pytest.raises(MigrationChecksumError):
        runner.migrate(conn)


def test_repository_reconstructs_bitmask_and_wraps_db_errors() -> None:
    ts = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
    mask = (1 << 8) | (1 << 9)  # do4=True, do5=True

    def handler(sql: str, _params: Any) -> list[Any]:
        if "FROM telemetry_fast" in sql:
            return [(ts, 50.0, 1.4, 136, 5.9, 0, 450, 56.0, 100.0, mask, False)]
        return []

    repo = StorageRepository(
        "postgresql://stub", connect_fn=lambda *_a, **_kw: StubConnection(handler)
    )
    sample = repo.fetch_latest_power_sample()
    assert sample is not None
    assert sample.do4_pump_candidate is True
    assert sample.do5_chassis_heater_candidate is True
    assert sample.do6_crank_heater is False

    # OperationalError and InterfaceError wrap as StorageUnavailableError and close conn.
    def fail_op(_dsn: str, **_kw: Any) -> StubConnection:
        def boom(_sql: str, _params: Any) -> list[Any]:
            raise psycopg.OperationalError("connection reset")

        return StubConnection(boom)

    failing_repo = StorageRepository("postgresql://stub", connect_fn=fail_op)
    with pytest.raises(StorageUnavailableError):
        failing_repo.fetch_latest_timestamp()


def test_repository_query_energy_raw_and_bucketed_weighted_avg() -> None:
    start = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
    end = start + timedelta(hours=2)
    executed_sql: list[str] = []

    cal_row = (
        "default",
        0.95,
        0.92,
        25.0,
        5.0,
        120.0,
        800.0,
        15.0,
        60.0,
        0.0,
        40.0,
        3000.0,
        18.0,
        "vi",
        start,
        "baseline notes",
        16.5,
        1.07,
    )

    def handler(sql: str, _params: Any) -> list[Any]:
        executed_sql.append(sql)
        if "FROM power_calibration" in sql:
            return [cal_row]
        if "time_bucket" in sql:
            # Bucket 1: 9 samples, avg_inlet=30.0, carnot=7.0 (n=9)
            # Bucket 2: 1 sample, avg_inlet=40.0, carnot=9.0 (n=1)
            # Weighted average must be (9*30 + 1*40)/10 = 31.0 and carnot = (9*7 + 1*9)/10 = 7.2
            return [
                (
                    start,
                    1.0, 0.5, 0.7, 0.7, 0.5, 0.25, 1.0, 1.0, 0.0, 0.0, 0.0,
                    9, 0,
                    30.0, 35.0, 0.0, 45.0, 40.0, 80.0,
                    4.0, 5.0, 7.0, 9,
                ),
                (
                    start + timedelta(hours=1),
                    0.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.5, 0.5, 0.0, 0.0, 0.0,
                    1, 1,
                    40.0, 45.0, 2.0, 46.0, 0.0, 100.0,
                    0.0, 0.0, 9.0, 1,
                ),
            ]
        # Empty raw range returns coalesced zeros
        return [(0.0,) * 11 + (0, 0, None, None, None, None, None, None, 0.0, 0.0, None, 0)]

    repo = StorageRepository(
        "postgresql://stub", connect_fn=lambda *_a, **_kw: StubConnection(handler)
    )

    raw = repo.query_energy(start, end, bucket="raw")
    assert raw.sample_count == 0
    assert raw.totals.total_kwh_vi == 0.0
    assert raw.coverage_pct == 0.0
    assert raw.est_thermal_kwh_net is None
    assert raw.est_scop is None
    assert raw.avg_cop_carnot is None

    bucketed = repo.query_energy(start, end, bucket="1h", model="direct")
    assert bucketed.model == "direct"
    assert len(bucketed.buckets) == 2
    assert bucketed.sample_count == 10
    assert bucketed.gap_capped_count == 1
    assert bucketed.avg_inlet_temp_c == pytest.approx(31.0)
    assert bucketed.avg_cop_carnot == pytest.approx(7.2)
    assert bucketed.est_thermal_kwh_net == pytest.approx(round(1.0593 * 4.0, 3))
    assert bucketed.est_thermal_kwh_heating_only == pytest.approx(round(1.0593 * 5.0, 3))
    assert bucketed.est_scop is not None
    assert any("time_bucket" in sql for sql in executed_sql)
    assert bucketed.totals.total_kwh_direct == pytest.approx(
        sum(b.energy.total_kwh_direct for b in bucketed.buckets)
    )


def test_storage_timeout_inherits_unavailable_and_dst_daily_buckets() -> None:
    assert issubclass(StorageTimeoutError, StorageUnavailableError)

    # Spring-forward day in Europe/Warsaw: 2026-03-29 (23 h: 2026-03-28T23:00Z -> 2026-03-29T22:00Z)
    spring_start = datetime(2026, 3, 28, 23, 0, 0, tzinfo=UTC)
    spring_end = datetime(2026, 3, 29, 22, 0, 0, tzinfo=UTC)
    # Fall-back day in Europe/Warsaw: 2026-10-25 (25 hours: 2026-10-24T22:00Z -> 2026-10-25T23:00Z)
    fall_start = datetime(2026, 10, 24, 22, 0, 0, tzinfo=UTC)
    fall_end = datetime(2026, 10, 25, 23, 0, 0, tzinfo=UTC)

    cal_row = (
        "default", 0.95, 0.92, 25.0, 5.0, 120.0, 800.0, 93.0, 0.0, 0.0, 40.0, 3000.0, 18.0,
        "vi", spring_start, "fixed speed 3 pump", 16.5, 1.07,
    )
    executed: list[tuple[str, Any]] = []

    def handler_spring(sql: str, params: Any) -> list[Any]:
        executed.append((sql, params))
        if "FROM power_calibration" in sql:
            return [cal_row]
        return [
            (
                spring_start,
                23.0, 10.0, 10.0, 10.0, 10.0, 5.0, 23.0, 23.0, 0.0, 0.0, 0.0,
                3312, 0,
                30.0, 35.0, 5.0, 42.0, 45.0, 100.0,
                100.0, 110.0, 7.1, 2000,
            )
        ]

    repo_spring = StorageRepository(
        "postgresql://stub", connect_fn=lambda *_a, **_kw: StubConnection(handler_spring)
    )
    spring_res = repo_spring.query_energy(
        spring_start, spring_end, bucket="1d", tz="Europe/Warsaw"
    )
    assert len(spring_res.buckets) == 1
    assert (spring_res.buckets[0].bucket_end - spring_res.buckets[0].bucket_start) == timedelta(
        hours=23
    )
    assert spring_res.buckets[0].coverage_pct == pytest.approx(100.0)
    assert any(
        "time_bucket(%s::interval, ts, %s)" in sql and params[1] == "Europe/Warsaw"
        for sql, params in executed
        if params
    )

    def handler_fall(sql: str, _params: Any) -> list[Any]:
        if "FROM power_calibration" in sql:
            return [cal_row]
        return [
            (
                fall_start,
                25.0, 12.0, 12.0, 12.0, 12.0, 6.0, 25.0, 25.0, 0.0, 0.0, 0.0,
                3600, 0,
                30.0, 35.0, 4.0, 42.0, 45.0, 100.0,
                105.0, 115.0, 6.8, 2200,
            )
        ]

    repo_fall = StorageRepository(
        "postgresql://stub", connect_fn=lambda *_a, **_kw: StubConnection(handler_fall)
    )
    fall_res = repo_fall.query_energy(fall_start, fall_end, bucket="1d", tz="Europe/Warsaw")
    assert len(fall_res.buckets) == 1
    assert (fall_res.buckets[0].bucket_end - fall_res.buckets[0].bucket_start) == timedelta(
        hours=25
    )
    assert fall_res.buckets[0].coverage_pct == pytest.approx(100.0)

    # QueryCanceled -> StorageTimeoutError (also catchable as StorageUnavailableError)
    def fail_timeout(_dsn: str, **_kw: Any) -> StubConnection:
        def boom(_sql: str, _params: Any) -> list[Any]:
            raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")

        return StubConnection(boom)

    timeout_repo = StorageRepository("postgresql://stub", connect_fn=fail_timeout)
    with pytest.raises(StorageTimeoutError):
        timeout_repo.get_active_calibration()

    # UndefinedTable -> StorageUnavailableError
    def fail_undef(_dsn: str, **_kw: Any) -> StubConnection:
        def boom(_sql: str, _params: Any) -> list[Any]:
            raise psycopg.errors.UndefinedTable('relation "telemetry_fast" does not exist')

        return StubConnection(boom)

    undef_repo = StorageRepository("postgresql://stub", connect_fn=fail_undef)
    with pytest.raises(StorageUnavailableError, match="schema not initialized"):
        undef_repo.fetch_latest_timestamp()


class StubPool:
    def __init__(self, handler: Any = None, *, error_on_checkout: Exception | None = None) -> None:
        self.handler = handler
        self.error_on_checkout = error_on_checkout
        self.checkouts = 0
        self.executed: list[tuple[str, Any]] = []

    @contextlib.contextmanager
    def connection(self) -> Any:
        self.checkouts += 1
        if self.error_on_checkout is not None:
            raise self.error_on_checkout
        conn = StubConnection(self.handler)
        try:
            yield conn
        finally:
            self.executed.extend(conn.executed)


def test_readonly_repository_pool_errors_and_single_checkout_energy() -> None:
    start = datetime(2026, 12, 26, 0, 0, 0, tzinfo=UTC)
    end = start + timedelta(days=1)

    # PoolTimeout -> StorageUnavailableError
    pool_timeout = StubPool(error_on_checkout=psycopg_pool.PoolTimeout("pool exhausted"))
    with pytest.raises(StorageUnavailableError):
        ReadOnlyStorageRepository(pool_timeout).ping()

    # QueryCanceled -> StorageTimeoutError
    def raise_timeout(_sql: str, _params: Any) -> list[Any]:
        raise psycopg.errors.QueryCanceled("statement timeout")

    with pytest.raises(StorageTimeoutError):
        ReadOnlyStorageRepository(StubPool(raise_timeout)).get_active_calibration()

    # UndefinedTable -> StorageUnavailableError
    def raise_undef(_sql: str, _params: Any) -> list[Any]:
        raise psycopg.errors.UndefinedTable("missing table")

    with pytest.raises(StorageUnavailableError, match="schema not initialized"):
        ReadOnlyStorageRepository(StubPool(raise_undef)).fetch_latest_telemetry()

    # query_energy executes calibration + energy SQL on a single pool checkout
    cal_row = (
        "default", 0.95, 0.92, 25.0, 5.0, 120.0, 800.0, 93.0, 0.0, 0.0, 40.0, 3000.0, 18.0,
        "vi", start, "speed 3", 16.5, 1.07,
    )

    def energy_handler(sql: str, _params: Any) -> list[Any]:
        if "FROM power_calibration" in sql:
            assert "ORDER BY is_active DESC, id DESC" in sql
            return [cal_row]
        return [(0.0,) * 11 + (0, 0, None, None, None, None, None, None, 0.0, 0.0, None, 0)]

    pool = StubPool(energy_handler)
    repo = ReadOnlyStorageRepository(pool)
    summary = repo.query_energy(start, end, bucket="raw", tz="Europe/Warsaw")
    assert pool.checkouts == 1
    assert summary.sample_count == 0


def test_readonly_repository_bucketed_fc02_fouling_diagnostics_and_snapshots() -> None:
    t0 = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
    t1 = t0 + timedelta(hours=1)

    # 1. Bucketed telemetry with FC02 bitwise aggregation (addrs 0..14 and 178..186)
    mask0_counts = [0] * 15
    mask0_counts[6] = 10  # D02 on 10/20 = 50%
    mask0_counts[10] = 1  # D06 on 1/20 = 5% (single pulse!)
    mask178_counts = [0] * 9
    mask178_counts[1] = 20  # addr 179 on 20/20 = 100%

    bucket_row = (
        t0,
        30.0, 35.0, 2.0, 42.0, -3.0, 68.0, 1.5, -5.0, 6.5, 22.0, 6.2,
        48.0, 60.0, 58.0, 450.0, 100.0, None,
        1.0, 0.8, 1.1, 1.2, 0.8, 0.2, 1.0, 1.0, 0.0, 0.05, 0.0,
        20, 1,
        20, *mask0_counts,
        20, *mask178_counts,
    )

    pool_tel = StubPool(lambda _sql, _params: [bucket_row])
    buckets = ReadOnlyStorageRepository(pool_tel).query_telemetry_bucketed(t0, t1, "1h")
    assert len(buckets) == 1
    b = buckets[0]
    assert b.fc02_bits[6].duty_pct == pytest.approx(50.0)
    assert b.fc02_bits[6].any_active is True
    assert b.fc02_bits[10].duty_pct == pytest.approx(5.0)
    assert b.fc02_bits[10].any_active is True
    assert b.fc02_bits[7].duty_pct == pytest.approx(0.0)
    assert b.fc02_bits[7].any_active is False
    assert b.fc02_bits[179].duty_pct == pytest.approx(100.0)
    assert b.fc02_bits[179].any_active is True
    assert any("raw_fc02_178_186_mask & (1 << 1)" in sql for sql, _ in pool_tel.executed)

    # 2. Fouling daily dynamic bands + min_samples masking + clamped band masking
    fouling_row = (t0, -1.5, 12, 4.8, 5, 5.1, 0, None)
    pool_foul = StubPool(lambda _sql, _params: [fouling_row])
    foul_rows = ReadOnlyStorageRepository(pool_foul).query_fouling_daily(
        t0,
        t0 + timedelta(days=1),
        [("low", 400.0, 700.0), ("mid", 700.0, 1100.0), ("clamped", 0.0, 0.0)],
        model="vi",
        tz="Europe/Warsaw",
        min_samples=10,
    )
    assert len(foul_rows) == 1
    assert foul_rows[0].bands["low"].median_delta_t_c == pytest.approx(4.8)
    assert foul_rows[0].bands["low"].sample_count == 12
    assert foul_rows[0].bands["mid"].median_delta_t_c is None
    assert foul_rows[0].bands["mid"].sample_count == 5
    assert foul_rows[0].bands["clamped"].median_delta_t_c is None
    assert any(
        "COALESCE(NULLIF(dc_fan2_feedback_rpm, 0), dc_fan1_feedback_rpm, 0) > 0" in sql
        for sql, _ in pool_foul.executed
    )
    foul_sql, foul_params = pool_foul.executed[0]
    assert "WITH windowed AS" in foul_sql
    assert "comp_act_speed_rps > 0" in foul_sql
    assert "(COALESCE(raw_fc02_0_14_mask, 0) & (1 << 7)) <> 0" in foul_sql
    assert "INTERVAL '3 minutes' PRECEDING AND CURRENT ROW" in foul_sql
    assert "WHEN dc_fan2_feedback_rpm IS NOT NULL" in foul_sql
    assert "NOT COALESCE(recent_defrost, FALSE)" in foul_sql
    assert foul_params[0] == t0 - timedelta(minutes=3)

    # 2b. Bounded DHW trend sample fetch
    dhw_pool = StubPool(
        lambda _sql, _params: [
            (t0 - timedelta(minutes=30), 40.0, False),
            (t0 - timedelta(minutes=10), None, True),
            (t0, 41.2, False),
        ]
    )
    dhw_repo = ReadOnlyStorageRepository(dhw_pool)
    dhw_samples = dhw_repo.fetch_dhw_trend_samples(t0, window_minutes=60)
    assert len(dhw_samples) == 3
    assert dhw_samples[0] == (t0 - timedelta(minutes=30), 40.0, False)
    assert dhw_samples[1] == (t0 - timedelta(minutes=10), None, True)
    assert dhw_samples[2] == (t0, 41.2, False)
    dhw_sql, dhw_params = dhw_pool.executed[0]
    assert "ts >= %s AND ts <= %s" in dhw_sql
    assert "ORDER BY ts ASC" in dhw_sql
    assert dhw_params == (t0 - timedelta(minutes=60), t0)
    with pytest.raises(ValueError, match="window_minutes must be >= 1"):
        dhw_repo.fetch_dhw_trend_samples(t0, window_minutes=0)

    # 3. Diagnostics summary (missing slow tier defaults to 0/None) + series + recent_errors
    def diag_handler(sql: str, _params: Any) -> list[Any]:
        if "GROUP BY tier" in sql:
            return [("fast", 10, 9, 120.0, 250.0, 410.0, 2, 1)]
        if "time_bucket" in sql:
            return [(t0, 10, 1, 130.0, 410.0, 2, 1)]
        return [(t0, "fast", False, 410.0, 5, 1, 1, {"fc3:188:30": "timeout"})]

    diag_report = ReadOnlyStorageRepository(StubPool(diag_handler)).query_diagnostics(
        t0, t1, bucket="1h", tz="Europe/Warsaw", error_limit=20
    )
    assert diag_report.summary.fast.total_cycles == 10
    assert diag_report.summary.fast.ok_rate_pct == pytest.approx(90.0)
    assert diag_report.summary.slow.total_cycles == 0
    assert diag_report.summary.slow.ok_rate_pct is None
    assert len(diag_report.series) == 1
    assert len(diag_report.recent_errors) == 1

    # 4. Config snapshots omit blocks JSONB
    snap_pool = StubPool(
        lambda _sql, _params: [
            (t0, "abc123", "changed", {"fc3:10": {"old": 1, "new": 2}}, 95.0, 0)
        ]
    )
    snaps = ReadOnlyStorageRepository(snap_pool).query_config_snapshots(limit=10, reason="changed")
    assert len(snaps) == 1
    assert snaps[0].blocks == {}
    assert snaps[0].diff == {"fc3:10": {"old": 1, "new": 2}}
    assert all("blocks" not in sql for sql, _ in snap_pool.executed)


def test_readonly_repository_query_energy_temperature_profile() -> None:
    t_end = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    t_start_24h = t_end - timedelta(hours=24)
    cal_row = (
        "default", 0.95, 0.92, 25.0, 5.0, 120.0, 800.0, 93.0, 0.0, 0.0, 40.0, 3000.0, 18.0,
        "vi", t_end, "speed 3", 16.5, 1.07,
    )
    active_row = (
        t_start_24h + timedelta(hours=6),
        0.25, 0.25, 0.3, 0.35, 0.25, 0.1, 0.25, 0.25, 0.0, 0.0, 0.0,
        36, 0,
        4.2, 29.5, 58.0,
    )
    daily_row = (
        datetime(2026, 12, 26, 23, 0, 0, tzinfo=UTC),
        24.0, 12.0, 15.0, 16.0, 12.0, 4.0, 24.0, 24.0, 0.0, 12.0, 0.0,
        3456, 0,
        3.1, 2, 14.5,
        55.0, 60.0, 7.25,
    )
    weather_day_row = (
        datetime(2026, 12, 26, 23, 0, 0, tzinfo=UTC),
        22,  # >= 18 hours -> open_meteo
        2.85,
        88.4,
        42.6,
    )

    def handler(sql: str, _params: Any) -> list[Any]:
        if "FROM power_calibration" in sql:
            return [cal_row]
        if "FROM weather_hourly" in sql:
            return [weather_day_row]
        if "HAVING COUNT(*)" in sql:
            return [active_row]
        return [daily_row]

    pool = StubPool(handler)
    repo = ReadOnlyStorageRepository(pool)
    profile = repo.query_energy_temperature_profile(
        t_start_24h, t_end, model="direct", tz="Europe/Warsaw", now_utc=t_end
    )
    # Single pool checkout for calibration + both telemetry queries + weather join
    assert pool.checkouts == 1
    assert profile.bucket_size == "15m"
    assert profile.model == "direct"
    assert profile.daily_start == t_end - timedelta(days=30)
    assert len(profile.active_power) == 1
    assert profile.active_power[0].clean_outdoor_temp_c == pytest.approx(4.2)
    assert profile.active_power[0].avg_inlet_temp_c == pytest.approx(29.5)
    assert profile.active_power[0].avg_total_kw > 0.0
    assert profile.active_power[0].avg_comp_kw > 0.0

    assert len(profile.daily_signature) == 1
    day = profile.daily_signature[0]
    assert day.coverage_pct == pytest.approx(100.0)
    assert day.is_complete is True
    assert day.clean_outdoor_temp_c == pytest.approx(3.1)
    assert day.defrost_count == 2
    assert day.defrost_minutes == pytest.approx(14.5)
    assert day.outdoor_temp_source == "open_meteo"
    assert day.weather_temp_c == pytest.approx(2.85)
    assert day.weather_rh_pct == pytest.approx(88.4)
    assert day.weather_solar_wm2 == pytest.approx(42.6)
    assert day.est_thermal_kwh_net == pytest.approx(round(1.0593 * 55.0, 3))
    assert day.est_thermal_kwh_heating_only == pytest.approx(round(1.0593 * 60.0, 3))
    assert day.est_scop is not None
    assert day.avg_cop_carnot == pytest.approx(7.25)

    # < 18 weather hours falls back to b3_clean
    def sparse_weather_handler(sql: str, _params: Any) -> list[Any]:
        if "FROM power_calibration" in sql:
            return [cal_row]
        if "FROM weather_hourly" in sql:
            return [(datetime(2026, 12, 26, 23, 0, 0, tzinfo=UTC), 12, 2.8, 88.0, 40.0)]
        if "HAVING COUNT(*)" in sql:
            return [active_row]
        return [daily_row]

    sparse_profile = ReadOnlyStorageRepository(
        StubPool(sparse_weather_handler)
    ).query_energy_temperature_profile(
        t_start_24h, t_end, model="vi", tz="Europe/Warsaw", now_utc=t_end
    )
    assert sparse_profile.daily_signature[0].outdoor_temp_source == "b3_clean"
    assert sparse_profile.daily_signature[0].weather_temp_c is None

    # UndefinedTable on weather_hourly degrades gracefully without raising
    def missing_weather_handler(sql: str, _params: Any) -> list[Any]:
        if "FROM power_calibration" in sql:
            return [cal_row]
        if "FROM weather_hourly" in sql:
            raise psycopg.errors.UndefinedTable('relation "weather_hourly" does not exist')
        if "HAVING COUNT(*)" in sql:
            return [active_row]
        return [daily_row]

    missing_profile = ReadOnlyStorageRepository(
        StubPool(missing_weather_handler)
    ).query_energy_temperature_profile(
        t_start_24h, t_end, model="vi", tz="Europe/Warsaw", now_utc=t_end
    )
    assert missing_profile.daily_signature[0].outdoor_temp_source == "b3_clean"
    assert missing_profile.daily_signature[0].weather_temp_c is None

    active_sql, active_params = pool.executed[1]
    assert "last_defrost_ts" in active_sql
    assert "INTERVAL '3 minutes'" in active_sql
    assert "HAVING COUNT(*) >= %s" in active_sql
    assert active_params[-1] == 5  # min_samples for 15m (<= 7d)

    daily_sql, daily_params = pool.executed[2]
    # Daily base CTE MUST NOT pre-filter idle/shutdown rows
    base_section = daily_sql.split("tagged AS")[0]
    assert "comp_act_speed_rps > 0" not in base_section.split("FROM telemetry_fast")[1]
    assert "prev_defrost_ts + INTERVAL '10 minutes'" in daily_sql
    assert "FILTER (" in daily_sql
    assert daily_params[0] == profile.daily_start - timedelta(minutes=10)

    # > 7d selects 1h (min_samples=10); > 400d caps daily_start at end - 400d
    pool_long = StubPool(handler)
    long_profile = ReadOnlyStorageRepository(pool_long).query_energy_temperature_profile(
        t_end - timedelta(days=450), t_end, model="vi", tz="Europe/Warsaw", now_utc=t_end
    )
    assert long_profile.bucket_size == "1h"
    assert long_profile.daily_start == t_end - timedelta(days=400)
    assert pool_long.executed[1][1][-1] == 10


def test_weather_upsert_queries_live_snapshot_and_undefined_table_fallback() -> None:
    t_now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    exec_log: list[tuple[str, Any]] = []

    def upsert_handler(sql: str, params: Any) -> list[Any]:
        exec_log.append((sql, params))
        return []

    repo = StorageRepository(
        "postgresql://stub", connect_fn=lambda *_a, **_kw: StubConnection(upsert_handler)
    )
    upserted = repo.upsert_weather_hourly(
        [
            WeatherHourlyRow(
                ts=t_now,
                temperature_2m=2.1,
                relative_humidity_2m=89.0,
                dew_point_2m=0.5,
                model="icon_seamless",
                fetched_at=t_now,
            ),
            # All-null row must be skipped
            WeatherHourlyRow(ts=t_now + timedelta(hours=1), model="icon_seamless"),
        ]
    )
    assert upserted == 1
    assert len(exec_log) == 1
    assert "ON CONFLICT (ts) DO UPDATE" in exec_log[0][0]

    w_row = (
        t_now,
        2.1, 89.0, 0.5, 80.0, 12.0, 0.0, 3, 45.0, 10.0, 35.0, 1018.0,
        "icon_seamless", t_now,
    )
    w_future = (
        t_now + timedelta(hours=1),
        1.8, 91.0, 0.4, 85.0, 10.0, 0.2, 61, 20.0, 5.0, 15.0, 1017.0,
        "icon_seamless", t_now,
    )

    def weather_handler(sql: str, _params: Any) -> list[Any]:
        if "LIMIT 1" in sql:
            return [w_row]
        if "ts > %s" in sql:
            return [w_future]
        return [w_row]

    w_pool = StubPool(weather_handler)
    ro = ReadOnlyStorageRepository(w_pool)
    res = ro.query_weather(
        t_now - timedelta(hours=6),
        t_now + timedelta(hours=6),
        now_utc=t_now,
        include_forecast=True,
        forecast_hours=48,
    )
    assert w_pool.checkouts == 1
    assert res.current is not None and res.current.temperature_2m == pytest.approx(2.1)
    assert len(res.history) == 1
    assert len(res.forecast) == 1 and res.forecast[0].ts == t_now + timedelta(hours=1)

    with pytest.raises(ValueError, match="forecast_hours"):
        ro.query_weather(t_now - timedelta(hours=1), t_now, now_utc=t_now, forecast_hours=200)

    # Missing weather_hourly returns None / empty WeatherQueryResult without raising
    def missing_weather(_sql: str, _params: Any) -> list[Any]:
        raise psycopg.errors.UndefinedTable('relation "weather_hourly" does not exist')

    ro_missing = ReadOnlyStorageRepository(StubPool(missing_weather))
    assert ro_missing.fetch_current_weather(t_now) is None
    empty_res = ro_missing.query_weather(
        t_now - timedelta(hours=6), t_now, now_utc=t_now, include_forecast=True
    )
    assert empty_res.current is None
    assert empty_res.history == []
    assert empty_res.forecast == []

    # fetch_live_snapshot runs on a single pool checkout and tolerates missing weather_hourly
    cal_row = (
        "default", 0.95, 0.92, 25.0, 5.0, 120.0, 800.0, 93.0, 0.0, 0.0, 40.0, 3000.0, 18.0,
        "vi", t_now, "speed 3", 16.5, 1.07,
    )

    def live_handler(sql: str, _params: Any) -> list[Any]:
        if "FROM power_calibration" in sql:
            return [cal_row]
        if "FROM weather_hourly" in sql:
            raise psycopg.errors.UndefinedTable("missing")
        return []

    live_pool = StubPool(live_handler)
    snap = ReadOnlyStorageRepository(live_pool).fetch_live_snapshot(t_now)
    assert live_pool.checkouts == 1
    assert snap.latest_telemetry is None
    assert snap.current_weather is None

    # fetch_latest_settings_snapshot runs on a single pool checkout and reads blocks + target temp
    def settings_handler(sql: str, _params: Any) -> list[Any]:
        if "FROM power_calibration" in sql:
            return [cal_row]
        if "FROM config_snapshots" in sql:
            return [
                (
                    t_now,
                    "snap-fp",
                    "startup",
                    {"raw_fc03_fw_325_329": [1, 3, 2, 2325, 0]},
                    {},
                    125.0,
                    0,
                )
            ]
        return [
            (
                t_now,
                3.4,
                29.5,
                {"active_target_temp_candidate": 30.8},
            )
        ]

    settings_pool = StubPool(settings_handler)
    s_data = ReadOnlyStorageRepository(settings_pool).fetch_latest_settings_snapshot()
    assert settings_pool.checkouts == 1
    assert s_data.snapshot is not None
    assert s_data.snapshot.blocks["raw_fc03_fw_325_329"] == [1, 3, 2, 2325, 0]
    assert s_data.calibration.estimated_flow_lpm == pytest.approx(16.5)
    assert s_data.outdoor_temp_c == pytest.approx(3.4)
    assert s_data.inlet_temp_c == pytest.approx(29.5)
    assert s_data.active_target_temp_c == pytest.approx(30.8)


def test_phase4b_calibration_fallback_leader_lock_and_control_repos() -> None:
    from sprsun_monitor.storage.control_repository import ControlWriteRepository
    from sprsun_monitor.storage.models import (
        CalibrationPatch,
        ControlSchemaNotReadyError,
        ControlStaleStateError,
    )
    from sprsun_monitor.storage.repository import _opt_jsonb

    t_now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)
    assert _opt_jsonb(None) is None
    assert _opt_jsonb(True) is not None

    # 1. Pre-migration-003 UndefinedColumn fallback on _fetch_active_calibration
    def pre003_cal(sql: str, _params: Any) -> list[Any]:
        if "estimated_flow_lpm" in sql:
            raise psycopg.errors.UndefinedColumn("column estimated_flow_lpm does not exist")
        return [
            (
                "default", 0.95, 0.92, 25.0, 5.0, 120.0, 800.0, 93.0, 0.0, 0.0, 40.0, 3000.0, 18.0,
                "vi", t_now, "pre003",
            )
        ]

    cal = ReadOnlyStorageRepository(StubPool(pre003_cal)).get_active_calibration()
    assert cal.estimated_flow_lpm == pytest.approx(16.5)
    assert cal.glycol_heat_cap_wh_per_l_k == pytest.approx(1.07)

    # 2. Leader lock liveness uses SELECT 1 without re-calling pg_try_advisory_lock
    leader_sql: list[str] = []

    def leader_handler(sql: str, _params: Any) -> list[Any]:
        leader_sql.append(sql.strip())
        if "pg_try_advisory_lock" in sql:
            return [(True,)]
        return [(1,)]

    leader_repo = StorageRepository(
        "postgresql://stub", connect_fn=lambda *_a, **_kw: StubConnection(leader_handler)
    )
    assert leader_repo.acquire_leader_lock() is True
    assert leader_repo.ensure_leader_lock() is True
    assert sum("pg_try_advisory_lock" in s for s in leader_sql) == 1
    assert any("SELECT 1" in s for s in leader_sql)
    leader_repo.close()

    # acquire_leader_lock returns False and closes connection cleanly
    conns_false: list[StubConnection] = []

    def make_false_conn(*_a: Any, **_kw: Any) -> StubConnection:
        c = StubConnection(lambda _sql, _p: [(False,)])
        conns_false.append(c)
        return c

    loser = StorageRepository("postgresql://stub", connect_fn=make_false_conn)
    assert loser.acquire_leader_lock() is False
    assert conns_false[0].closed is True

    # 3. get_control_queue_summary preserves latest_fast_diag even when control_commands missing
    def summary_pre003(sql: str, _params: Any) -> list[Any]:
        if "FROM poll_diagnostics" in sql:
            return [(t_now, "fast", True, 110.0, 5, 0, 0, {})]
        raise psycopg.errors.UndefinedTable('relation "control_commands" does not exist')

    summary = ReadOnlyStorageRepository(StubPool(summary_pre003)).get_control_queue_summary(t_now)
    assert summary.latest_fast_diag is not None
    assert summary.pending_count == 0
    assert summary.writes_last_hour == 0

    # 4. ControlWriteRepository maps UndefinedColumn to ControlSchemaNotReadyError
    def missing_col(_sql: str, _params: Any) -> list[Any]:
        raise psycopg.errors.UndefinedColumn("missing column")

    with pytest.raises(ControlSchemaNotReadyError):
        ControlWriteRepository(StubPool(missing_col)).update_active_calibration(
            CalibrationPatch(notes="test"), t_now, now_utc=t_now
        )

    # 5. ControlWriteRepository checks expected_updated_at CAS before idempotent noop
    db_cal_row = (
        1, "default", 0.95, 0.92, 25.0, 5.0, 120.0, 800.0, 93.0, 0.0, 0.0, 40.0, 3000.0, 18.0,
        "vi", t_now, "same", 16.5, 1.07,
    )
    rw_pool = StubPool(lambda _sql, _p: [db_cal_row])
    rw_repo = ControlWriteRepository(rw_pool)
    with pytest.raises(ControlStaleStateError):
        rw_repo.update_active_calibration(
            CalibrationPatch(notes="same"), t_now - timedelta(seconds=5), now_utc=t_now
        )
    # Matching CAS + identical value returns without issuing UPDATE
    noop_cal = rw_repo.update_active_calibration(
        CalibrationPatch(notes="same"), t_now, now_utc=t_now + timedelta(seconds=10)
    )
    assert noop_cal.updated_at == t_now
    assert not any("UPDATE power_calibration" in sql for sql, _ in rw_pool.executed)

    # 6. CalibrationPatch rejects empty patch and explicit None on NOT NULL fields
    with pytest.raises(ValueError, match="at least one field"):
        CalibrationPatch()
    with pytest.raises(ValueError, match="cannot be null"):
        CalibrationPatch(pump_min_w=None)
    clear_notes = CalibrationPatch(notes=None)
    assert "notes" in clear_notes.model_fields_set and clear_notes.notes is None


def test_readonly_repository_query_energy_calendar_month_year_and_fallback() -> None:
    t_now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    cal_row = (
        "default", 0.95, 0.92, 25.0, 5.0, 120.0, 800.0, 93.0, 0.0, 0.0, 40.0, 3000.0, 18.0,
        "vi", t_now, "test", 16.5, 1.07,
    )

    def make_handler(*, missing_weather: bool = False) -> Any:
        def _handler(sql: str, _params: Any) -> list[Any]:
            if "FROM power_calibration" in sql:
                return [cal_row]
            if "SELECT MIN(ts), MAX(ts)" in sql:
                return [(datetime(2025, 11, 1, tzinfo=UTC), t_now)]
            if "FROM telemetry_fast" in sql:
                # slot 15: valid_hours=24, comp_run=10, motor=12, vi=13, fan=10, fan_c=2,
                # pump=24, pump_c=24, chassis=0, crank=0, backup=0, count=3400, gaps=0, b3=2.5
                return [
                    (15, 24.0, 10.0, 12.0, 13.0, 10.0, 2.0, 24.0, 24.0, 0.0, 0.0, 0.0, 3400, 0, 2.5)
                ]
            if "FROM weather_hourly" in sql:
                if missing_weather:
                    raise psycopg.errors.UndefinedTable('relation "weather_hourly" does not exist')
                return [(15, 24, 1.2)]
            return []

        return _handler

    # Month mode: November has 30 buckets; prefers Open-Meteo over clean B3
    repo = ReadOnlyStorageRepository(StubPool(make_handler(missing_weather=False)))
    nov = repo.query_energy_calendar(
        mode="month", year=2026, month=11, model="vi", tz="Europe/Warsaw", now_utc=t_now
    )
    assert nov.mode == "month"
    assert nov.year == 2026
    assert nov.month == 11
    assert len(nov.buckets) == 30
    assert nov.available_years == [2026, 2025]
    d15 = nov.buckets[14]
    assert d15.index == 15
    assert d15.total_kwh is not None and d15.total_kwh > 0
    assert d15.avg_outdoor_temp_c == pytest.approx(1.2)
    assert d15.outdoor_temp_source == "open_meteo"
    assert nov.buckets[0].total_kwh is None

    # Leap February 2024 has 29 buckets; missing weather_hourly falls back to clean B3
    repo_no_wx = ReadOnlyStorageRepository(StubPool(make_handler(missing_weather=True)))
    feb = repo_no_wx.query_energy_calendar(
        mode="month", year=2024, month=2, model="direct", tz="Europe/Warsaw", now_utc=t_now
    )
    assert len(feb.buckets) == 29
    assert feb.buckets[14].avg_outdoor_temp_c == pytest.approx(2.5)
    assert feb.buckets[14].outdoor_temp_source == "b3_clean"

    # Year mode returns 12 monthly buckets
    yr = repo.query_energy_calendar(
        mode="year", year=2026, model="vi", tz="Europe/Warsaw", now_utc=t_now
    )
    assert yr.mode == "year"
    assert yr.month is None
    assert len(yr.buckets) == 12


def test_aux_config_key_resolution_redaction_and_storage_repositories() -> None:
    from pathlib import Path

    from sprsun_monitor.config import (
        AuxConfig,
        load_aux_devices,
        redact_secrets,
        resolve_aux_device_key,
    )
    from sprsun_monitor.storage.models import AuxDeviceReadingRow, AuxPollDiagnosticRow

    # Load real committed config/aux_devices.yaml (zero secrets)
    cfg_path = Path(__file__).resolve().parents[1] / "config" / "aux_devices.yaml"
    aux_devices = load_aux_devices(cfg_path)
    assert len(aux_devices.devices) == 2
    thermo = aux_devices.get_by_key("indoor_thermostat")
    plug = aux_devices.get_by_key("dhw_heater_plug")
    assert thermo is not None and thermo.role == "indoor_thermostat"
    assert thermo.dps_map["temp_c"].scale_divisor == 2.0
    assert thermo.dps_map["setpoint_c"].scale_divisor == 2.0
    assert plug is not None and plug.role == "dhw_heater_plug"
    assert plug.heating_threshold_w == 500.0
    assert plug.active_power_min_w == 50.0
    assert plug.dps_map["power_w"].scale_divisor == 10.0

    # Key resolution handles shell-sensitive chars (`, <, $) and warns on wrong length
    special_key = "ab`cd<ef$gh12345"
    assert len(special_key) == 16
    val, warns = resolve_aux_device_key(
        thermo, environ={"SPRSUN_AUX_KEY_INDOOR_THERMOSTAT": special_key}, env_file=None
    )
    assert val == special_key
    assert warns == []

    bad_key = "too_short$`<"
    val2, warns2 = resolve_aux_device_key(
        plug, environ={"SPRSUN_AUX_KEY_DHW_HEATER_PLUG": bad_key}, env_file=None
    )
    assert val2 == bad_key
    assert len(warns2) == 1
    assert "length 12" in warns2[0]
    assert bad_key not in warns2[0]

    missing_val, missing_warns = resolve_aux_device_key(thermo, environ={}, env_file=None)
    assert missing_val is None
    assert len(missing_warns) == 1

    assert redact_secrets(f"err={special_key}", [special_key, None]) == "err=[REDACTED]"
    aux_cfg = AuxConfig(_env_file=None)  # type: ignore[call-arg]
    assert aux_cfg.enabled is True
    assert aux_cfg.poll_interval_s == 60.0

    # StorageRepository.persist_aux_cycle writes readings + diagnostics in one transaction
    t_now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=UTC)
    executed: list[tuple[str, Any]] = []

    def write_handler(sql: str, params: Any) -> list[Any]:
        executed.append((sql, params))
        return []

    w_repo = StorageRepository(
        "postgresql://stub", connect_fn=lambda *_a, **_kw: StubConnection(write_handler)
    )
    w_repo.persist_aux_cycle(
        [
            AuxDeviceReadingRow(
                ts=t_now,
                device_key="indoor_thermostat",
                role="indoor_thermostat",
                temp_c=22.5,
                setpoint_c=22.0,
                switch_on=True,
                is_heating=True,
                raw_dps={"1": True, "2": 44, "3": 45},
            )
        ],
        [
            AuxPollDiagnosticRow(
                ts=t_now,
                device_key="indoor_thermostat",
                ok=True,
                latency_ms=42.5,
            )
        ],
    )
    assert any("INSERT INTO aux_device_readings" in sql for sql, _ in executed)
    assert any("INSERT INTO aux_poll_diagnostics" in sql for sql, _ in executed)

    # ReadOnlyStorageRepository.fetch_aux_live, query_aux_history, query_dhw_heater_energy
    def aux_read_handler(sql: str, _params: Any) -> list[Any]:
        if "FROM aux_device_readings" in sql and "DISTINCT ON" in sql:
            return [
                (
                    t_now,
                    "indoor_thermostat",
                    "indoor_thermostat",
                    22.5,
                    22.0,
                    None,
                    None,
                    None,
                    None,
                    True,
                    True,
                    {"3": 45},
                )
            ]
        if "FROM aux_poll_diagnostics" in sql:
            return [(t_now, "indoor_thermostat", True, 42.5, None)]
        if "time_bucket" in sql:
            return [
                (
                    t_now,
                    "indoor_thermostat",
                    "indoor_thermostat",
                    22.5,
                    22.0,
                    None,
                    None,
                    None,
                    None,
                    True,
                    5,
                )
            ]
        if "WITH lagged AS" in sql:
            return [(10, 1.2543, 0.6512, 1, 1985.4)]
        return []

    ro_pool = StubPool(aux_read_handler)
    ro = ReadOnlyStorageRepository(ro_pool)
    live = ro.fetch_aux_live(["indoor_thermostat"])
    assert ro_pool.checkouts == 1
    assert "indoor_thermostat" in live
    assert live["indoor_thermostat"].latest_reading is not None
    assert live["indoor_thermostat"].latest_reading.temp_c == pytest.approx(22.5)
    assert live["indoor_thermostat"].last_diagnostic is not None
    assert live["indoor_thermostat"].last_diagnostic.ok is True

    hist = ro.query_aux_history(
        t_now - timedelta(hours=1), t_now, role="indoor_thermostat", bucket_minutes=5
    )
    assert len(hist) == 1
    assert hist[0].indoor_temp_c == pytest.approx(22.5)
    assert hist[0].sample_count == 5

    heater = ro.query_dhw_heater_energy(t_now - timedelta(hours=2), t_now)
    assert heater.dhw_heater_kwh == pytest.approx(1.2543)
    assert heater.dhw_heater_active_hours == pytest.approx(0.651)
    assert heater.dhw_heater_cycles == 1
    assert heater.dhw_heater_peak_w == pytest.approx(1985.4)
    assert heater.sample_count == 10

    # Pre-migration-004 UndefinedTable degrades cleanly on all 3 RO methods
    def missing_aux(_sql: str, _params: Any) -> list[Any]:
        raise psycopg.errors.UndefinedTable('relation "aux_device_readings" does not exist')

    ro_pre004 = ReadOnlyStorageRepository(StubPool(missing_aux))
    assert ro_pre004.fetch_aux_live() == {}
    assert ro_pre004.query_aux_history(t_now - timedelta(hours=1), t_now) == []
    empty_heater = ro_pre004.query_dhw_heater_energy(t_now - timedelta(hours=1), t_now)
    assert empty_heater.dhw_heater_kwh is None
    assert empty_heater.sample_count == 0
