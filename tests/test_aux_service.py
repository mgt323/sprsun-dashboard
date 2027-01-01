"""Hermetic unit tests for Phase 4e aux_devices package and CLI commands."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from sprsun_monitor.aux_devices import (
    AuxPollerService,
    AuxTransportError,
    MockAuxTransport,
    ReadOnlyTuyaClient,
    decode_aux_reading,
)
from sprsun_monitor.cli.app import app
from sprsun_monitor.config import AuxConfig, AuxDeviceConfig, AuxDevicesConfig, load_aux_devices
from sprsun_monitor.storage.models import (
    AuxDeviceReadingRow,
    AuxPollDiagnosticRow,
    StorageUnavailableError,
)

_NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=UTC)
_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "aux_devices.yaml"


def _load_real_devices() -> AuxDevicesConfig:
    return load_aux_devices(_CONFIG_PATH)


def test_decode_aux_reading_bht002_and_lsp16dl_heating_threshold() -> None:
    devices = _load_real_devices()
    thermo = devices.get_by_key("indoor_thermostat")
    plug = devices.get_by_key("dhw_heater_plug")
    assert thermo is not None and plug is not None

    t_row = decode_aux_reading(
        thermo,
        {"1": True, "2": 44, "3": 45, "4": "0", "5": False, "6": False, "104": True},
        _NOW,
    )
    assert t_row.temp_c == pytest.approx(22.5)
    assert t_row.setpoint_c == pytest.approx(22.0)
    assert t_row.switch_on is True
    assert t_row.is_heating is True
    assert t_row.raw_dps["4"] == "0"
    assert t_row.raw_dps["104"] is True

    # Plug actively heating (1985.0 W >= 500 W)
    p_hot = decode_aux_reading(
        plug,
        {"1": True, "17": 120, "18": 8700, "19": 19850, "20": 2315},
        _NOW,
    )
    assert p_hot.power_w == pytest.approx(1985.0)
    assert p_hot.voltage_v == pytest.approx(231.5)
    assert p_hot.current_ma == pytest.approx(8700.0)
    assert p_hot.switch_on is True
    assert p_hot.is_heating is True
    assert p_hot.raw_dps["17"] == 120

    # Plug idle noise (15.2 W < 500 W) MUST report is_heating=False even when switch_on=True
    p_idle = decode_aux_reading(
        plug,
        {"1": True, "17": 0, "18": 75, "19": 152, "20": 2320},
        _NOW,
    )
    assert p_idle.power_w == pytest.approx(15.2)
    assert p_idle.switch_on is True
    assert p_idle.is_heating is False


def test_readonly_tuya_client_closes_retries_and_redacts_secrets() -> None:
    plug = _load_real_devices().get_by_key("dhw_heater_plug")
    assert plug is not None
    secret = "k1`k2<k3$k456789"
    assert len(secret) == 16

    created: list[FakeTuyaDev] = []
    sleeps: list[float] = []
    calls = 0

    class FakeTuyaDev:
        def __init__(self, fail_mode: str | None) -> None:
            self.fail_mode = fail_mode
            self.closed = False
            self.timeout: float | None = None
            self.persistent: bool | None = None
            self.retry_limit: int | None = None

        def set_socketTimeout(self, timeout_s: float) -> None:
            self.timeout = timeout_s

        def set_socketPersistent(self, persistent: bool) -> None:
            self.persistent = persistent

        def set_socketRetryLimit(self, limit: int) -> None:
            self.retry_limit = limit

        def status(self) -> dict[str, Any]:
            if self.fail_mode == "boom":
                raise OSError(f"handshake failed for key={secret}")
            if self.fail_mode == "err_dict":
                return {"Error": f"Invalid key {secret}", "Err": "914"}
            return {"dps": {"1": True, "19": 19500}}

        def close(self) -> None:
            self.closed = True

    def factory_flaky(_dev: AuxDeviceConfig, _key: str) -> FakeTuyaDev:
        nonlocal calls
        calls += 1
        inst = FakeTuyaDev("boom" if calls == 1 else None)
        created.append(inst)
        return inst

    client = ReadOnlyTuyaClient(
        socket_timeout_s=4.0,
        max_retries=2,
        device_factory=factory_flaky,
        sleep_fn=sleeps.append,
    )
    res = client.poll_device(plug, secret)
    assert res.dps == {"1": True, "19": 19500}
    assert calls == 2
    assert sleeps == [0.5]
    assert all(d.closed for d in created)
    assert all(d.persistent is False for d in created)
    assert all(d.timeout == 4.0 for d in created)

    # Persistent failure redacts secret from AuxTransportError
    created.clear()
    fail_sleeps: list[float] = []

    def factory_fail(_dev: AuxDeviceConfig, _key: str) -> FakeTuyaDev:
        inst = FakeTuyaDev("err_dict")
        created.append(inst)
        return inst

    fail_client = ReadOnlyTuyaClient(
        max_retries=2,
        device_factory=factory_fail,
        sleep_fn=fail_sleeps.append,
    )
    with pytest.raises(AuxTransportError) as exc_info:
        fail_client.poll_device(plug, secret)
    assert secret not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)
    assert fail_sleeps == [0.5, 1.5]
    assert len(created) == 3 and all(d.closed for d in created)


def test_aux_poller_service_isolation_heartbeat_and_migration_retry(tmp_path: Path) -> None:
    devices = _load_real_devices()
    heartbeat = tmp_path / "aux.healthy"
    cfg = AuxConfig(_env_file=None, heartbeat_path=heartbeat)  # type: ignore[call-arg]

    class FakeRepo:
        def __init__(self) -> None:
            self.migrate_attempts = 0
            self.readings: list[AuxDeviceReadingRow] = []
            self.diagnostics: list[AuxPollDiagnosticRow] = []

        def migrate(self) -> list[str]:
            self.migrate_attempts += 1
            if self.migrate_attempts == 1:
                raise StorageUnavailableError("db starting")
            return ["004_aux_devices.sql"]

        def persist_aux_cycle(
            self,
            readings: Sequence[AuxDeviceReadingRow],
            diagnostics: Sequence[AuxPollDiagnosticRow],
        ) -> None:
            self.readings.extend(readings)
            self.diagnostics.extend(diagnostics)

    class PartialFailTransport:
        def poll_device(self, device: AuxDeviceConfig, local_key: str) -> Any:
            if device.device_key == "dhw_heater_plug":
                raise AuxTransportError("timeout")
            return MockAuxTransport().poll_device(device, local_key)

    repo = FakeRepo()
    sleeps: list[float] = []
    service = AuxPollerService(
        PartialFailTransport(),
        devices,
        repo,
        cfg,
        environ={
            "SPRSUN_AUX_KEY_INDOOR_THERMOSTAT": "0123456789abcdef",
            "SPRSUN_AUX_KEY_DHW_HEATER_PLUG": "fedcba9876543210",
        },
        env_file=None,
        now_fn=lambda: _NOW,
        sleep_fn=sleeps.append,
    )
    service.startup(retry_on_db_error=True)
    assert repo.migrate_attempts == 2
    assert sleeps == [2.0]

    cycle = service.poll_once(migrate=False, persist=True)
    assert cycle.ok_count == 1
    assert len(cycle.readings) == 1
    assert cycle.readings[0].device_key == "indoor_thermostat"
    assert len(cycle.diagnostics) == 2
    assert heartbeat.exists()


def test_cli_aux_validate_and_poll_mock_dry_run(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    secret = "ab`cd<ef$gh12345"
    monkeypatch.setenv("SPRSUN_AUX_KEY_INDOOR_THERMOSTAT", secret)
    monkeypatch.setenv("SPRSUN_AUX_KEY_DHW_HEATER_PLUG", "short")

    res_warn = runner.invoke(app, ["aux", "validate"])
    assert res_warn.exit_code == 0, res_warn.output
    assert secret not in res_warn.output
    assert "OK (16" in res_warn.output
    assert "redacted)" in res_warn.output
    assert "len=5" in res_warn.output
    assert "length 5" in res_warn.output

    res_req = runner.invoke(app, ["aux", "validate", "--require-keys"])
    assert res_req.exit_code == 1

    res_poll = runner.invoke(app, ["aux", "poll", "--mock", "--once", "--dry-run"])
    assert res_poll.exit_code == 0, res_poll.output
    assert "2/2 OK, dry-run" in res_poll.output
    assert "indoor_th" in res_poll.output
    assert "dhw_heate" in res_poll.output
    assert "22.5" in res_poll.output
    assert "1985.0" in res_poll.output
