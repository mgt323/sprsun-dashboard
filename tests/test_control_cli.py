"""Offline CLI tests for Phase 4b `sprsun set`, `sprsun control`, and `sprsun calibration`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from sprsun_monitor.cli import app as cli_mod
from sprsun_monitor.cli.app import app

runner = CliRunner()


def _mock_client_factory(handler: Any) -> Any:
    transport = httpx.MockTransport(handler)

    def _factory(base_url: str, *, timeout_s: float = 10.0) -> httpx.Client:
        return httpx.Client(base_url=base_url, transport=transport, timeout=timeout_s)

    return _factory


def test_cli_set_mock_and_locked_modes(tmp_path: Path) -> None:
    missing_yaml = tmp_path / "does_not_exist.yaml"
    assert not missing_yaml.exists()

    ok = runner.invoke(
        app,
        ["set", "heating_setpoint", "29.0", "--mock", "--yes", "--json"],
    )
    assert ok.exit_code == 0, ok.output
    data = json.loads(ok.output)
    assert data["status"] == "succeeded"
    assert data["pre_read_raw"] == 285
    assert data["post_read_raw"] == 290

    locked = runner.invoke(
        app,
        ["set", "heating_setpoint", "29.0", "--mock", "--locked", "--yes"],
    )
    assert locked.exit_code == 2

    dry_locked = runner.invoke(
        app,
        ["set", "heating_setpoint", "29.0", "--mock", "--locked", "--dry-run", "--yes", "--json"],
    )
    assert dry_locked.exit_code == 0, dry_locked.output
    assert json.loads(dry_locked.output)["status"] == "dry_run_ok"


def test_cli_set_api_remote_fallback_confirm_no_wait_and_timeout_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing_yaml = tmp_path / "missing.yaml"
    cancel_called = {"count": 0}
    poll_count = {"n": 0}
    control_enabled = True
    force_queued = False

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/api/v1/control/status":
            return httpx.Response(
                200,
                json={
                    "control_enabled": control_enabled,
                    "poller_alive": True,
                    "latest_fast_age_s": 5.0,
                    "pending_count": 0,
                    "writes_last_hour": 0,
                    "max_writes_per_hour": 30,
                    "dry_runs_last_hour": 0,
                    "max_dry_runs_per_hour": 60,
                    "allowlist": [
                        {
                            "register_key": "heating_setpoint",
                            "name": "Heating Setpoint",
                            "fc": 3,
                            "address": 1,
                            "write_fc": 6,
                            "data_type": "int16",
                            "unit": "°C",
                            "scale": 0.1,
                            "offset": 0.0,
                            "enum_values": None,
                            "write_policy": {
                                "enabled": True,
                                "min_value": 15.0,
                                "max_value": 45.0,
                                "step": 0.1,
                                "allowed_values": None,
                                "side_effect_note": None,
                            },
                        }
                    ],
                },
            )
        if request.method == "POST" and path == "/api/v1/control/preview":
            return httpx.Response(
                200,
                json={
                    "register_key": "heating_setpoint",
                    "name": "Heating Setpoint",
                    "fc": 3,
                    "address": 1,
                    "write_fc": 6,
                    "unit": "°C",
                    "current_raw": 285,
                    "current_value": 28.5,
                    "target_raw": 290,
                    "target_value": 29.0,
                    "is_noop": False,
                    "dry_run": False,
                    "control_enabled": control_enabled,
                    "can_execute": control_enabled,
                    "expected_current_raw": 285,
                    "snapshot_ts": "2026-12-28T12:00:00Z",
                    "snapshot_age_s": 10.0,
                    "warnings": [],
                },
            )
        if request.method == "POST" and path == "/api/v1/control/commands":
            return httpx.Response(
                201,
                json={
                    "id": 7,
                    "created_at": "2026-12-28T12:00:00Z",
                    "expires_at": "2026-12-28T12:01:00Z",
                    "register_key": "heating_setpoint",
                    "fc": 3,
                    "address": 1,
                    "write_fc": 6,
                    "target_value": 29.0,
                    "target_raw": 290,
                    "expected_current_raw": 285,
                    "pre_read_raw": None,
                    "post_read_raw": None,
                    "dry_run": False,
                    "source": "cli",
                    "status": "queued",
                },
            )
        if request.method == "GET" and path == "/api/v1/control/commands/7":
            poll_count["n"] += 1
            if force_queued:
                status = "executing" if cancel_called["count"] > 0 else "queued"
            else:
                status = "succeeded"
            return httpx.Response(
                200,
                json={
                    "command": {
                        "id": 7,
                        "status": status,
                        "pre_read_raw": 285,
                        "post_read_raw": 290 if status == "succeeded" else None,
                    },
                    "events": [],
                },
            )
        if request.method == "POST" and path == "/api/v1/control/commands/7/cancel":
            cancel_called["count"] += 1
            return httpx.Response(409, json={"detail": "already executing"})
        return httpx.Response(404, json={"detail": "not found"})

    monkeypatch.setattr(cli_mod, "_make_api_client", _mock_client_factory(handler))

    # Remote host without local registers.yaml falls back to /api/v1/control/status
    res_no_wait = runner.invoke(
        app,
        [
            "set",
            "heating_setpoint",
            "29.0",
            "--registers",
            str(missing_yaml),
            "--no-wait",
            "--yes",
            "--json",
        ],
    )
    assert res_no_wait.exit_code == 0, res_no_wait.output
    assert json.loads(res_no_wait.output)["id"] == 7

    # Interactive decline exits 0 without enqueueing
    declined = runner.invoke(app, ["set", "heating_setpoint", "29.0"], input="n\n")
    assert declined.exit_code == 0
    assert "Cancelled" in declined.output

    # Lockdown exits 2 without prompting
    control_enabled = False
    locked = runner.invoke(app, ["set", "heating_setpoint", "29.0", "--yes"])
    assert locked.exit_code == 2

    # Wait succeeding exits 0
    control_enabled = True
    ok_wait = runner.invoke(app, ["set", "heating_setpoint", "29.0", "--yes", "--json"])
    assert ok_wait.exit_code == 0, ok_wait.output
    assert json.loads(ok_wait.output)["command"]["status"] == "succeeded"

    # Wait timeout triggers best-effort /cancel (409), fetches final status, exits 1
    force_queued = True
    timed_out = runner.invoke(
        app,
        ["set", "heating_setpoint", "29.0", "--yes", "--wait-timeout", "0", "--json"],
    )
    assert timed_out.exit_code == 1
    assert cancel_called["count"] == 1
    assert json.loads(timed_out.output)["command"]["status"] == "executing"


def test_cli_control_and_calibration_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/control/status":
            return httpx.Response(
                200,
                json={
                    "control_enabled": False,
                    "poller_alive": True,
                    "latest_fast_age_s": 5.0,
                    "pending_count": 0,
                    "writes_last_hour": 0,
                    "max_writes_per_hour": 30,
                    "dry_runs_last_hour": 0,
                    "max_dry_runs_per_hour": 60,
                    "allowlist": [],
                },
            )
        if path == "/api/v1/control/commands":
            return httpx.Response(200, json={"items": []})
        if path == "/api/v1/control/commands/1":
            return httpx.Response(
                200,
                json={
                    "command": {
                        "id": 1,
                        "register_key": "heating_setpoint",
                        "status": "succeeded",
                        "dry_run": False,
                        "expected_current_raw": 285,
                        "target_raw": 290,
                        "pre_read_raw": 285,
                        "post_read_raw": 290,
                    },
                    "events": [],
                },
            )
        if path == "/api/v1/control/commands/1/cancel":
            return httpx.Response(200, json={"id": 1, "status": "cancelled"})
        if path == "/api/v1/control/audit":
            return httpx.Response(200, json={"items": []})
        if request.method == "GET" and path == "/api/v1/calibration":
            return httpx.Response(
                200,
                json={
                    "name": "default",
                    "pump_min_w": 93.0,
                    "estimated_flow_lpm": 16.5,
                    "updated_at": "2026-12-28T12:00:00Z",
                    "notes": "old",
                },
            )
        if request.method == "PUT" and path == "/api/v1/calibration":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={
                    "name": "default",
                    "pump_min_w": body["patch"].get("pump_min_w", 93.0),
                    "estimated_flow_lpm": body["patch"].get("estimated_flow_lpm", 16.5),
                    "updated_at": "2026-12-28T12:05:00Z",
                    "notes": body["patch"].get("notes"),
                },
            )
        return httpx.Response(404, json={"detail": "missing"})

    monkeypatch.setattr(cli_mod, "_make_api_client", _mock_client_factory(handler))

    assert runner.invoke(app, ["control", "status"]).exit_code == 0
    assert runner.invoke(app, ["control", "list"]).exit_code == 0
    assert runner.invoke(app, ["control", "show", "1"]).exit_code == 0
    assert runner.invoke(app, ["control", "cancel", "1"]).exit_code == 0
    assert runner.invoke(app, ["control", "audit"]).exit_code == 0

    assert runner.invoke(app, ["calibration", "show"]).exit_code == 0
    # Conflict --notes + --clear-notes -> exit 2
    assert (
        runner.invoke(
            app, ["calibration", "set", "--notes", "hi", "--clear-notes", "--yes"]
        ).exit_code
        == 2
    )
    # Empty -> exit 2
    assert runner.invoke(app, ["calibration", "set", "--yes"]).exit_code == 2
    # Unknown key -> exit 2
    assert runner.invoke(app, ["calibration", "set", "--set", "bogus=1", "--yes"]).exit_code == 2
    # Valid update -> exit 0
    res = runner.invoke(
        app,
        [
            "calibration",
            "set",
            "--set",
            "estimated_flow_lpm=15.5",
            "--clear-notes",
            "--yes",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    updated = json.loads(res.output)
    assert updated["estimated_flow_lpm"] == pytest.approx(15.5)
    assert updated["notes"] is None
