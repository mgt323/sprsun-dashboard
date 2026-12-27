"""Opt-in TimescaleDB end-to-end integration tests (`pytest -m integration -v`).

IMPORTANT: Target a dedicated isolated test database (e.g. `sprsun_test`), never the live
`sprsun` database actively written by the `poller` container.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import psycopg
import psycopg_pool
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from sprsun_monitor.api import create_app
from sprsun_monitor.cli.app import app
from sprsun_monitor.config import ApiConfig, DatabaseConfig
from sprsun_monitor.energy.integrator import invert_comp_power_band_kw
from sprsun_monitor.storage.models import (
    ConfigSnapshotRow,
    PollDiagnosticRow,
    TelemetryFastRow,
)
from sprsun_monitor.storage.read_repository import ReadOnlyStorageRepository
from sprsun_monitor.storage.repository import StorageRepository

pytestmark = pytest.mark.integration

_DBNAME_KV_RE = re.compile(r"(?:^|\s)dbname=([^\s]+)")


def _extract_db_name(dsn: str) -> str:
    if "://" in dsn:
        return urlparse(dsn).path.lstrip("/").strip()
    match = _DBNAME_KV_RE.search(dsn)
    return match.group(1).strip("'\"") if match else ""


def _require_test_dsn() -> str:
    dsn = os.getenv("SPRSUN_TEST_DB_URL", "").strip()
    if not dsn:
        pytest.skip("SPRSUN_TEST_DB_URL is not set; skipping TimescaleDB integration test.")
    db_name = _extract_db_name(dsn).lower()
    if db_name == "sprsun" and os.getenv("SPRSUN_ALLOW_LIVE_DB_TEST", "").strip() != "1":
        pytest.fail(
            "Refusing to run synthetic/mutating integration tests against live 'sprsun' database. "
            "Target a dedicated 'sprsun_test' database "
            "(SPRSUN_TEST_DB_URL=postgresql://sprsun:<pw>@127.0.0.1:5432/sprsun_test) "
            "or set SPRSUN_ALLOW_LIVE_DB_TEST=1 to explicitly override."
        )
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


def test_phase3_readonly_pool_dst_fc02_fouling_and_api_end_to_end() -> None:
    dsn = _require_test_dsn()
    warsaw = ZoneInfo("Europe/Warsaw")

    # 2099-03-29 (last Sunday of March): Poland spring-forward day (23 hours)
    spring_local = datetime(2099, 3, 29, 0, 0, 0, tzinfo=warsaw)
    spring_start = spring_local.astimezone(UTC)
    spring_end = (spring_local + timedelta(days=1)).astimezone(UTC)
    assert (spring_end - spring_start) == timedelta(hours=23)

    # 2099-10-25 (last Sunday of October): Poland fall-back day (25 hours)
    fall_local = datetime(2099, 10, 25, 0, 0, 0, tzinfo=warsaw)
    fall_start = fall_local.astimezone(UTC)
    fall_end = (fall_local + timedelta(days=1)).astimezone(UTC)
    assert (fall_end - fall_start) == timedelta(hours=25)

    with StorageRepository(dsn) as write_repo:
        write_repo.migrate()

        # Build synthetic spring-day rows:
        # - 12 steady-state mid-band heating rows (delta_t = 5.0 C; 1 with single-sample FC02 pulse)
        # - 3 defrost rows (fan1=0, fan2=0, delta_t = 12.0 C -> MUST be excluded from fouling)
        # - 3 morning tank-bleed rows (B8 > B2 + 0.5, delta_t = 1.0 C -> MUST be excluded)
        # - 2 low-band rows (delta_t = 3.0 C -> < min_samples=10, MUST be masked to None)
        spring_rows: list[TelemetryFastRow] = []
        t = spring_start + timedelta(hours=6)

        for idx in range(12):
            ts_row = t + timedelta(seconds=25 * idx)
            # Mid band (~1.5 kW AC in VI): V=150, I=6.0 -> sqrt(3)*150*6*0.92/0.95 + 25 ~ 1534 W
            mask0 = (1 << 6) | (1 << 8) | ((1 << 10) if idx == 5 else 0)
            mask178 = (1 << 1) if idx == 5 else 0
            spring_rows.append(
                TelemetryFastRow(
                    ts=ts_row,
                    inlet_temp_c=30.0,
                    outlet_temp_c=35.0,
                    outdoor_temp_c=1.0,
                    hot_water_temp_c=34.0,
                    comp_act_speed_rps=50.0,
                    motor_power_kw=1.4,
                    motor_voltage_v=150,
                    motor_current_a=6.0,
                    dc_fan1_feedback_rpm=0,
                    dc_fan2_feedback_rpm=500,
                    pump_output_pct=100.0,
                    raw_fc02_0_14_mask=mask0,
                    raw_fc02_178_186_mask=mask178,
                    valid_hours=25.0 / 3600.0,
                    compressor_run_hours=25.0 / 3600.0,
                    motor_kwh_raw=1.4 * (25.0 / 3600.0),
                    motor_vi_kvah=1.55 * (25.0 / 3600.0),
                    pump_on_hours=25.0 / 3600.0,
                    pump_cubic_hours=25.0 / 3600.0,
                    poll_latency_ms=90.0,
                )
            )

        # Defrost rows (both fan feedbacks = 0): last defrost row at t + 10m + 50s
        for idx in range(3):
            ts_row = t + timedelta(minutes=10, seconds=25 * idx)
            spring_rows.append(
                TelemetryFastRow(
                    ts=ts_row,
                    inlet_temp_c=25.0,
                    outlet_temp_c=37.0,
                    outdoor_temp_c=0.0,
                    hot_water_temp_c=34.0,
                    comp_act_speed_rps=55.0,
                    motor_power_kw=1.4,
                    motor_voltage_v=150,
                    motor_current_a=6.0,
                    dc_fan1_feedback_rpm=0,
                    dc_fan2_feedback_rpm=0,
                    pump_output_pct=100.0,
                    raw_fc02_0_14_mask=(1 << 8),
                    raw_fc02_178_186_mask=0,
                    valid_hours=25.0 / 3600.0,
                    poll_latency_ms=95.0,
                )
            )

        last_defrost_ts = t + timedelta(minutes=10, seconds=50)
        # Post-defrost soak rows (+60 s and +150 s after last defrost -> MUST be excluded)
        for offset_s in (60, 150):
            spring_rows.append(
                TelemetryFastRow(
                    ts=last_defrost_ts + timedelta(seconds=offset_s),
                    inlet_temp_c=30.0,
                    outlet_temp_c=39.0,
                    outdoor_temp_c=38.0,
                    hot_water_temp_c=34.0,
                    comp_act_speed_rps=50.0,
                    motor_power_kw=1.4,
                    motor_voltage_v=150,
                    motor_current_a=6.0,
                    dc_fan1_feedback_rpm=0,
                    dc_fan2_feedback_rpm=500,
                    pump_output_pct=100.0,
                    raw_fc02_0_14_mask=(1 << 8),
                    raw_fc02_178_186_mask=0,
                    valid_hours=25.0 / 3600.0,
                    poll_latency_ms=90.0,
                )
            )

        # Steady mid-band recovery rows (+240 s and +265 s after last defrost -> MUST be included)
        for offset_s in (240, 265):
            spring_rows.append(
                TelemetryFastRow(
                    ts=last_defrost_ts + timedelta(seconds=offset_s),
                    inlet_temp_c=30.0,
                    outlet_temp_c=35.0,
                    outdoor_temp_c=1.0,
                    hot_water_temp_c=34.0,
                    comp_act_speed_rps=50.0,
                    motor_power_kw=1.4,
                    motor_voltage_v=150,
                    motor_current_a=6.0,
                    dc_fan1_feedback_rpm=0,
                    dc_fan2_feedback_rpm=500,
                    pump_output_pct=100.0,
                    raw_fc02_0_14_mask=(1 << 8),
                    raw_fc02_178_186_mask=0,
                    valid_hours=25.0 / 3600.0,
                    poll_latency_ms=90.0,
                )
            )

        # Tank-bleed rows (B8 = 40.0 > B2 + 0.5 = 35.5)
        for idx in range(3):
            ts_row = t + timedelta(minutes=20, seconds=25 * idx)
            spring_rows.append(
                TelemetryFastRow(
                    ts=ts_row,
                    inlet_temp_c=34.0,
                    outlet_temp_c=35.0,
                    outdoor_temp_c=1.0,
                    hot_water_temp_c=40.0,
                    comp_act_speed_rps=50.0,
                    motor_power_kw=1.4,
                    motor_voltage_v=150,
                    motor_current_a=6.0,
                    dc_fan1_feedback_rpm=0,
                    dc_fan2_feedback_rpm=500,
                    pump_output_pct=100.0,
                    raw_fc02_0_14_mask=(1 << 8),
                    raw_fc02_178_186_mask=0,
                    valid_hours=25.0 / 3600.0,
                    poll_latency_ms=95.0,
                )
            )

        # Low-band rows (< min_samples=10): V=150, I=3.8 -> ~980 W AC
        for idx in range(2):
            ts_row = t + timedelta(minutes=30, seconds=25 * idx)
            spring_rows.append(
                TelemetryFastRow(
                    ts=ts_row,
                    inlet_temp_c=30.0,
                    outlet_temp_c=33.0,
                    outdoor_temp_c=2.0,
                    hot_water_temp_c=32.0,
                    comp_act_speed_rps=35.0,
                    motor_power_kw=0.9,
                    motor_voltage_v=150,
                    motor_current_a=3.8,
                    dc_fan1_feedback_rpm=0,
                    dc_fan2_feedback_rpm=400,
                    pump_output_pct=100.0,
                    raw_fc02_0_14_mask=(1 << 8),
                    raw_fc02_178_186_mask=0,
                    valid_hours=25.0 / 3600.0,
                    poll_latency_ms=88.0,
                )
            )

        # Fall-back day row for 25 h DST span test
        fall_row = TelemetryFastRow(
            ts=fall_start + timedelta(hours=12),
            inlet_temp_c=30.0,
            outlet_temp_c=35.0,
            outdoor_temp_c=4.0,
            hot_water_temp_c=34.0,
            comp_act_speed_rps=45.0,
            motor_power_kw=1.3,
            motor_voltage_v=145,
            motor_current_a=5.5,
            dc_fan2_feedback_rpm=450,
            pump_output_pct=100.0,
            raw_fc02_0_14_mask=(1 << 8),
            raw_fc02_178_186_mask=0,
            valid_hours=25.0,
            poll_latency_ms=85.0,
        )

        diag_row = PollDiagnosticRow(
            ts=spring_rows[0].ts,
            tier="fast",
            ok=True,
            poll_latency_ms=90.0,
            batches_count=5,
        )
        snap_row = ConfigSnapshotRow(
            ts=spring_rows[0].ts,
            fingerprint="p3-integration-fp",
            reason="changed",
            blocks={"raw_fc03_fw_325_329": [1, 3, 2, 2325, 0]},
            diff={"fc3:188": {"old": 300, "new": 310}},
            poll_latency_ms=110.0,
        )

        try:
            write_repo.persist_batch([*spring_rows, fall_row], [diag_row], [snap_row])

            # (a) Verify read-only pool rejects writes with ReadOnlySqlTransaction
            pool = psycopg_pool.ConnectionPool(
                conninfo=dsn,
                min_size=1,
                max_size=4,
                timeout=2.5,
                open=True,
                kwargs={
                    "autocommit": True,
                    "options": "-c default_transaction_read_only=on -c statement_timeout=15000",
                },
            )
            try:
                with pool.connection() as conn, pytest.raises(
                    psycopg.errors.ReadOnlySqlTransaction
                ):
                    conn.execute(
                        "INSERT INTO poll_diagnostics "
                        "(ts, tier, ok, poll_latency_ms, batches_count) "
                        "VALUES (%s, 'fast', TRUE, 1.0, 1)",
                        (spring_start,),
                    )

                ro_repo = ReadOnlyStorageRepository(pool)

                # (b) Verify exact 23 h spring-forward and 25 h fall-back local-day buckets
                spring_energy = ro_repo.query_energy(
                    spring_start, spring_end, bucket="1d", tz="Europe/Warsaw"
                )
                assert len(spring_energy.buckets) == 1
                assert (
                    spring_energy.buckets[0].bucket_end - spring_energy.buckets[0].bucket_start
                ) == timedelta(hours=23)

                fall_energy = ro_repo.query_energy(
                    fall_start, fall_end, bucket="1d", tz="Europe/Warsaw"
                )
                assert len(fall_energy.buckets) == 1
                assert (
                    fall_energy.buckets[0].bucket_end - fall_energy.buckets[0].bucket_start
                ) == timedelta(hours=25)
                assert fall_energy.buckets[0].coverage_pct == pytest.approx(100.0)

                # (c) Single-sample 25 s relay pulse captured as duty_pct > 0 and any_active=True
                bucketed = ro_repo.query_telemetry_bucketed(
                    spring_start, spring_end, "1d", tz="Europe/Warsaw"
                )
                assert len(bucketed) == 1
                assert bucketed[0].fc02_bits[10].duty_pct is not None
                assert bucketed[0].fc02_bits[10].duty_pct > 0.0
                assert bucketed[0].fc02_bits[10].any_active is True
                assert bucketed[0].fc02_bits[179].duty_pct is not None
                assert bucketed[0].fc02_bits[179].duty_pct > 0.0
                assert bucketed[0].fc02_bits[179].any_active is True

                # (d) Fouling excludes defrost, 3-min post-defrost soak, & tank-bleed rows
                cal = ro_repo.get_active_calibration()
                api_cfg = ApiConfig(_env_file=None)  # type: ignore[call-arg]
                raw_bands = [
                    (b.id, *invert_comp_power_band_kw(b.low_kw, b.high_kw, cal, "vi"))
                    for b in api_cfg.fouling_bands_kw
                ]
                foul_days = ro_repo.query_fouling_daily(
                    spring_start,
                    spring_end,
                    raw_bands,
                    model="vi",
                    tz="Europe/Warsaw",
                    min_samples=10,
                )
                assert len(foul_days) == 1
                assert foul_days[0].bands["mid"].sample_count == 14
                assert foul_days[0].bands["mid"].median_delta_t_c == pytest.approx(5.0)
                assert foul_days[0].avg_outdoor_temp_c == pytest.approx((14 * 1.0 + 2 * 2.0) / 16)
                assert foul_days[0].bands["low"].sample_count == 2
                assert foul_days[0].bands["low"].median_delta_t_c is None

                # Verify bounded DHW trend sample fetch against TimescaleDB
                dhw_samples = ro_repo.fetch_dhw_trend_samples(
                    t + timedelta(minutes=10), window_minutes=60
                )
                assert len(dhw_samples) >= 12
                assert all(s[1] == pytest.approx(34.0) for s in dhw_samples)
            finally:
                pool.close()

            # (e) End-to-end FastAPI TestClient against live TimescaleDB
            db_cfg = DatabaseConfig(_env_file=None, url=dsn)  # type: ignore[call-arg]
            api_cfg = ApiConfig(_env_file=None)  # type: ignore[call-arg]
            web_app = create_app(api_cfg=api_cfg, db_cfg=db_cfg)
            with TestClient(web_app) as client:
                assert client.get("/health").status_code == 200
                assert client.get("/api/v1/metadata").status_code == 200
                live_resp = client.get("/api/v1/live")
                assert live_resp.status_code == 200
                assert live_resp.json()["operating_state"] in {
                    "heating",
                    "defrost",
                    "standby",
                    "shutdown",
                }
                tel_resp = client.get(
                    "/api/v1/telemetry",
                    params={
                        "start": spring_start.isoformat(),
                        "end": spring_end.isoformat(),
                        "resolution": "raw",
                    },
                )
                assert tel_resp.status_code == 200
                tel_body = tel_resp.json()
                assert len(tel_body["series"]["operating_state"]) == len(tel_body["ts"])
                assert (
                    client.get(
                        "/api/v1/energy",
                        params={
                            "start": spring_start.isoformat(),
                            "end": spring_end.isoformat(),
                            "bucket": "1d",
                            "tz": "Europe/Warsaw",
                        },
                    ).status_code
                    == 200
                )
                assert (
                    client.get(
                        "/api/v1/fouling",
                        params={
                            "start": spring_start.isoformat(),
                            "end": spring_end.isoformat(),
                        },
                    ).status_code
                    == 200
                )
                assert (
                    client.get(
                        "/api/v1/diagnostics",
                        params={
                            "start": spring_start.isoformat(),
                            "end": spring_end.isoformat(),
                        },
                    ).status_code
                    == 200
                )
                assert client.get("/api/v1/config-snapshots").status_code == 200
                assert client.get("/api/v1/calibration").status_code == 200
        finally:
            with psycopg.connect(dsn) as conn:
                conn.execute(
                    "DELETE FROM telemetry_fast WHERE ts >= %s AND ts < %s",
                    (spring_start, fall_end),
                )
                conn.execute(
                    "DELETE FROM poll_diagnostics WHERE ts >= %s AND ts < %s",
                    (spring_start, fall_end),
                )
                conn.execute(
                    "DELETE FROM config_snapshots WHERE ts >= %s AND ts < %s",
                    (spring_start, fall_end),
                )
                conn.commit()


def test_energy_temperature_profile_clean_b3_and_defrost_episodes() -> None:
    dsn = _require_test_dsn()
    warsaw = ZoneInfo("Europe/Warsaw")
    day_local = datetime(2099, 6, 1, 0, 0, 0, tzinfo=warsaw)
    day_start = day_local.astimezone(UTC)
    day_end = (day_local + timedelta(days=1)).astimezone(UTC)

    rows: list[TelemetryFastRow] = []
    # Nighttime shutdown rows (B3 = 2.0 C -> MUST be included in daily clean B3)
    for idx in range(4):
        rows.append(
            TelemetryFastRow(
                ts=day_start + timedelta(hours=2, seconds=25 * idx),
                inlet_temp_c=24.0,
                outlet_temp_c=24.0,
                outdoor_temp_c=2.0,
                comp_act_speed_rps=0.0,
                motor_voltage_v=0,
                dc_fan2_feedback_rpm=0,
                pump_output_pct=0.0,
                raw_fc02_0_14_mask=(1 << 10),
                interval_s=25.0,
                valid_hours=25.0 / 3600.0,
                poll_latency_ms=80.0,
            )
        )

    # Steady heating rows inside one 15m bucket (B3 = 4.0 C -> included in both charts)
    heat_base = day_start + timedelta(hours=8)
    for idx in range(6):
        rows.append(
            TelemetryFastRow(
                ts=heat_base + timedelta(seconds=25 * idx),
                inlet_temp_c=30.0,
                outlet_temp_c=35.0,
                outdoor_temp_c=4.0,
                comp_act_speed_rps=50.0,
                motor_power_kw=1.4,
                motor_voltage_v=150,
                motor_current_a=6.0,
                dc_fan2_feedback_rpm=500,
                pump_output_pct=100.0,
                raw_fc02_0_14_mask=(1 << 8),
                interval_s=25.0,
                valid_hours=25.0 / 3600.0,
                compressor_run_hours=25.0 / 3600.0,
                motor_kwh_raw=1.4 * (25.0 / 3600.0),
                motor_vi_kvah=1.55 * (25.0 / 3600.0),
                pump_on_hours=25.0 / 3600.0,
                pump_cubic_hours=25.0 / 3600.0,
                poll_latency_ms=80.0,
            )
        )

    # Defrost episode #1 (2 rows at +10m, B3 = 40.0 C -> excluded from clean B3)
    d1_base = heat_base + timedelta(minutes=10)
    for idx in range(2):
        rows.append(
            TelemetryFastRow(
                ts=d1_base + timedelta(seconds=25 * idx),
                inlet_temp_c=25.0,
                outlet_temp_c=34.0,
                outdoor_temp_c=40.0,
                comp_act_speed_rps=55.0,
                motor_power_kw=1.4,
                motor_voltage_v=150,
                motor_current_a=6.0,
                dc_fan2_feedback_rpm=0,
                pump_output_pct=100.0,
                raw_fc02_0_14_mask=(1 << 7) | (1 << 8),
                interval_s=25.0,
                valid_hours=25.0 / 3600.0,
                compressor_run_hours=25.0 / 3600.0,
                poll_latency_ms=85.0,
            )
        )

    # Post-defrost soak tail (+120 s after d1 last row, B3 = 38.0 C -> excluded from clean B3)
    rows.append(
        TelemetryFastRow(
            ts=d1_base + timedelta(seconds=25 + 120),
            inlet_temp_c=29.0,
            outlet_temp_c=35.0,
            outdoor_temp_c=38.0,
            comp_act_speed_rps=50.0,
            motor_power_kw=1.4,
            motor_voltage_v=150,
            motor_current_a=6.0,
            dc_fan2_feedback_rpm=500,
            pump_output_pct=100.0,
            raw_fc02_0_14_mask=(1 << 8),
            interval_s=25.0,
            valid_hours=25.0 / 3600.0,
            compressor_run_hours=25.0 / 3600.0,
            poll_latency_ms=85.0,
        )
    )

    # Defrost episode #2 (> 10 min after episode #1, B3 = 40.0 C -> excluded from clean B3)
    d2_base = d1_base + timedelta(minutes=20)
    for idx in range(2):
        rows.append(
            TelemetryFastRow(
                ts=d2_base + timedelta(seconds=25 * idx),
                inlet_temp_c=25.0,
                outlet_temp_c=34.0,
                outdoor_temp_c=40.0,
                comp_act_speed_rps=55.0,
                motor_power_kw=1.4,
                motor_voltage_v=150,
                motor_current_a=6.0,
                dc_fan2_feedback_rpm=0,
                pump_output_pct=100.0,
                raw_fc02_0_14_mask=(1 << 7) | (1 << 8),
                interval_s=25.0,
                valid_hours=25.0 / 3600.0,
                compressor_run_hours=25.0 / 3600.0,
                poll_latency_ms=85.0,
            )
        )

    # Clean post-soak row (+240 s after d2 last row, B3 = 4.0 C -> included in clean B3)
    rows.append(
        TelemetryFastRow(
            ts=d2_base + timedelta(seconds=25 + 240),
            inlet_temp_c=30.0,
            outlet_temp_c=35.0,
            outdoor_temp_c=4.0,
            comp_act_speed_rps=50.0,
            motor_power_kw=1.4,
            motor_voltage_v=150,
            motor_current_a=6.0,
            dc_fan2_feedback_rpm=500,
            pump_output_pct=100.0,
            raw_fc02_0_14_mask=(1 << 8),
            interval_s=25.0,
            valid_hours=25.0 / 3600.0,
            compressor_run_hours=25.0 / 3600.0,
            poll_latency_ms=85.0,
        )
    )

    with StorageRepository(dsn) as write_repo:
        write_repo.migrate()
        try:
            write_repo.persist_batch(rows, [], [])
            pool = psycopg_pool.ConnectionPool(
                conninfo=dsn,
                min_size=1,
                max_size=2,
                timeout=2.5,
                open=True,
                kwargs={
                    "autocommit": True,
                    "options": "-c default_transaction_read_only=on -c statement_timeout=15000",
                },
            )
            try:
                ro_repo = ReadOnlyStorageRepository(pool)
                profile = ro_repo.query_energy_temperature_profile(
                    day_start, day_end, model="vi", tz="Europe/Warsaw"
                )
                assert profile.bucket_size == "15m"
                assert len(profile.active_power) == 1
                assert profile.active_power[0].clean_outdoor_temp_c == pytest.approx(4.0)
                assert profile.active_power[0].avg_inlet_temp_c == pytest.approx(30.0)
                assert profile.active_power[0].avg_total_kw > 0.0
                assert profile.active_power[0].avg_comp_kw > 0.0

                assert len(profile.daily_signature) == 1
                day = profile.daily_signature[0]
                # 4 night (2.0 C) + 6 heat (4.0 C) + 1 post-soak (4.0 C) = 11 clean rows
                expected_clean_b3 = (4 * 2.0 + 7 * 4.0) / 11
                assert day.clean_outdoor_temp_c == pytest.approx(expected_clean_b3, abs=0.01)
                assert day.defrost_count == 2
                # 4 defrost rows * 25 s / 60 = 1.667 min -> rounded to 1.7
                assert day.defrost_minutes == pytest.approx(1.7, abs=0.1)
            finally:
                pool.close()

            db_cfg = DatabaseConfig(_env_file=None, url=dsn)  # type: ignore[call-arg]
            api_cfg = ApiConfig(_env_file=None)  # type: ignore[call-arg]
            web_app = create_app(api_cfg=api_cfg, db_cfg=db_cfg)
            with TestClient(web_app) as client:
                resp = client.get(
                    "/api/v1/energy/temperature-profile",
                    params={
                        "start": day_start.isoformat(),
                        "end": day_end.isoformat(),
                        "model": "vi",
                        "tz": "Europe/Warsaw",
                    },
                )
                assert resp.status_code == 200
                body = resp.json()
                assert len(body["active_power"]) == 1
                assert len(body["daily_signature"]) == 1
        finally:
            with psycopg.connect(dsn) as conn:
                conn.execute(
                    "DELETE FROM telemetry_fast WHERE ts >= %s AND ts < %s",
                    (day_start, day_end),
                )
                conn.commit()
