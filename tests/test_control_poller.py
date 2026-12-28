"""Offline unit tests for TwoTierPoller leader lock, crash recovery, and command execution."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sprsun_monitor.config import ControlConfig, PollerConfig
from sprsun_monitor.energy.models import PowerSample
from sprsun_monitor.modbus.control_protocol import MockWritableFW2325Transport
from sprsun_monitor.modbus.replay import MockFW2325Transport
from sprsun_monitor.poller.service import TwoTierPoller
from sprsun_monitor.registers.schema import RegisterMap
from sprsun_monitor.storage.models import (
    CommandStatus,
    ConfigSnapshotRow,
    ControlCommandRow,
    PollDiagnosticRow,
    StorageUnavailableError,
    TelemetryFastRow,
)


class FakeControlSink:
    """In-memory fake satisfying both `StorageSink` and `ControlQueueSink`."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.leader_acquire_result = True
        self.leader_ensure_result = True
        self.released = 0
        self.commands: list[ControlCommandRow] = []
        self.snapshots: list[ConfigSnapshotRow] = []
        self.fail_persist_once = False
        self.fail_complete_once = False
        self.rate_check_args: list[dict[str, Any]] = []

    def migrate(self) -> list[str]:
        return []

    def fetch_latest_power_sample(self) -> PowerSample | None:
        return None

    def fetch_latest_timestamp(self) -> datetime | None:
        return None

    def fetch_latest_config_snapshot(self) -> ConfigSnapshotRow | None:
        return None

    def persist_batch(
        self,
        telemetry: Sequence[TelemetryFastRow],
        diagnostics: Sequence[PollDiagnosticRow],
        snapshots: Sequence[ConfigSnapshotRow],
    ) -> None:
        if self.fail_persist_once:
            self.fail_persist_once = False
            raise StorageUnavailableError("transient persist error")
        if snapshots:
            self.events.append("persist_snapshot")
        self.snapshots.extend(snapshots)

    def acquire_leader_lock(self) -> bool:
        self.events.append("acquire_leader_lock")
        return self.leader_acquire_result

    def ensure_leader_lock(self) -> bool:
        return self.leader_ensure_result

    def release_leader_lock(self) -> None:
        self.released += 1
        self.events.append("release_leader_lock")

    def recover_interrupted_commands(self, now_utc: datetime) -> int:
        count = 0
        for idx, cmd in enumerate(self.commands):
            if cmd.status == "executing":
                self.commands[idx] = cmd.model_copy(
                    update={"status": "failed_interrupted", "completed_at": now_utc}
                )
                count += 1
        self.events.append(f"recover:{count}")
        return count

    def expire_queued_commands(self, now_utc: datetime) -> int:
        count = 0
        for idx, cmd in enumerate(self.commands):
            if cmd.status == "queued" and cmd.expires_at <= now_utc:
                self.commands[idx] = cmd.model_copy(
                    update={"status": "expired", "completed_at": now_utc}
                )
                count += 1
        return count

    def claim_next_command(self, now_utc: datetime) -> ControlCommandRow | None:
        for idx, cmd in enumerate(self.commands):
            if cmd.status == "queued" and cmd.expires_at > now_utc:
                claimed = cmd.model_copy(update={"status": "executing", "claimed_at": now_utc})
                self.commands[idx] = claimed
                return claimed
        return None

    def count_recent_live_writes(
        self,
        since_utc: datetime,
        *,
        exclude_command_id: int | None = None,
        include_queued: bool = True,
        now_utc: datetime | None = None,
    ) -> int:
        self.rate_check_args.append(
            {
                "exclude_command_id": exclude_command_id,
                "include_queued": include_queued,
            }
        )
        counted = 0
        for cmd in self.commands:
            if cmd.dry_run:
                continue
            if exclude_command_id is not None and cmd.id == exclude_command_id:
                continue
            if cmd.status == "queued" and not include_queued:
                continue
            if cmd.status in (
                "executing",
                "succeeded",
                "failed_verify_mismatch",
                "failed_ambiguous",
            ):
                ref = cmd.completed_at or cmd.created_at
                if ref >= since_utc:
                    counted += 1
        return counted

    def complete_command(
        self,
        command_id: int,
        status: CommandStatus,
        completed_at: datetime,
        *,
        pre_read_raw: bool | int | None = None,
        post_read_raw: bool | int | None = None,
        error_code: int | None = None,
        error_message: str | None = None,
        write_latency_ms: float | None = None,
        verify_latency_ms: float | None = None,
        details: dict[str, Any] | None = None,
    ) -> ControlCommandRow:
        if self.fail_complete_once:
            self.fail_complete_once = False
            raise StorageUnavailableError("transient complete error")
        self.events.append(f"complete:{status}")
        for idx, cmd in enumerate(self.commands):
            if cmd.id == command_id:
                updated = cmd.model_copy(
                    update={
                        "status": status,
                        "completed_at": completed_at,
                        "pre_read_raw": pre_read_raw,
                        "post_read_raw": post_read_raw,
                        "error_code": error_code,
                        "error_message": error_message,
                        "write_latency_ms": write_latency_ms,
                        "verify_latency_ms": verify_latency_ms,
                    }
                )
                self.commands[idx] = updated
                return updated
        raise AssertionError(f"Unknown command id {command_id}")


