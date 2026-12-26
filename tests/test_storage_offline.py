"""Offline unit tests for MigrationRunner and StorageRepository with stub cursors."""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from sprsun_monitor.storage.migrator import MigrationChecksumError, MigrationRunner
from sprsun_monitor.storage.models import StorageUnavailableError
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
