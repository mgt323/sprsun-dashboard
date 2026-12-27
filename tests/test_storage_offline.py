"""Offline unit tests for MigrationRunner and StorageRepository with stub cursors."""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import psycopg_pool
import pytest

from sprsun_monitor.storage.migrator import MigrationChecksumError, MigrationRunner
from sprsun_monitor.storage.models import StorageTimeoutError, StorageUnavailableError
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
    assert [m.version for m in discovered] == ["001_initial_schema.sql"]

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
    assert len(st_before) == 1
    assert st_before[0].applied is False

    # First migrate applies 001
    applied = runner.migrate(conn)
    assert applied == ["001_initial_schema.sql"]
    assert any("pg_advisory_xact_lock" in sql for sql, _ in conn.executed)

    # Second migrate is idempotent
    assert runner.migrate(conn) == []
    st_after = runner.status(conn)
    assert st_after[0].applied is True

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
    )

    def handler(sql: str, _params: Any) -> list[Any]:
        executed_sql.append(sql)
        if "FROM power_calibration" in sql:
            return [cal_row]
        if "time_bucket" in sql:
            # Bucket 1: 9 samples, avg_inlet=30.0; Bucket 2: 1 sample, avg_inlet=40.0
            # Weighted average must be (9*30 + 1*40)/10 = 31.0 (NOT unweighted 35.0)
            return [
                (
                    start,
                    1.0, 0.5, 0.7, 0.7, 0.5, 0.25, 1.0, 1.0, 0.0, 0.0, 0.0,
                    9, 0,
                    30.0, 35.0, 0.0, 45.0, 40.0, 80.0,
                ),
                (
                    start + timedelta(hours=1),
                    0.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.5, 0.5, 0.0, 0.0, 0.0,
                    1, 1,
                    40.0, 45.0, 2.0, 46.0, 0.0, 100.0,
                ),
            ]
        # Empty raw range returns coalesced zeros
        return [(0.0,) * 11 + (0, 0, None, None, None, None, None, None)]

    repo = StorageRepository(
        "postgresql://stub", connect_fn=lambda *_a, **_kw: StubConnection(handler)
    )

    raw = repo.query_energy(start, end, bucket="raw")
    assert raw.sample_count == 0
    assert raw.totals.total_kwh_vi == 0.0
    assert raw.coverage_pct == 0.0

    bucketed = repo.query_energy(start, end, bucket="1h", model="direct")
    assert bucketed.model == "direct"
    assert len(bucketed.buckets) == 2
    assert bucketed.sample_count == 10
    assert bucketed.gap_capped_count == 1
    assert bucketed.avg_inlet_temp_c == pytest.approx(31.0)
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
        "vi", spring_start, "fixed speed 3 pump",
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
        "vi", start, "speed 3",
    )

    def energy_handler(sql: str, _params: Any) -> list[Any]:
        if "FROM power_calibration" in sql:
            assert "ORDER BY is_active DESC, id DESC" in sql
            return [cal_row]
        return [(0.0,) * 11 + (0, 0, None, None, None, None, None, None)]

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
        "vi", t_end, "speed 3",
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
    )

    def handler(sql: str, _params: Any) -> list[Any]:
        if "FROM power_calibration" in sql:
            return [cal_row]
        if "HAVING COUNT(*)" in sql:
            return [active_row]
        return [daily_row]

    pool = StubPool(handler)
    repo = ReadOnlyStorageRepository(pool)
    profile = repo.query_energy_temperature_profile(
        t_start_24h, t_end, model="direct", tz="Europe/Warsaw"
    )
    # Single pool checkout for calibration + both queries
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
        t_end - timedelta(days=450), t_end, model="vi", tz="Europe/Warsaw"
    )
    assert long_profile.bucket_size == "1h"
    assert long_profile.daily_start == t_end - timedelta(days=400)
    assert pool_long.executed[1][1][-1] == 10