def _mk_cmd(
    cmd_id: int,
    now_utc: datetime,
    *,
    key: str = "heating_setpoint",
    target_raw: bool | int = 290,
    expected_raw: bool | int = 285,
    dry_run: bool = False,
    status: CommandStatus = "queued",
) -> ControlCommandRow:
    return ControlCommandRow(
        id=cmd_id,
        created_at=now_utc,
        expires_at=now_utc + timedelta(seconds=60),
        register_key=key,
        fc=3 if key != "unit_power_on" else 1,
        address=1 if key != "unit_power_on" else 40,
        write_fc=6 if key != "unit_power_on" else 5,
        target_value=target_raw,
        target_raw=target_raw,
        expected_current_raw=expected_raw,
        dry_run=dry_run,
        status=status,
    )


def test_leader_lock_exclusion_and_unconditional_startup_recovery(
    control_mock_register_map: RegisterMap,
) -> None:
    t0 = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)
    tx = MockWritableFW2325Transport()

    # Leader lock held elsewhere fails startup fast.
    sink_busy = FakeControlSink()
    sink_busy.leader_acquire_result = False
    poller_busy = TwoTierPoller(
        tx,
        control_mock_register_map,
        sink_busy,
        PollerConfig(_env_file=None),  # type: ignore[call-arg]
        retries=0,
        now_fn=lambda: t0,
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(RuntimeError, match="leader advisory lock"):
        poller_busy.startup()

    # Unconditional crash recovery marks leftover executing command failed_interrupted.
    sink = FakeControlSink()
    sink.commands.append(_mk_cmd(1, t0 - timedelta(minutes=5), status="executing"))
    poller = TwoTierPoller(
        tx,
        control_mock_register_map,
        sink,
        PollerConfig(_env_file=None),  # type: ignore[call-arg]
        retries=0,
        now_fn=lambda: t0,
        sleep_fn=lambda _s: None,
    )
    poller.startup()
    assert sink.commands[0].status == "failed_interrupted"
    assert "recover:1" in sink.events
    poller.close()
    assert sink.released == 1


def test_default_control_cfg_isolated_from_env(
    control_mock_register_map: RegisterMap,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPRSUN_CONTROL_ENABLED", "true")
    t0 = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)
    tx = MockWritableFW2325Transport()
    sink = FakeControlSink()
    sink.commands.append(_mk_cmd(1, t0))

    poller = TwoTierPoller(
        tx,
        control_mock_register_map,
        sink,
        PollerConfig(_env_file=None),  # type: ignore[call-arg]
        retries=0,
        now_fn=lambda: t0,
        sleep_fn=lambda _s: None,
    )
    poller.startup()
    res = poller.run_control_step()
    assert res is not None and res.status == "rejected_disabled"
    assert tx.write_calls == []


def test_rate_limit_excludes_current_cmd_and_orders_snapshot_before_complete(
    control_mock_register_map: RegisterMap,
) -> None:
    t0 = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)
    now_box = [t0]
    mono = [10.0]
    tx = MockWritableFW2325Transport(clock=lambda: mono[0], sleep_fn=lambda _s: None)
    sink = FakeControlSink()
    sink.commands.extend(
        [
            _mk_cmd(1, t0, target_raw=290, expected_raw=285),
            _mk_cmd(2, t0, target_raw=295, expected_raw=290),
        ]
    )
    poller = TwoTierPoller(
        tx,
        control_mock_register_map,
        sink,
        PollerConfig(_env_file=None, slow_interval_s=900.0),  # type: ignore[call-arg]
        control_cfg=ControlConfig(_env_file=None, enabled=True, max_writes_per_hour=1),  # type: ignore[call-arg]
        retries=0,
        clock=lambda: mono[0],
        now_fn=lambda: now_box[0],
        sleep_fn=lambda _s: None,
    )
    poller.startup()
    sink.events.clear()

    # 1st write succeeds (exclude_command_id=1, include_queued=False) and refreshes snapshot first.
    r1 = poller.run_control_step()
    assert r1 is not None and r1.status == "succeeded"
    assert sink.rate_check_args[0] == {"exclude_command_id": 1, "include_queued": False}
    assert sink.events.index("persist_snapshot") < sink.events.index("complete:succeeded")
    assert poller._next_slow == pytest.approx(mono[0] + 900.0)

    # 2nd write hits max_writes_per_hour=1.
    r2 = poller.run_control_step()
    assert r2 is not None and r2.status == "rejected_rate_limit"


