"""Opt-in TimescaleDB end-to-end integration tests (`pytest -m integration -v`)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from typer.testing import CliRunner

from sprsun_monitor.cli.app import app
from sprsun_monitor.storage.models import (
    ConfigSnapshotRow,
    PollDiagnosticRow,
    TelemetryFastRow,
)
from sprsun_monitor.storage.repository import StorageRepository

pytestmark = pytest.mark.integration


def _require_test_dsn() -> str:
    dsn = os.getenv("SPRSUN_TEST_DB_URL", "").strip()
    if not dsn:
        pytest.skip("SPRSUN_TEST_DB_URL is not set; skipping TimescaleDB integration test.")
    return dsn


def test_timescaledb_end_to_end_pipeline_and_retroactive_calibration() -> None:
    dsn = _require_test_dsn()
    # Isolated far-future timestamp window so tests never collide with real telemetry.
    base_ts = datetime(2099, 1, 1, 0, 0, 0, tzinfo=UTC)
    window_end = base_ts + timedelta(hours=2)
    runner = CliRunner()

    with StorageRepository(dsn) as repo:
        # 1. Migrations are idempotent.
        repo.migrate()
        assert repo.migrate() == []
        statuses = repo.migration_status()
        assert any(s.version == "001_initial_schema.sql" and s.applied for s in statuses)

        with psycopg.connect(dsn) as conn:
            orig_cal = conn.execute(
                """
                SELECT pump_var_w, fan_ref_rpm
                FROM power_calibration
                WHERE is_active = TRUE
                LIMIT 1
                """
            ).fetchone()
            hypertables = {
                row[0]
                for row in conn.execute(
                    "SELECT hypertable_name FROM timescaledb_information.hypertables"
                ).fetchall()
            }
            assert "telemetry_fast" in hypertables
            assert "poll_diagnostics" in hypertables

        try:
            # 2. Insert synthetic multi-cycle telemetry, diagnostics, and config snapshot.
            rows = [
                TelemetryFastRow(
                    ts=base_ts + timedelta(minutes=idx * 10),
                    inlet_temp_c=35.0 + idx,
                    outlet_temp_c=40.0 + idx,
                    outdoor_temp_c=-2.0,
                    hot_water_temp_c=47.0,
                    comp_act_speed_rps=50.0,
                    motor_power_kw=1.4,
                    motor_voltage_v=136,
                    motor_current_a=5.9,
                    dc_fan2_feedback_rpm=800,
                    pump_output_pct=100.0,
                    raw_fc02_0_14_mask=(1 << 8) | (1 << 9),
                    interval_s=600.0 if idx > 0 else None,
                    gap_capped=(idx == 0),
                    valid_hours=(10.0 / 60.0) if idx > 0 else 0.0,
                    compressor_run_hours=(10.0 / 60.0) if idx > 0 else 0.0,
                    motor_kwh_raw=1.4 * (10.0 / 60.0) if idx > 0 else 0.0,
                    motor_vi_kvah=1.39 * (10.0 / 60.0) if idx > 0 else 0.0,
                    fan_on_hours=(10.0 / 60.0) if idx > 0 else 0.0,
                    fan_cubic_hours=((800.0 / 1000.0) ** 3) * (10.0 / 60.0) if idx > 0 else 0.0,
                    pump_on_hours=(10.0 / 60.0) if idx > 0 else 0.0,
                    pump_cubic_hours=(10.0 / 60.0) if idx > 0 else 0.0,
                    poll_latency_ms=80.0,
                )
                for idx in range(6)
            ]
            diags = [
                PollDiagnosticRow(
                    ts=r.ts,
                    tier="fast",
                    ok=True,
                    poll_latency_ms=80.0,
                    batches_count=5,
                )
                for r in rows
            ]
            snap = ConfigSnapshotRow(
                ts=base_ts,
                fingerprint="integration-test-fp",
                reason="startup",
                blocks={"raw_fc03_fw_325_329": [10, 20, 30, 2325, 1]},
                diff={},
                poll_latency_ms=120.0,
            )
            repo.persist_batch(rows, diags, [snap])

            # 3. Verify query_energy across all supported buckets.
            for bucket in ("raw", "15m", "1h", "1d"):
                summary = repo.query_energy(base_ts, window_end, bucket=bucket)
                assert summary.sample_count == 6
                assert summary.gap_capped_count == 1
                assert summary.totals.total_kwh_vi > 0.0

            before = repo.query_energy(base_ts, window_end, bucket="raw")

            # 4. Retroactive SQL calibration update immediately changes historical queries.
            with psycopg.connect(dsn) as conn:
                conn.execute(
                    """
                    UPDATE power_calibration
                    SET pump_var_w = %s, fan_ref_rpm = %s
                    WHERE is_active = TRUE
                    """,
                    (120.0, 400.0),
                )
                conn.commit()

            after = repo.query_energy(base_ts, window_end, bucket="raw")
            assert after.totals.pump_kwh > before.totals.pump_kwh
            assert after.totals.fan_kwh > before.totals.fan_kwh
            assert after.totals.total_kwh_vi > before.totals.total_kwh_vi

            # 5. CLI query matches repository output.
            cli_res = runner.invoke(
                app,
                [
                    "energy",
                    "--db-url",
                    dsn,
                    "--from",
                    base_ts.isoformat(),
                    "--to",
                    window_end.isoformat(),
                    "--json",
                ],
            )
            assert cli_res.exit_code == 0, cli_res.output
            payload = json.loads(cli_res.output)
            assert payload["sample_count"] == 6
            assert payload["totals"]["pump_kwh"] == pytest.approx(after.totals.pump_kwh)
        finally:
            with psycopg.connect(dsn) as conn:
                conn.execute(
                    "DELETE FROM telemetry_fast WHERE ts >= %s AND ts < %s",
                    (base_ts, window_end),
                )
                conn.execute(
                    "DELETE FROM poll_diagnostics WHERE ts >= %s AND ts < %s",
                    (base_ts, window_end),
                )
                conn.execute(
                    "DELETE FROM config_snapshots WHERE ts >= %s AND ts < %s",
                    (base_ts, window_end),
                )
                if orig_cal is not None:
                    conn.execute(
                        """
                        UPDATE power_calibration
                        SET pump_var_w = %s, fan_ref_rpm = %s
                        WHERE is_active = TRUE
                        """,
                        (orig_cal[0], orig_cal[1]),
                    )
                conn.commit()
