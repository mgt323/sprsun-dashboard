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
from sprsun_monitor.config import ApiConfig, DatabaseConfig, WeatherConfig
from sprsun_monitor.energy.integrator import invert_comp_power_band_kw
from sprsun_monitor.storage.models import (
    ConfigSnapshotRow,
    PollDiagnosticRow,
    TelemetryFastRow,
    WeatherHourlyRow,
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


def test_phase3_3_weather_hourly_cop_carnot_and_api_end_to_end() -> None:
    dsn = _require_test_dsn()
    warsaw = ZoneInfo("Europe/Warsaw")
    day1_local = datetime(2099, 7, 1, 0, 0, 0, tzinfo=warsaw)
    day1_start = day1_local.astimezone(UTC)
    day2_start = (day1_local + timedelta(days=1)).astimezone(UTC)
    day2_end = (day1_local + timedelta(days=2)).astimezone(UTC)
    now_ref = day2_end

    with StorageRepository(dsn) as write_repo:
        write_repo.migrate()
        assert write_repo.migrate() == []
        statuses = {s.version: s.applied for s in write_repo.migration_status()}
        assert statuses.get("001_initial_schema.sql") is True
        assert statuses.get("002_weather_hourly.sql") is True

        with psycopg.connect(dsn) as conn:
            hypertables = {
                row[0]
                for row in conn.execute(
                    "SELECT hypertable_name FROM timescaledb_information.hypertables"
                ).fetchall()
            }
            assert "weather_hourly" not in hypertables

        # Build weather rows:
        # - Day 1: 20 hourly rows (>= 18 -> open_meteo)
        # - Day 2: 10 hourly rows (< 18 -> b3_clean fallback)
        # - Forecast: 2 rows strictly > now_ref
        weather_rows: list[WeatherHourlyRow] = []
        for h in range(20):
            weather_rows.append(
                WeatherHourlyRow(
                    ts=day1_start + timedelta(hours=h),
                    temperature_2m=2.0,
                    relative_humidity_2m=88.0,
                    dew_point_2m=0.2,
                    shortwave_radiation=50.0,
                    model="icon_seamless",
                    fetched_at=now_ref - timedelta(minutes=10),
                )
            )
        for h in range(10):
            weather_rows.append(
                WeatherHourlyRow(
                    ts=day2_start + timedelta(hours=h),
                    temperature_2m=3.0,
                    relative_humidity_2m=80.0,
                    dew_point_2m=0.0,
                    shortwave_radiation=80.0,
                    model="icon_seamless",
                    fetched_at=now_ref - timedelta(minutes=10),
                )
            )
        for h in (1, 2):
            weather_rows.append(
                WeatherHourlyRow(
                    ts=now_ref + timedelta(hours=h),
                    temperature_2m=1.0,
                    relative_humidity_2m=92.0,
                    dew_point_2m=-0.2,
                    model="icon_seamless",
                    fetched_at=now_ref - timedelta(minutes=10),
                )
            )

        # Synthetic telemetry on Day 1:
        # 1) 1h active heating (B2=36, B1=31, dT=+5, valid Carnot: B4=68, SH=30, evap=-5)
        # 2) 0.25h defrost (B2=28, B1=32, dT=-4 -> subtracts from net, excluded from heating-only)
        # 3) 0.5h standby DHW bleed (comp=0, pump=100, B2=30, B1=34 -> excluded from net!)
        t_rows = [
            TelemetryFastRow(
                ts=day1_start + timedelta(hours=8),
                inlet_temp_c=31.0,
                outlet_temp_c=36.0,
                outdoor_temp_c=2.5,
                hot_water_temp_c=35.0,
                discharge_gas_temp_c=68.0,
                evaporation_temp_c=-5.0,
                comp_act_speed_rps=50.0,
                motor_power_kw=1.4,
                motor_voltage_v=150,
                motor_current_a=6.0,
                dc_fan2_feedback_rpm=500,
                pump_output_pct=100.0,
                candidates={"drive_temp_candidate": 30.0},
                raw_fc02_0_14_mask=(1 << 8),
                interval_s=3600.0,
                valid_hours=1.0,
                compressor_run_hours=1.0,
                motor_kwh_raw=1.4,
                motor_vi_kvah=1.55,
                pump_on_hours=1.0,
                pump_cubic_hours=1.0,
                poll_latency_ms=80.0,
            ),
            TelemetryFastRow(
                ts=day1_start + timedelta(hours=9),
                inlet_temp_c=32.0,
                outlet_temp_c=28.0,
                outdoor_temp_c=39.0,
                hot_water_temp_c=35.0,
                comp_act_speed_rps=55.0,
                motor_power_kw=1.4,
                motor_voltage_v=150,
                motor_current_a=6.0,
                dc_fan2_feedback_rpm=0,
                pump_output_pct=100.0,
                raw_fc02_0_14_mask=(1 << 7) | (1 << 8),
                interval_s=900.0,
                valid_hours=0.25,
                compressor_run_hours=0.25,
                motor_kwh_raw=0.35,
                motor_vi_kvah=0.39,
                pump_on_hours=0.25,
                pump_cubic_hours=0.25,
                poll_latency_ms=85.0,
            ),
            TelemetryFastRow(
                ts=day1_start + timedelta(hours=10),
                inlet_temp_c=34.0,
                outlet_temp_c=30.0,
                outdoor_temp_c=2.0,
                hot_water_temp_c=38.0,
                comp_act_speed_rps=0.0,
                motor_voltage_v=0,
                dc_fan2_feedback_rpm=0,
                pump_output_pct=100.0,
                raw_fc02_0_14_mask=(1 << 8),
                interval_s=1800.0,
                valid_hours=0.5,
                pump_on_hours=0.5,
                pump_cubic_hours=0.5,
                poll_latency_ms=80.0,
            ),
            # Minimal Day 2 row to exercise < 18 weather hours fallback
            TelemetryFastRow(
                ts=day2_start + timedelta(hours=6),
                inlet_temp_c=30.0,
                outlet_temp_c=35.0,
                outdoor_temp_c=3.2,
                hot_water_temp_c=34.0,
                comp_act_speed_rps=45.0,
                motor_power_kw=1.3,
                motor_voltage_v=145,
                motor_current_a=5.5,
                dc_fan2_feedback_rpm=450,
                pump_output_pct=100.0,
                raw_fc02_0_14_mask=(1 << 8),
                interval_s=1800.0,
                valid_hours=0.5,
                compressor_run_hours=0.5,
                motor_kwh_raw=0.65,
                motor_vi_kvah=0.7,
                pump_on_hours=0.5,
                pump_cubic_hours=0.5,
                poll_latency_ms=80.0,
            ),
        ]

        try:
            assert write_repo.upsert_weather_hourly(weather_rows) == 32
            # Idempotent overwrite of existing ts updates temperature_2m
            overwrite_ts = day1_start + timedelta(hours=5)
            assert (
                write_repo.upsert_weather_hourly(
                    [
                        WeatherHourlyRow(
                            ts=overwrite_ts,
                            temperature_2m=4.0,
                            relative_humidity_2m=88.0,
                            dew_point_2m=2.0,
                            shortwave_radiation=50.0,
                            model="icon_seamless",
                            fetched_at=now_ref - timedelta(minutes=5),
                        )
                    ]
                )
                == 1
            )
            write_repo.persist_batch(t_rows, [], [])

            db_cfg = DatabaseConfig(_env_file=None, url=dsn)  # type: ignore[call-arg]
            api_cfg = ApiConfig(_env_file=None)  # type: ignore[call-arg]
            weather_cfg = WeatherConfig(_env_file=None)  # type: ignore[call-arg]
            web_app = create_app(
                api_cfg=api_cfg,
                db_cfg=db_cfg,
                weather_cfg=weather_cfg,
                now_fn=lambda: now_ref,
            )
            with TestClient(web_app) as client:
                w_resp = client.get(
                    "/api/v1/weather",
                    params={
                        "start": day1_start.isoformat(),
                        "end": day2_end.isoformat(),
                        "forecast_hours": 12,
                    },
                )
                assert w_resp.status_code == 200
                w_body = w_resp.json()
                assert len(w_body["history"]) == 30
                assert len(w_body["forecast"]) == 2
                assert w_body["current"]["is_stale"] is True

                en_resp = client.get(
                    "/api/v1/energy",
                    params={
                        "start": day1_start.isoformat(),
                        "end": day2_start.isoformat(),
                        "bucket": "1d",
                        "tz": "Europe/Warsaw",
                    },
                )
                assert en_resp.status_code == 200
                en_body = en_resp.json()
                # Net = (5.0 * 1.0 + (-4.0) * 0.25) = 4.0 * 1.0593 (standby DHW bleed excluded!)
                assert en_body["est_thermal_kwh_net"] == pytest.approx(round(4.0 * 1.0593, 3))
                # Heating only = (5.0 * 1.0) * 1.0593
                assert en_body["est_thermal_kwh_heating_only"] == pytest.approx(
                    round(5.0 * 1.0593, 3)
                )
                assert en_body["avg_cop_carnot"] == pytest.approx(7.24, abs=0.02)
                assert en_body["est_scop"] is not None

                prof_resp = client.get(
                    "/api/v1/energy/temperature-profile",
                    params={
                        "start": day1_start.isoformat(),
                        "end": day2_end.isoformat(),
                        "tz": "Europe/Warsaw",
                    },
                )
                assert prof_resp.status_code == 200
                days = {d["day_start"]: d for d in prof_resp.json()["daily_signature"]}
                d1 = days[day1_start.isoformat().replace("+00:00", "Z")]
                d2 = days[day2_start.isoformat().replace("+00:00", "Z")]
                assert d1["outdoor_temp_source"] == "open_meteo"
                assert d1["weather_temp_c"] == pytest.approx((19 * 2.0 + 4.0) / 20.0, abs=0.01)
                assert d1["weather_solar_wm2"] == pytest.approx(50.0)
                assert d1["avg_cop_carnot"] == pytest.approx(7.24, abs=0.02)
                assert d2["outdoor_temp_source"] == "b3_clean"
                assert d2["weather_temp_c"] is None

                meta_resp = client.get("/api/v1/metadata")
                assert meta_resp.status_code == 200
                assert meta_resp.json()["cop_estimation"]["is_estimated"] is True
                assert meta_resp.json()["weather"]["location_configured"] is True

                live_resp = client.get("/api/v1/live")
                assert live_resp.status_code == 200
                assert live_resp.json()["weather"] is not None
        finally:
            with psycopg.connect(dsn) as conn:
                conn.execute(
                    "DELETE FROM telemetry_fast WHERE ts >= %s AND ts < %s",
                    (day1_start, day2_end),
                )
                conn.execute(
                    "DELETE FROM weather_hourly WHERE ts >= %s AND ts <= %s",
                    (day1_start, now_ref + timedelta(hours=3)),
                )
                conn.commit()


def test_phase4a_settings_endpoint_legacy_and_full_snapshots() -> None:
    dsn = _require_test_dsn()
    t_legacy = datetime(2099, 12, 1, 10, 0, 0, tzinfo=UTC)
    t_full = datetime(2099, 12, 1, 10, 15, 0, tzinfo=UTC)

    legacy_coils = [False] * 60
    legacy_coils[40] = True
    legacy_hr = [0] * 51
    legacy_hr[0] = 1
    legacy_hr[1] = 285
    legacy_hr[14] = (-150) & 0xFFFF

    schedules = [0] * 44
    schedules[0], schedules[1] = 6, 0
    schedules[14], schedules[15] = 19, 30
    schedules[28] = 10
    eco_main = [0] * 21
    eco_main[4] = (-96) & 0xFFFF
    eco_main[15] = 321

    legacy_snap = ConfigSnapshotRow(
        ts=t_legacy,
        fingerprint="p4a-legacy-fp",
        reason="startup",
        blocks={
            "raw_fc01_coils_0_59": legacy_coils,
            "raw_fc03_config_0_50": legacy_hr,
            "raw_fc03_fw_325_329": [1, 3, 2, 2325, 0],
        },
        diff={},
        poll_latency_ms=110.0,
    )
    full_snap = ConfigSnapshotRow(
        ts=t_full,
        fingerprint="p4a-full-fp",
        reason="startup",
        blocks={
            "raw_fc01_coils_0_59": legacy_coils,
            "raw_fc01_antileg_109": [True],
            "raw_fc03_config_0_50": legacy_hr,
            "raw_fc03_rtc_182_187": [26, 12, 28, 20, 45, 1],
            "raw_fc03_schedules_218_261": schedules,
            "raw_fc03_eco_curves_276_296": eco_main,
            "raw_fc03_fw_325_329": [1, 3, 2, 2325, 0],
            "raw_fc03_eco_tail_336_338": [405, 299, 406],
            "raw_fc03_timer2_432_459": [0] * 28,
            "raw_fc03_antileg_471_476": [17026, 26214, 1, 8, 0, 11],
        },
        diff={},
        poll_latency_ms=145.0,
    )
    t_row = TelemetryFastRow(
        ts=t_full,
        inlet_temp_c=29.8,
        outlet_temp_c=34.5,
        outdoor_temp_c=1.2,
        candidates={"active_target_temp_candidate": 30.2},
        poll_latency_ms=95.0,
    )

    with StorageRepository(dsn) as write_repo:
        write_repo.migrate()
        db_cfg = DatabaseConfig(_env_file=None, url=dsn)  # type: ignore[call-arg]
        api_cfg = ApiConfig(_env_file=None)  # type: ignore[call-arg]
        web_app = create_app(api_cfg=api_cfg, db_cfg=db_cfg)
        try:
            # 1. Legacy 3-block snapshot -> is_partial_legacy=True, graceful None
            write_repo.persist_batch([t_row], [], [legacy_snap])
            with TestClient(web_app) as client:
                leg_resp = client.get("/api/v1/settings")
                assert leg_resp.status_code == 200
                leg = leg_resp.json()
                assert leg["has_snapshot"] is True
                assert leg["is_partial_legacy"] is True
                assert leg["groups"]["curves_setpoints"]["heat"][0]["x_c"] is None

            # 2. Full 10-block snapshot -> is_partial_legacy=False, float32 65.2, RTC non-writable
            write_repo.persist_batch([], [], [full_snap])
            with TestClient(web_app) as client:
                full_resp = client.get("/api/v1/settings")
                assert full_resp.status_code == 200
                full = full_resp.json()
                assert full["has_snapshot"] is True
                assert full["is_partial_legacy"] is False
                assert full["missing_blocks"] == []
                dh_by_key = {p["key"]: p for p in full["groups"]["defrost_heaters"]}
                assert dh_by_key["antilegionella_temp_setpoint"]["value"] == 65.2
                assert full["groups"]["curves_setpoints"]["heat"][0]["x_c"] == pytest.approx(-9.6)
                live_pt = full["groups"]["curves_setpoints"]["live_operating_point"]
                assert live_pt["active_target_temp_c"] == pytest.approx(30.2)
                for rtc_param in full["groups"]["clock_schedule"]["rtc"]["params"]:
                    assert rtc_param["write_candidate"] is False
        finally:
            with psycopg.connect(dsn) as conn:
                conn.execute(
                    "DELETE FROM telemetry_fast WHERE ts >= %s AND ts <= %s",
                    (t_legacy, t_full),
                )
                conn.execute(
                    "DELETE FROM config_snapshots WHERE ts >= %s AND ts <= %s",
                    (t_legacy, t_full),
                )
                conn.commit()


def test_phase4b_migration003_control_queue_cas_ttl_and_calibration() -> None:
    from pathlib import Path

    from sprsun_monitor.config import ControlConfig, PollerConfig
    from sprsun_monitor.modbus.control_protocol import MockWritableFW2325Transport
    from sprsun_monitor.poller.service import TwoTierPoller
    from sprsun_monitor.registers.loader import load_register_map
    from sprsun_monitor.storage.control_repository import ControlWriteRepository
    from sprsun_monitor.storage.models import ControlQueueConflictError, ControlRateLimitError

    dsn = _require_test_dsn()
    yaml_path = Path(__file__).resolve().parent.parent / "config" / "registers.yaml"
    reg_map = load_register_map(yaml_path)
    heat_reg = reg_map.by_key("heating_setpoint")
    assert heat_reg is not None

    t0 = datetime(2099, 12, 15, 12, 0, 0, tzinfo=UTC)
    t_end = t0 + timedelta(hours=2)
    created_cmd_ids: list[int] = []

    coils = [False] * 60
    coils[40] = True
    cfg = [0] * 51
    cfg[0] = 1
    cfg[1] = 285
    base_blocks: dict[str, list[int] | list[bool]] = {
        "raw_fc01_coils_0_59": coils,
        "raw_fc01_antileg_109": [False],
        "raw_fc03_config_0_50": cfg,
        "raw_fc03_rtc_182_187": [26, 12, 28, 12, 0, 1],
        "raw_fc03_schedules_218_261": [0] * 44,
        "raw_fc03_eco_curves_276_296": [0] * 21,
        "raw_fc03_fw_325_329": [1, 3, 2, 2325, 0],
        "raw_fc03_eco_tail_336_338": [405, 299, 406],
        "raw_fc03_timer2_432_459": [0] * 28,
        "raw_fc03_antileg_471_476": [17026, 0, 1, 8, 0, 11],
    }

    with StorageRepository(dsn) as repo_a, StorageRepository(dsn) as repo_b:
        # 1. Migration 003 idempotency
        repo_a.migrate()
        assert repo_a.migrate() == []
        statuses = repo_a.migration_status()
        assert any(s.version == "003_control_and_calibration.sql" and s.applied for s in statuses)

        with psycopg.connect(dsn) as conn:
            orig_cal = conn.execute(
                """
                SELECT estimated_flow_lpm, glycol_heat_cap_wh_per_l_k, notes, updated_at
                FROM power_calibration
                WHERE is_active = TRUE
                LIMIT 1
                """
            ).fetchone()
            assert orig_cal is not None

        ro_pool = psycopg_pool.ConnectionPool(
            conninfo=dsn,
            min_size=1,
            max_size=2,
            open=True,
            kwargs={"autocommit": True, "options": "-c default_transaction_read_only=on"},
        )
        rw_pool = psycopg_pool.ConnectionPool(
            conninfo=dsn,
            min_size=1,
            max_size=2,
            open=True,
            kwargs={"autocommit": True},
        )
        try:
            # 2. CHECK constraints reject invalid flow and invalid command status
            with psycopg.connect(dsn) as conn:
                with pytest.raises(psycopg.errors.CheckViolation):
                    conn.execute(
                        "UPDATE power_calibration SET estimated_flow_lpm = 0 WHERE is_active = TRUE"
                    )
                conn.rollback()
                with pytest.raises(psycopg.errors.CheckViolation):
                    conn.execute(
                        """
                        INSERT INTO control_commands (
                            expires_at, register_key, fc, address, write_fc,
                            target_value, target_raw, expected_current_raw, status
                        ) VALUES (%s, 'heating_setpoint', 3, 1, 6, '29', '290', '285', 'invalid')
                        """,
                        (t0 + timedelta(seconds=60),),
                    )
                conn.rollback()

            # 3. RO pool raises ReadOnlySqlTransaction on control/calibration writes
            with ro_pool.connection() as ro_conn:
                with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                    ro_conn.execute(
                        """
                        INSERT INTO control_commands (
                            expires_at, register_key, fc, address, write_fc,
                            target_value, target_raw, expected_current_raw, status
                        ) VALUES (%s, 'heating_setpoint', 3, 1, 6, '29', '290', '285', 'queued')
                        """,
                        (t0 + timedelta(seconds=60),),
                    )
                with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                    ro_conn.execute(
                        "UPDATE power_calibration SET notes = 'blocked' WHERE is_active = TRUE"
                    )

            # Seed snapshot + synthetic heating telemetry for live/energy recalculation
            repo_a.persist_batch(
                [
                    TelemetryFastRow(
                        ts=t0,
                        inlet_temp_c=31.0,
                        outlet_temp_c=36.0,
                        outdoor_temp_c=1.0,
                        hot_water_temp_c=35.0,
                        discharge_gas_temp_c=68.0,
                        evaporation_temp_c=-5.0,
                        comp_act_speed_rps=50.0,
                        motor_power_kw=1.4,
                        motor_voltage_v=136,
                        motor_current_a=5.9,
                        dc_fan2_feedback_rpm=500,
                        pump_output_pct=100.0,
                        candidates={"drive_temp_candidate": 30.0},
                        raw_fc02_0_14_mask=(1 << 6) | (1 << 8),
                        valid_hours=0.5,
                        compressor_run_hours=0.5,
                        motor_kwh_raw=0.7,
                        motor_vi_kvah=0.75,
                        pump_on_hours=0.5,
                        pump_cubic_hours=0.5,
                        poll_latency_ms=90.0,
                    )
                ],
                [],
                [
                    ConfigSnapshotRow(
                        ts=t0,
                        fingerprint="p4b-fp",
                        reason="startup",
                        blocks=base_blocks,
                        diff={},
                        poll_latency_ms=100.0,
                    )
                ],
            )

            rw_repo = ControlWriteRepository(rw_pool)

            # 4. Separate live vs dry-run active unique indexes + eager overdue expiration
            live_cmd = rw_repo.enqueue_command(
                heat_reg,
                reg_map,
                target_value=29.0,
                target_raw=290,
                expected_current_raw=285,
                dry_run=False,
                ttl_s=60,
                source="test",
                reason="live-lane",
                client_host="127.0.0.1",
                now_utc=t0,
                max_writes_per_hour=1,
            )
            created_cmd_ids.append(live_cmd.id)

            dry_cmd = rw_repo.enqueue_command(
                heat_reg,
                reg_map,
                target_value=29.0,
                target_raw=290,
                expected_current_raw=285,
                dry_run=True,
                ttl_s=60,
                source="test",
                reason="dry-lane",
                client_host="127.0.0.1",
                now_utc=t0,
                max_writes_per_hour=1,
            )
            created_cmd_ids.append(dry_cmd.id)

            # The live hourly check runs before the insert. Leave one slot free
            # to exercise the unique index with the same duplicate command.
            for budget, expected_error in (
                (1, ControlRateLimitError),
                (2, ControlQueueConflictError),
            ):
                with pytest.raises(expected_error):
                    duplicate_cmd = rw_repo.enqueue_command(
                        heat_reg,
                        reg_map,
                        target_value=29.5,
                        target_raw=295,
                        expected_current_raw=285,
                        dry_run=False,
                        ttl_s=60,
                        source="test",
                        reason="dup-live",
                        client_host="127.0.0.1",
                        now_utc=t0,
                        max_writes_per_hour=budget,
                    )
                    created_cmd_ids.append(duplicate_cmd.id)

            # Verify Jsonb(None) stored SQL NULL (not JSON 'null')
            with psycopg.connect(dsn) as conn:
                null_row = conn.execute(
                    """
                    SELECT pre_read_raw IS NULL, post_read_raw IS NULL
                    FROM control_commands WHERE id = %s
                    """,
                    (live_cmd.id,),
                ).fetchone()
                assert null_row == (True, True)
                audit_null = conn.execute(
                    """
                    SELECT after_raw IS NULL
                    FROM control_audit_log WHERE command_id = %s AND event_type = 'enqueued'
                    """,
                    (live_cmd.id,),
                ).fetchone()
                assert audit_null == (True,)

            # 5. Leader advisory lock exclusion + release on close()
            assert repo_a.acquire_leader_lock() is True
            assert repo_b.acquire_leader_lock() is False
            repo_a.release_leader_lock()
            assert repo_b.acquire_leader_lock() is True
            repo_b.release_leader_lock()

            # 6. End-to-end max_writes_per_hour=1 execution without self-counting
            tx = MockWritableFW2325Transport(sleep_fn=lambda _s: None)
            poller = TwoTierPoller(
                tx,
                reg_map,
                repo_a,
                PollerConfig(_env_file=None),  # type: ignore[call-arg]
                control_cfg=ControlConfig(
                    _env_file=None,  # type: ignore[call-arg]
                    enabled=True,
                    max_writes_per_hour=1,
                ),
                retries=0,
                now_fn=lambda: t0 + timedelta(seconds=5),
                sleep_fn=lambda _s: None,
            )
            poller.startup()
            done_live = poller.run_control_step()
            done_dry = poller.run_control_step()
            poller.close()
            assert done_live is not None and done_live.status == "succeeded"
            assert done_live.id == live_cmd.id
            assert done_dry is not None and done_dry.id == dry_cmd.id

            # Eager expiration unblocks an overdue queued row on the next enqueue
            with psycopg.connect(dsn) as conn:
                exp_id = conn.execute(
                    """
                    INSERT INTO control_commands (
                        created_at, expires_at, register_key, fc, address, write_fc,
                        target_value, target_raw, expected_current_raw, dry_run, source, status
                    ) VALUES (
                        %s, %s, 'heating_setpoint', 3, 1, 6,
                        '29', '290', '290', TRUE, 'test', 'queued'
                    )
                    RETURNING id
                    """,
                    (t0 - timedelta(minutes=5), t0 - timedelta(minutes=1)),
                ).fetchone()[0]
                created_cmd_ids.append(int(exp_id))
                conn.commit()
            replacement_dry = rw_repo.enqueue_command(
                heat_reg,
                reg_map,
                target_value=29.0,
                target_raw=290,
                expected_current_raw=290,
                dry_run=True,
                ttl_s=60,
                source="test",
                reason="after-expire",
                client_host="127.0.0.1",
                now_utc=t0 + timedelta(seconds=10),
                max_writes_per_hour=1,
            )
            created_cmd_ids.append(replacement_dry.id)

            # 7. Unconditional startup crash recovery (executing -> failed_interrupted)
            with psycopg.connect(dsn) as conn:
                exec_id = conn.execute(
                    """
                    INSERT INTO control_commands (
                        created_at, expires_at, register_key, fc, address, write_fc,
                        target_value, target_raw, expected_current_raw, dry_run, source, status
                    ) VALUES (
                        %s, %s, 'heating_setpoint', 3, 1, 6,
                        '29', '290', '290', FALSE, 'test', 'executing'
                    )
                    RETURNING id
                    """,
                    (t0, t0 + timedelta(minutes=5)),
                ).fetchone()[0]
                created_cmd_ids.append(int(exec_id))
                conn.commit()
            assert repo_a.recover_interrupted_commands(t0 + timedelta(seconds=20)) >= 1

            # 8. PUT /api/v1/calibration CAS + AwareDatetime + live/energy recalculation
            db_cfg = DatabaseConfig(_env_file=None, url=dsn)  # type: ignore[call-arg]
            api_cfg = ApiConfig(_env_file=None)  # type: ignore[call-arg]
            web_app = create_app(api_cfg=api_cfg, db_cfg=db_cfg, now_fn=lambda: t0)
            with TestClient(web_app) as client:
                before_en = client.get(
                    "/api/v1/energy",
                    params={"start": t0.isoformat(), "end": t_end.isoformat(), "bucket": "raw"},
                ).json()
                cur_cal = client.get("/api/v1/calibration").json()
                # Naive datetime -> 422
                assert (
                    client.put(
                        "/api/v1/calibration",
                        json={
                            "patch": {"estimated_flow_lpm": 10.0},
                            "expected_updated_at": cur_cal["updated_at"].rstrip("Z"),
                            "confirm": True,
                        },
                    ).status_code
                    == 422
                )
                # Stale CAS -> 409
                assert (
                    client.put(
                        "/api/v1/calibration",
                        json={
                            "patch": {"estimated_flow_lpm": 10.0},
                            "expected_updated_at": "2020-01-01T00:00:00Z",
                            "confirm": True,
                        },
                    ).status_code
                    == 409
                )
                # Valid update recalculates live + historical energy immediately
                upd = client.put(
                    "/api/v1/calibration",
                    json={
                        "patch": {"estimated_flow_lpm": 8.25, "glycol_heat_cap_wh_per_l_k": 1.07},
                        "expected_updated_at": cur_cal["updated_at"],
                        "confirm": True,
                    },
                )
                assert upd.status_code == 200
                after_en = client.get(
                    "/api/v1/energy",
                    params={"start": t0.isoformat(), "end": t_end.isoformat(), "bucket": "raw"},
                ).json()
                assert after_en["est_thermal_kwh_net"] < before_en["est_thermal_kwh_net"]
        finally:
            ro_pool.close()
            rw_pool.close()
            with psycopg.connect(dsn) as conn:
                if created_cmd_ids:
                    conn.execute(
                        "DELETE FROM control_audit_log WHERE command_id = ANY(%s)",
                        (created_cmd_ids,),
                    )
                    conn.execute(
                        "DELETE FROM control_commands WHERE id = ANY(%s)",
                        (created_cmd_ids,),
                    )
                conn.execute(
                    "DELETE FROM telemetry_fast WHERE ts >= %s AND ts < %s",
                    (t0, t_end),
                )
                conn.execute(
                    "DELETE FROM config_snapshots WHERE ts >= %s AND ts < %s",
                    (t0, t_end),
                )
                conn.execute(
                    "DELETE FROM poll_diagnostics WHERE ts >= %s AND ts < %s",
                    (t0, t_end),
                )
                conn.execute(
                    """
                    UPDATE power_calibration
                    SET estimated_flow_lpm = %s,
                        glycol_heat_cap_wh_per_l_k = %s,
                        notes = %s,
                        updated_at = %s
                    WHERE is_active = TRUE
                    """,
                    (orig_cal[0], orig_cal[1], orig_cal[2], orig_cal[3]),
                )
                conn.commit()


def test_phase4e_aux_migration_storage_api_and_heater_energy() -> None:
    from pathlib import Path

    from sprsun_monitor.config import AuxConfig, load_aux_devices
    from sprsun_monitor.energy.aux_energy import integrate_dhw_heater_samples
    from sprsun_monitor.storage.models import AuxDeviceReadingRow, AuxPollDiagnosticRow

    dsn = _require_test_dsn()
    t0 = datetime(2099, 8, 1, 18, 0, 0, tzinfo=UTC)
    t_end = t0 + timedelta(hours=2)
    aux_devices = load_aux_devices(
        Path(__file__).resolve().parents[1] / "config" / "aux_devices.yaml"
    )

    readings = [
        AuxDeviceReadingRow(
            ts=t0,
            device_key="indoor_thermostat",
            role="indoor_thermostat",
            temp_c=22.5,
            setpoint_c=22.0,
            switch_on=True,
            is_heating=True,
            raw_dps={"1": True, "2": 44, "3": 45, "104": True},
        ),
        AuxDeviceReadingRow(
            ts=t0 + timedelta(minutes=1),
            device_key="dhw_heater_plug",
            role="dhw_heater_plug",
            power_w=15.2,
            voltage_v=231.0,
            current_ma=70.0,
            switch_on=True,
            is_heating=False,
            raw_dps={"1": True, "17": 0, "18": 70, "19": 152, "20": 2310},
        ),
        AuxDeviceReadingRow(
            ts=t0 + timedelta(minutes=2),
            device_key="dhw_heater_plug",
            role="dhw_heater_plug",
            power_w=2000.0,
            voltage_v=230.0,
            current_ma=8700.0,
            switch_on=True,
            is_heating=True,
            raw_dps={"1": True, "17": 120, "18": 8700, "19": 20000, "20": 2300},
        ),
        AuxDeviceReadingRow(
            ts=t0 + timedelta(minutes=3),
            device_key="dhw_heater_plug",
            role="dhw_heater_plug",
            power_w=2000.0,
            voltage_v=230.0,
            current_ma=8700.0,
            switch_on=True,
            is_heating=True,
            raw_dps={"1": True, "17": 120, "18": 8700, "19": 20000, "20": 2300},
        ),
        AuxDeviceReadingRow(
            ts=t0 + timedelta(minutes=4),
            device_key="dhw_heater_plug",
            role="dhw_heater_plug",
            power_w=14.8,
            voltage_v=231.5,
            current_ma=68.0,
            switch_on=True,
            is_heating=False,
            raw_dps={"1": True, "17": 0, "18": 68, "19": 148, "20": 2315},
        ),
    ]
    diags = [
        AuxPollDiagnosticRow(
            ts=t0,
            device_key="indoor_thermostat",
            ok=True,
            latency_ms=19.5,
        ),
        AuxPollDiagnosticRow(
            ts=t0 + timedelta(minutes=4),
            device_key="dhw_heater_plug",
            ok=True,
            latency_ms=21.0,
        ),
    ]
    expected_heater = integrate_dhw_heater_samples(
        [(r.ts, r.power_w, r.is_heating) for r in readings if r.role == "dhw_heater_plug"]
    )

    with StorageRepository(dsn) as write_repo:
        write_repo.migrate()
        with psycopg.connect(dsn) as conn:
            hypertables = {
                row[0]
                for row in conn.execute(
                    "SELECT hypertable_name FROM timescaledb_information.hypertables"
                ).fetchall()
            }
            assert "aux_device_readings" in hypertables

        try:
            write_repo.persist_aux_cycle(readings, diags)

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
                with (
                    pool.connection() as conn,
                    pytest.raises(psycopg.errors.ReadOnlySqlTransaction),
                ):
                    conn.execute(
                        "INSERT INTO aux_poll_diagnostics (ts, device_key, ok) "
                        "VALUES (%s, 'ro_test', TRUE)",
                        (t0,),
                    )

                ro_repo = ReadOnlyStorageRepository(pool)
                sql_heater = ro_repo.query_dhw_heater_energy(t0, t_end)
                assert sql_heater.dhw_heater_kwh == pytest.approx(
                    expected_heater.dhw_heater_kwh
                )
                assert sql_heater.dhw_heater_active_hours == pytest.approx(
                    expected_heater.dhw_heater_active_hours
                )
                assert sql_heater.dhw_heater_cycles == expected_heater.dhw_heater_cycles
                assert sql_heater.dhw_heater_peak_w == pytest.approx(
                    expected_heater.dhw_heater_peak_w
                )

                # Raw idle noise remains preserved in DB
                raw_hist = ro_repo.query_aux_history(
                    t0, t_end, device_key="dhw_heater_plug", bucket_minutes=1
                )
                assert any(
                    p.power_w == pytest.approx(15.2) and p.is_heating is False for p in raw_hist
                )

                web_app = create_app(
                    repo=ro_repo,
                    api_cfg=ApiConfig(_env_file=None),  # type: ignore[call-arg]
                    weather_cfg=WeatherConfig(_env_file=None),  # type: ignore[call-arg]
                    aux_cfg=AuxConfig(_env_file=None),  # type: ignore[call-arg]
                    aux_devices=aux_devices,
                    now_fn=lambda: t0 + timedelta(minutes=5),
                )
                with TestClient(web_app) as client:
                    live_res = client.get("/api/v1/aux/live")
                    assert live_res.status_code == 200
                    by_key = {d["device_key"]: d for d in live_res.json()["devices"]}
                    assert by_key["indoor_thermostat"]["temp_c"] == pytest.approx(22.5)
                    assert by_key["dhw_heater_plug"]["is_heating"] is False

                    hist_res = client.get(
                        "/api/v1/aux/history",
                        params={
                            "from": t0.isoformat(),
                            "to": t_end.isoformat(),
                            "role": "indoor_thermostat",
                        },
                    )
                    assert hist_res.status_code == 200
                    assert hist_res.json()["points"][0]["indoor_temp_c"] == pytest.approx(22.5)

                    en_res = client.get(
                        "/api/v1/energy",
                        params={"start": t0.isoformat(), "end": t_end.isoformat(), "bucket": "raw"},
                    )
                    assert en_res.status_code == 200
                    en_data = en_res.json()
                    assert en_data["dhw_heater_kwh"] == pytest.approx(
                        expected_heater.dhw_heater_kwh
                    )
                    assert en_data["totals"]["total_kwh_vi"] == pytest.approx(0.0)
            finally:
                pool.close()
        finally:
            with psycopg.connect(dsn) as conn:
                conn.execute(
                    "DELETE FROM aux_device_readings WHERE ts >= %s AND ts < %s",
                    (t0, t_end),
                )
                conn.execute(
                    "DELETE FROM aux_poll_diagnostics WHERE ts >= %s AND ts < %s",
                    (t0, t_end),
                )
                conn.commit()