def test_pending_completion_retry_slow_refresh_pending_and_ambiguous_probe(
    control_mock_register_map: RegisterMap,
) -> None:
    t0 = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)
    now_box = [t0]
    tx = MockWritableFW2325Transport(sleep_fn=lambda _s: None)
    sink = FakeControlSink()
    poller = TwoTierPoller(
        tx,
        control_mock_register_map,
        sink,
        PollerConfig(_env_file=None),  # type: ignore[call-arg]
        control_cfg=ControlConfig(_env_file=None, enabled=True),  # type: ignore[call-arg]
        retries=0,
        now_fn=lambda: now_box[0],
        sleep_fn=lambda _s: None,
    )
    poller.startup()

    # Transient complete_command failure buffers completion and blocks claiming cmd 2.
    sink.commands.append(_mk_cmd(1, t0, target_raw=290, expected_raw=285))
    sink.commands.append(_mk_cmd(2, t0, target_raw=295, expected_raw=290))
    sink.fail_complete_once = True
    assert poller.run_control_step() is None
    assert poller._pending_completion is not None

    # Next tick retries pending completion for cmd 1 instead of claiming cmd 2.
    retried = poller.run_control_step()
    assert retried is not None and retried.id == 1 and retried.status == "succeeded"
    assert poller._pending_completion is None
    assert sink.commands[1].status == "queued"

    # Failed ambiguous write WITH NO probe delta skips immediate slow refresh.
    sink.snapshots.clear()
    tx.fail_write_timeout = True
    tx.fail_write_timeout_applies = False
    r_amb_no = poller.run_control_step()
    assert r_amb_no is not None and r_amb_no.status == "failed_ambiguous"
    assert len(sink.snapshots) == 0

    # Failed ambiguous write WITH silent apply probe delta triggers immediate refresh.
    sink.commands.append(_mk_cmd(3, t0, target_raw=295, expected_raw=290))
    tx.fail_write_timeout_applies = True
    r_amb_yes = poller.run_control_step()
    assert r_amb_yes is not None and r_amb_yes.status == "failed_ambiguous"
    assert len(sink.snapshots) == 1
    tx.fail_write_timeout = False
    tx.fail_write_timeout_applies = False

    # Drift self-heal on skipped_noop refreshes snapshot when controller drifted from baseline.
    sink.snapshots.clear()
    tx.set_holding(1, 300)
    sink.commands.append(_mk_cmd(4, t0, target_raw=300, expected_raw=295))
    r_noop = poller.run_control_step()
    assert r_noop is not None and r_noop.status == "skipped_noop"
    assert len(sink.snapshots) == 1

    # Slow refresh flush failure sets _slow_refresh_pending and retries next tick.
    sink.fail_persist_once = True
    sink.commands.append(_mk_cmd(5, t0, target_raw=305, expected_raw=300))
    r5 = poller.run_control_step()
    assert r5 is not None and r5.status == "succeeded"
    assert poller._slow_refresh_pending is True
    assert poller.run_control_step() is None
    assert poller._slow_refresh_pending is False

    # Lost leader lock stops poller cleanly.
    sink.leader_ensure_result = False
    assert poller.run_control_step() is None
    assert poller._stop_requested is True


def test_plain_readonly_transport_fails_closed(
    control_mock_register_map: RegisterMap,
) -> None:
    t0 = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)
    sink = FakeControlSink()
    sink.commands.append(_mk_cmd(1, t0))
    poller = TwoTierPoller(
        MockFW2325Transport(),
        control_mock_register_map,
        sink,
        PollerConfig(_env_file=None),  # type: ignore[call-arg]
        retries=0,
        now_fn=lambda: t0,
        sleep_fn=lambda _s: None,
    )
    assert poller.run_control_step() is None
    assert sink.commands[0].status == "queued"
