"""Offline FastAPI contract tests for Phase 4b control queue and DB calibration editing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sprsun_monitor.api import create_app
from sprsun_monitor.config import ApiConfig, ControlConfig, WeatherConfig
from sprsun_monitor.energy.models import PowerCalibration
from sprsun_monitor.registers.schema import RegisterMap
from sprsun_monitor.storage.models import (
    AuditEventType,
    CalibrationNotFoundError,
    CalibrationPatch,
    CommandStatus,
    ConfigSnapshotRow,
    ControlAuditRow,
    ControlCommandRow,
    ControlQueueConflictError,
    ControlQueueSummary,
    ControlRateLimitError,
    ControlSchemaNotReadyError,
    ControlStaleStateError,
    PollDiagnosticRow,
    SettingsSnapshotData,
    TelemetryFastRow,
)

NOW_UTC = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)


def _baseline_snapshot() -> ConfigSnapshotRow:
    coils = [False] * 60
    coils[40] = True
    cfg = [0] * 51
    cfg[1] = 285  # heating_setpoint = 28.5 C
    cfg[5] = 1  # test_mode_enum = 1
    sched = [0] * 44
    sched[2] = 6  # timer1_tue_on_hour = 6
    sched[30] = (-50) & 0xFFFF  # tz1_heating_temp = -5.0 C
    return ConfigSnapshotRow(
        ts=NOW_UTC - timedelta(seconds=30),
        fingerprint="fp-ctrl",
        reason="startup",
        blocks={
            "raw_fc01_coils_0_59": coils,
            "raw_fc03_config_0_50": cfg,
            "raw_fc03_rtc_182_187": [26, 12, 28, 12, 0, 1],
            "raw_fc03_schedules_218_261": sched,
            "raw_fc03_fw_325_329": [1, 3, 2, 2325, 0],
            "raw_fc03_antileg_471_476": [17026, 0, 1, 8, 0, 11],
        },
        diff={},
        poll_latency_ms=100.0,
    )


class FakeRO:
    def __init__(self) -> None:
        self.calibration = PowerCalibration(
            updated_at=NOW_UTC - timedelta(minutes=10),
            estimated_flow_lpm=16.5,
            glycol_heat_cap_wh_per_l_k=1.07,
            notes="initial",
        )
        self.snapshot: ConfigSnapshotRow | None = _baseline_snapshot()
        self.summary = ControlQueueSummary(
            latest_fast_diag=PollDiagnosticRow(
                ts=NOW_UTC - timedelta(seconds=10),
                tier="fast",
                ok=True,
                poll_latency_ms=100.0,
                batches_count=5,
            ),
        )
        self.commands: list[ControlCommandRow] = []
        self.events: list[ControlAuditRow] = []
        self.latest_telemetry: TelemetryFastRow | None = TelemetryFastRow(
            ts=NOW_UTC - timedelta(seconds=10),
            inlet_temp_c=31.0,
            outlet_temp_c=36.0,
            outdoor_temp_c=1.5,
            hot_water_temp_c=35.0,
            discharge_gas_temp_c=68.0,
            evaporation_temp_c=-5.0,
            comp_act_speed_rps=48.0,
            motor_power_kw=1.4,
            motor_voltage_v=136,
            motor_current_a=5.9,
            dc_fan2_feedback_rpm=450,
            pump_output_pct=100.0,
            candidates={"drive_temp_candidate": 30.0},
            raw_fc02_0_14_mask=(1 << 6) | (1 << 8),
            poll_latency_ms=100.0,
        )

    def get_active_calibration(self) -> PowerCalibration:
        return self.calibration

    def fetch_latest_config_snapshot(self) -> ConfigSnapshotRow | None:
        return self.snapshot

    def fetch_latest_settings_snapshot(self) -> SettingsSnapshotData:
        return SettingsSnapshotData(snapshot=self.snapshot, calibration=self.calibration)

    def fetch_live_snapshot(self, now_utc: datetime) -> Any:
        from sprsun_monitor.storage.models import LiveSnapshotData

        return LiveSnapshotData(
            calibration=self.calibration,
            latest_telemetry=self.latest_telemetry,
            latest_diagnostic=self.summary.latest_fast_diag,
        )

    def get_control_queue_summary(self, now_utc: datetime) -> ControlQueueSummary:
        return self.summary

    def list_control_commands(
        self,
        *,
        limit: int = 30,
        status: CommandStatus | None = None,
        register_key: str | None = None,
    ) -> list[ControlCommandRow]:
        out = list(self.commands)
        if status is not None:
            out = [c for c in out if c.status == status]
        if register_key is not None:
            out = [c for c in out if c.register_key == register_key]
        return out[:limit]

    def get_control_command_with_events(
        self,
        command_id: int,
    ) -> tuple[ControlCommandRow, list[ControlAuditRow]] | None:
        for cmd in self.commands:
            if cmd.id == command_id:
                return (cmd, [e for e in self.events if e.command_id == command_id])
        return None

    def list_control_audit(
        self,
        *,
        limit: int = 50,
        register_key: str | None = None,
        event_type: AuditEventType | None = None,
    ) -> list[ControlAuditRow]:
        out = list(self.events)
        if register_key is not None:
            out = [e for e in out if e.register_key == register_key]
        if event_type is not None:
            out = [e for e in out if e.event_type == event_type]
        return out[:limit]


class FakeRW:
    def __init__(self, ro: FakeRO) -> None:
        self.ro = ro
        self.calls = 0
        self.raise_error: Exception | None = None
        self.next_id = 1

    def enqueue_command(
        self,
        reg: Any,
        reg_map: RegisterMap,
        *,
        target_value: bool | int | float,
        target_raw: bool | int,
        expected_current_raw: bool | int,
        dry_run: bool,
        ttl_s: int,
        source: str,
        reason: str | None,
        client_host: str | None,
        now_utc: datetime,
        max_writes_per_hour: int,
    ) -> ControlCommandRow:
        self.calls += 1
        if self.raise_error is not None:
            raise self.raise_error
        cmd = ControlCommandRow(
            id=self.next_id,
            created_at=now_utc,
            expires_at=now_utc + timedelta(seconds=ttl_s),
            register_key=reg.key,
            fc=int(reg.fc),
            address=reg.address,
            write_fc=5 if int(reg.fc) == 1 else 6,
            target_value=target_value,
            target_raw=target_raw,
            expected_current_raw=expected_current_raw,
            dry_run=dry_run,
            source=source,
            reason=reason,
            status="queued",
        )
        self.next_id += 1
        self.ro.commands.append(cmd)
        self.ro.events.append(
            ControlAuditRow(
                id=len(self.ro.events) + 1,
                ts=now_utc,
                command_id=cmd.id,
                event_type="enqueued",
                register_key=cmd.register_key,
                fc=cmd.fc,
                address=cmd.address,
                dry_run=cmd.dry_run,
                source=cmd.source,
                before_raw=expected_current_raw,
                target_raw=target_raw,
                after_raw=None,
                details={"client_host": client_host},
            )
        )
        return cmd

    def cancel_command(
        self,
        command_id: int,
        *,
        now_utc: datetime,
        client_host: str | None = None,
    ) -> ControlCommandRow | None:
        self.calls += 1
        if self.raise_error is not None:
            raise self.raise_error
        for idx, cmd in enumerate(self.ro.commands):
            if cmd.id == command_id:
                if cmd.status != "queued":
                    raise ControlQueueConflictError("cannot cancel")
                updated = cmd.model_copy(update={"status": "cancelled", "completed_at": now_utc})
                self.ro.commands[idx] = updated
                return updated
        return None

    def update_active_calibration(
        self,
        patch: CalibrationPatch,
        expected_updated_at: datetime,
        *,
        now_utc: datetime,
    ) -> PowerCalibration:
        self.calls += 1
        if self.raise_error is not None:
            raise self.raise_error
        cur = self.ro.calibration
        if cur.updated_at != expected_updated_at:
            raise ControlStaleStateError("stale calibration")
        updates = {k: getattr(patch, k) for k in patch.model_fields_set}
        if all(getattr(cur, k) == v for k, v in updates.items()):
            return cur
        updated = cur.model_copy(update={**updates, "updated_at": now_utc})
        self.ro.calibration = updated
        return updated


def _make_ctrl_client(
    reg_map: RegisterMap,
    *,
    control_enabled: bool = False,
    with_write_repo: bool = True,
) -> tuple[TestClient, FakeRO, FakeRW]:
    ro = FakeRO()
    rw = FakeRW(ro)
    app = create_app(
        repo=ro,
        write_repo=rw if with_write_repo else None,
        reg_map=reg_map,
        api_cfg=ApiConfig(_env_file=None),  # type: ignore[call-arg]
        weather_cfg=WeatherConfig(_env_file=None),  # type: ignore[call-arg]
        control_cfg=ControlConfig(_env_file=None, enabled=control_enabled),  # type: ignore[call-arg]
        now_fn=lambda: NOW_UTC,
    )
    return TestClient(app), ro, rw


def test_control_status_preview_lockdown_and_ro_isolation(
    control_mock_register_map: RegisterMap,
) -> None:
    client, _ro, rw = _make_ctrl_client(control_mock_register_map, control_enabled=False)

    st = client.get("/api/v1/control/status")
    assert st.status_code == 200
    body = st.json()
    assert body["control_enabled"] is False
    assert body["poller_alive"] is True
    assert len(body["allowlist"]) == 5

    # Preview runs strictly on RO pool (rw.calls == 0)
    prev = client.post(
        "/api/v1/control/preview",
        json={"register_key": "heating_setpoint", "value": 29.0, "dry_run": False},
    )
    assert prev.status_code == 200
    p = prev.json()
    assert p["current_raw"] == 285
    assert p["target_raw"] == 290
    assert p["is_noop"] is False
    assert p["can_execute"] is False
    assert rw.calls == 0

    # 422 validation MUST run before 403 lockdown rejection
    bad_unver = client.post(
        "/api/v1/control/commands",
        json={
            "register_key": "cooling_setpoint",
            "value": 24.0,
            "expected_current_raw": 0,
            "confirm": True,
            "dry_run": False,
        },
    )
    assert bad_unver.status_code == 422

    # Valid live enqueue under lockdown -> 403
    locked = client.post(
        "/api/v1/control/commands",
        json={
            "register_key": "heating_setpoint",
            "value": 29.0,
            "expected_current_raw": 285,
            "confirm": True,
            "dry_run": False,
        },
    )
    assert locked.status_code == 403

    # dry_run=true permitted even when control_enabled=False
    dry = client.post(
        "/api/v1/control/commands",
        json={
            "register_key": "heating_setpoint",
            "value": 29.0,
            "expected_current_raw": 285,
            "confirm": True,
            "dry_run": True,
        },
    )
    assert dry.status_code == 201
    cmd_id = dry.json()["id"]
    assert client.get(f"/api/v1/control/commands/{cmd_id}").status_code == 200
    assert client.get("/api/v1/control/commands?status=bogus").status_code == 422
    assert client.get("/api/v1/control/audit?event_type=bogus").status_code == 422
    assert client.post(f"/api/v1/control/commands/{cmd_id}/cancel").status_code == 200
    assert client.post(f"/api/v1/control/commands/{cmd_id}/cancel").status_code == 409
    assert client.post("/api/v1/control/commands/999/cancel").status_code == 404


def test_control_error_mapping_and_missing_write_repo(
    control_mock_register_map: RegisterMap,
) -> None:
    client, _ro, rw = _make_ctrl_client(control_mock_register_map, control_enabled=True)
    payload = {
        "register_key": "heating_setpoint",
        "value": 29.0,
        "expected_current_raw": 285,
        "confirm": True,
    }

    rw.raise_error = ControlStaleStateError("stale")
    assert client.post("/api/v1/control/commands", json=payload).status_code == 409

    rw.raise_error = ControlRateLimitError("rate limit")
    assert client.post("/api/v1/control/commands", json=payload).status_code == 429

    rw.raise_error = ControlSchemaNotReadyError("no 003")
    assert client.post("/api/v1/control/commands", json=payload).status_code == 503

    client_ro, _ro2, _rw2 = _make_ctrl_client(
        control_mock_register_map, control_enabled=True, with_write_repo=False
    )
    assert client_ro.post("/api/v1/control/commands", json=payload).status_code == 503


def test_calibration_update_aware_datetime_cas_and_thermal_propagation(
    control_mock_register_map: RegisterMap,
) -> None:
    client, ro, rw = _make_ctrl_client(control_mock_register_map, control_enabled=False)
    orig_ts = ro.calibration.updated_at
    assert orig_ts is not None

    # Naive datetime rejected cleanly with HTTP 422 (AwareDatetime)
    naive = client.put(
        "/api/v1/calibration",
        json={
            "patch": {"estimated_flow_lpm": 15.0},
            "expected_updated_at": orig_ts.replace(tzinfo=None).isoformat(),
            "confirm": True,
        },
    )
    assert naive.status_code == 422

    # Explicit null on NOT NULL field rejected with 422
    bad_null = client.put(
        "/api/v1/calibration",
        json={
            "patch": {"pump_min_w": None},
            "expected_updated_at": orig_ts.isoformat(),
            "confirm": True,
        },
    )
    assert bad_null.status_code == 422

    # Valid update works even when control_enabled=False and propagates to live/metadata/settings
    ok = client.put(
        "/api/v1/calibration",
        json={
            "patch": {"estimated_flow_lpm": 12.0, "notes": None},
            "expected_updated_at": orig_ts.isoformat(),
            "confirm": True,
        },
    )
    assert ok.status_code == 200
    assert ok.json()["estimated_flow_lpm"] == pytest.approx(12.0)
    assert ok.json()["notes"] is None

    meta = client.get("/api/v1/metadata").json()
    assert meta["cop_estimation"]["estimated_flow_lpm"] == pytest.approx(12.0)

    settings = client.get("/api/v1/settings").json()
    hw = {item["key"]: item["value"] for item in settings["manual_hardware"]}
    assert hw["estimated_flow_lpm"] == pytest.approx(12.0)

    live = client.get("/api/v1/live").json()
    # Q_th = (12.0 * 60 / 1000) * 1.07 * 5.0 = 3.852 kW
    assert live["cop"]["est_thermal_kw"] == pytest.approx(3.852, abs=0.005)

    # Missing active row -> 404
    rw.raise_error = CalibrationNotFoundError("none")
    assert (
        client.put(
            "/api/v1/calibration",
            json={
                "patch": {"estimated_flow_lpm": 12.0},
                "expected_updated_at": NOW_UTC.isoformat(),
                "confirm": True,
            },
        ).status_code
        == 404
    )


def test_preview_staleness_keys_off_latest_ok_slow_poll(
    control_mock_register_map: RegisterMap,
) -> None:
    client, ro, _rw = _make_ctrl_client(control_mock_register_map, control_enabled=True)
    assert ro.snapshot is not None

    # (a) Old config snapshot (> 8000 s) + fresh successful slow poll (300 s) -> NO >900 s warning
    ro.snapshot = ro.snapshot.model_copy(update={"ts": NOW_UTC - timedelta(seconds=8500)})
    ro.summary = ro.summary.model_copy(
        update={
            "latest_slow_ok_diag": PollDiagnosticRow(
                ts=NOW_UTC - timedelta(seconds=300),
                tier="slow",
                ok=True,
                poll_latency_ms=1200.0,
                batches_count=10,
            )
        }
    )
    res_a = client.post(
        "/api/v1/control/preview",
        json={"register_key": "heating_setpoint", "value": 29.0, "dry_run": False},
    )
    assert res_a.status_code == 200
    body_a = res_a.json()
    assert body_a["slow_poll_age_s"] == pytest.approx(300.0)
    assert body_a["snapshot_age_s"] == pytest.approx(8500.0)
    assert not any("900 s" in w for w in body_a["warnings"])

    # (b) Stale successful slow poll (1200 s) -> emits slow-poll staleness warning
    ro.summary = ro.summary.model_copy(
        update={
            "latest_slow_ok_diag": PollDiagnosticRow(
                ts=NOW_UTC - timedelta(seconds=1200),
                tier="slow",
                ok=True,
                poll_latency_ms=1200.0,
                batches_count=10,
            )
        }
    )
    res_b = client.post(
        "/api/v1/control/preview",
        json={"register_key": "heating_setpoint", "value": 29.0, "dry_run": False},
    )
    assert res_b.status_code == 200
    body_b = res_b.json()
    assert body_b["slow_poll_age_s"] == pytest.approx(1200.0)
    assert any("slow config poll" in w.lower() and "1200 s" in w for w in body_b["warnings"])

    # (c) No slow diag row -> falls back to snapshot_age_s > 900 s warning
    ro.summary = ro.summary.model_copy(update={"latest_slow_ok_diag": None})
    ro.snapshot = ro.snapshot.model_copy(update={"ts": NOW_UTC - timedelta(seconds=1200)})
    res_c = client.post(
        "/api/v1/control/preview",
        json={"register_key": "heating_setpoint", "value": 29.0, "dry_run": False},
    )
    assert res_c.status_code == 200
    body_c = res_c.json()
    assert body_c["slow_poll_age_s"] is None
    assert any("config snapshot" in w.lower() and "1200 s" in w for w in body_c["warnings"])

    # (d) No slow diag row + fresh snapshot (30 s) -> NO staleness warning
    ro.snapshot = ro.snapshot.model_copy(update={"ts": NOW_UTC - timedelta(seconds=30)})
    res_d = client.post(
        "/api/v1/control/preview",
        json={"register_key": "heating_setpoint", "value": 29.0, "dry_run": False},
    )
    assert res_d.status_code == 200
    body_d = res_d.json()
    assert body_d["slow_poll_age_s"] is None
    assert not any("900 s" in w for w in body_d["warnings"])


def test_live_yaml_enum_preview_and_enqueue() -> None:
    from pathlib import Path

    from sprsun_monitor.registers.loader import load_register_map

    live_yaml = Path(__file__).resolve().parent.parent / "config" / "registers.yaml"
    reg_map = load_register_map(live_yaml)
    client, ro, _rw = _make_ctrl_client(reg_map, control_enabled=True)
    assert ro.snapshot is not None
    # Seed a full config block so work_mode (0), pump_work_mode (11), fan_mode (12) are present
    cfg = [0] * 51
    cfg[0] = 1  # Heating
    cfg[11] = 0  # Normal
    cfg[12] = 2  # EcoMode
    ro.snapshot = ro.snapshot.model_copy(
        update={"blocks": {**ro.snapshot.blocks, "raw_fc03_config_0_50": cfg}}
    )

    # Preview pump_work_mode -> 1 (Demand)
    p_pump = client.post(
        "/api/v1/control/preview",
        json={"register_key": "pump_work_mode", "value": 1, "dry_run": False},
    )
    assert p_pump.status_code == 200
    assert p_pump.json()["target_raw"] == 1
    assert p_pump.json()["can_execute"] is True

    # Preview fan_mode -> 1 (Night)
    p_fan = client.post(
        "/api/v1/control/preview",
        json={"register_key": "fan_mode", "value": 1, "dry_run": False},
    )
    assert p_fan.status_code == 200
    assert p_fan.json()["target_raw"] == 1
    assert p_fan.json()["can_execute"] is True

    # Preview work_mode -> 4 (Hot Water + Heat) includes side_effect_note warning
    p_wm = client.post(
        "/api/v1/control/preview",
        json={"register_key": "work_mode", "value": 4, "dry_run": False},
    )
    assert p_wm.status_code == 200
    assert p_wm.json()["target_raw"] == 4
    assert any("3-way valve" in w for w in p_wm.json()["warnings"])

    # Invalid enum code -> 422
    bad = client.post(
        "/api/v1/control/preview",
        json={"register_key": "pump_work_mode", "value": 9, "dry_run": False},
    )
    assert bad.status_code == 422

    # Enqueue valid pump_work_mode = 2 (Interval) -> 201
    enq = client.post(
        "/api/v1/control/commands",
        json={
            "register_key": "pump_work_mode",
            "value": 2,
            "expected_current_raw": 0,
            "confirm": True,
            "dry_run": False,
        },
    )
    assert enq.status_code == 201
    assert enq.json()["target_raw"] == 2

    # Settings exposes enum_values for all 3 confirmed enum registers
    settings = client.get("/api/v1/settings").json()
    pm = {p["key"]: p for p in settings["groups"]["power_mode"]}
    ph = {p["key"]: p for p in settings["groups"]["pump_hydraulics"]}
    assert set(pm["work_mode"]["enum_values"].keys()) == {"0", "1", "2", "3", "4"}
    assert set(ph["pump_work_mode"]["enum_values"].keys()) == {"0", "1", "2"}
    assert set(ph["fan_mode"]["enum_values"].keys()) == {"0", "1", "2", "3"}
