"""Unit tests for TwoTierPoller, SlowSnapshotTracker, outage buffering, and clock guard."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sprsun_monitor.config import PollerConfig
from sprsun_monitor.energy.models import PowerSample
from sprsun_monitor.modbus.replay import MockFW2325Transport
from sprsun_monitor.modbus.types import FunctionCode, ReadResult
from sprsun_monitor.poller.service import TwoTierPoller
from sprsun_monitor.registers.schema import RegisterMap
from sprsun_monitor.storage.models import (
    ConfigSnapshotRow,
    PollDiagnosticRow,
    StorageUnavailableError,
    TelemetryFastRow,
)


class InMemorySink:
    """In-memory fake StorageSink for offline poller unit testing."""

    def __init__(self) -> None:
        self.migrated = 0
        self.telemetry: list[TelemetryFastRow] = []
        self.diagnostics: list[PollDiagnosticRow] = []
        self.snapshots: list[ConfigSnapshotRow] = []
        self.fail_persist = False
        self.latest_sample: PowerSample | None = None
        self.latest_ts: datetime | None = None
        self.latest_snapshot: ConfigSnapshotRow | None = None

    def migrate(self) -> list[str]:
        self.migrated += 1
        return []

    def fetch_latest_power_sample(self) -> PowerSample | None:
        return self.latest_sample

    def fetch_latest_timestamp(self) -> datetime | None:
        return self.latest_ts

    def fetch_latest_config_snapshot(self) -> ConfigSnapshotRow | None:
        return self.latest_snapshot

    def persist_batch(
        self,
        telemetry: Sequence[TelemetryFastRow],
        diagnostics: Sequence[PollDiagnosticRow],
        snapshots: Sequence[ConfigSnapshotRow],
    ) -> None:
        if self.fail_persist:
            raise StorageUnavailableError("simulated DB outage")
        self.telemetry.extend(telemetry)
        self.diagnostics.extend(diagnostics)
        self.snapshots.extend(snapshots)


class FailingFastTransport(MockFW2325Transport):
    """Wrapper allowing injected transient failure on a specific FC02 batch."""

    def __init__(self) -> None:
        super().__init__()
        self.fail_fc02 = False

    def read_fc(self, fc: FunctionCode, address: int, count: int) -> ReadResult:
        if self.fail_fc02 and fc == FunctionCode.DISCRETE_INPUTS:
            return ReadResult(
                fc=fc,
                address=address,
                count=count,
                latency_ms=5.0,
                error="Simulated timeout",
            )
        return super().read_fc(fc, address, count)


class FailingSlowTransport(MockFW2325Transport):
    def __init__(self) -> None:
        super().__init__()
        self.fail_fc01 = False

    def read_fc(self, fc: FunctionCode, address: int, count: int) -> ReadResult:
        if self.fail_fc01 and fc == FunctionCode.COILS:
            return ReadResult(
                fc=fc,
                address=address,
                count=count,
                latency_ms=5.0,
                error="Simulated FC01 timeout",
            )
        return super().read_fc(fc, address, count)


def test_run_once_executes_slow_once_and_writes_heartbeat(
    fw2325_mock_register_map: RegisterMap,
    tmp_path: Path,
) -> None:
    tx = MockFW2325Transport()
    sink = InMemorySink()
    heartbeat = tmp_path / "hb" / "poller.healthy"
    t0 = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
    times = iter([t0, t0 + timedelta(seconds=1)])

    poller = TwoTierPoller(
        tx,
        fw2325_mock_register_map,
        sink,
        PollerConfig(heartbeat_path=heartbeat),
        retries=0,
        now_fn=lambda: next(times),
        sleep_fn=lambda _s: None,
    )
    row = poller.run_once()

    assert row is not None
    assert sink.migrated == 1
    assert poller.slow_cycles_completed == 1
    assert poller.fast_cycles_completed == 1
    assert len(sink.snapshots) == 1
    assert sink.snapshots[0].reason == "startup"
    assert len(sink.telemetry) == 1
    assert row.raw_fc02_0_14_mask is not None
    assert bool((row.raw_fc02_0_14_mask >> 8) & 1) is True  # do4_pump_candidate
    assert bool((row.raw_fc02_0_14_mask >> 9) & 1) is True  # do5_chassis_heater_candidate
    assert "drive_temp_candidate" in row.candidates
    assert heartbeat.exists()


def test_slow_snapshot_skip_diff_audit_and_partial_error_skip(
    fw2325_mock_register_map: RegisterMap,
) -> None:
    tx = FailingSlowTransport()
    sink = InMemorySink()
    now_box = [datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)]

    poller = TwoTierPoller(
        tx,
        fw2325_mock_register_map,
        sink,
        PollerConfig(slow_audit_interval_s=86400.0),
        retries=0,
        now_fn=lambda: now_box[0],
        sleep_fn=lambda _s: None,
    )

    poller.startup()
    assert len(sink.snapshots) == 1
    assert sink.snapshots[0].reason == "startup"

    # Unchanged read -> skipped
    now_box[0] += timedelta(minutes=15)
    assert poller.run_slow_cycle() is None
    poller.flush(force=True)
    assert len(sink.snapshots) == 1

    # Partial slow failure -> skipped (never emit spurious diff)
    tx.fail_fc01 = True
    tx.set_holding(0, 380)
    now_box[0] += timedelta(minutes=15)
    assert poller.run_slow_cycle() is None
    poller.flush(force=True)
    assert len(sink.snapshots) == 1
    assert poller.last_slow_diagnostic is not None
    assert poller.last_slow_diagnostic.ok is False

    # Recovered read with changed setpoint -> 'changed' with diff
    tx.fail_fc01 = False
    now_box[0] += timedelta(minutes=15)
    changed = poller.run_slow_cycle()
    poller.flush(force=True)
    assert changed is not None
    assert changed.reason == "changed"
    assert changed.diff == {"fc3:0": {"old": 350, "new": 380}}

    # After audit_interval_s with no changes -> 'audit'
    now_box[0] += timedelta(hours=24, minutes=1)
    audit = poller.run_slow_cycle()
    poller.flush(force=True)
    assert audit is not None
    assert audit.reason == "audit"
    assert audit.diff == {}


def test_failed_fast_cycle_preserves_prev_sample_and_clamps_backward_clock(
    fw2325_mock_register_map: RegisterMap,
) -> None:
    tx = FailingFastTransport()
    sink = InMemorySink()
    now_box = [datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)]

    poller = TwoTierPoller(
        tx,
        fw2325_mock_register_map,
        sink,
        PollerConfig(max_gap_s=300.0, require_all_fast_batches=True),
        retries=0,
        now_fn=lambda: now_box[0],
        sleep_fn=lambda _s: None,
    )

    # First valid fast cycle
    r1 = poller.run_fast_cycle()
    assert r1 is not None
    assert r1.gap_capped is True

    # Failed fast cycle (missing FC02) must NOT emit telemetry or advance prev_sample
    tx.fail_fc02 = True
    now_box[0] += timedelta(seconds=25)
    assert poller.run_fast_cycle() is None
    assert poller.last_fast_diagnostic is not None
    assert poller.last_fast_diagnostic.ok is False

    # Recovered cycle 50 s after r1 integrates across 50 s
    tx.fail_fc02 = False
    now_box[0] += timedelta(seconds=25)
    r2 = poller.run_fast_cycle()
    assert r2 is not None
    assert r2.gap_capped is False
    assert r2.interval_s == pytest.approx(50.0)

    # Backward NTP step is clamped monotonically (+1 ms)
    now_box[0] = r2.ts - timedelta(seconds=30)
    r3 = poller.run_fast_cycle()
    assert r3 is not None
    assert r3.ts == r2.ts + timedelta(milliseconds=1)


def test_db_outage_buffers_cycles_with_backoff_and_preserves_snapshots(
    fw2325_mock_register_map: RegisterMap,
) -> None:
    tx = MockFW2325Transport()
    sink = InMemorySink()
    mono = [100.0]
    now_box = [datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)]

    poller = TwoTierPoller(
        tx,
        fw2325_mock_register_map,
        sink,
        PollerConfig(buffer_max_cycles=2),
        retries=0,
        clock=lambda: mono[0],
        now_fn=lambda: now_box[0],
        sleep_fn=lambda _s: None,
    )

    sink.fail_persist = True
    poller.run_slow_cycle()
    assert poller.flush() is False  # sets backoff to 5s -> retry_after=105.0
    assert poller.pending_snapshots == 1

    # Buffer holds at most 2 cycle entries, but snapshot is NEVER evicted.
    for _ in range(4):
        now_box[0] += timedelta(seconds=25)
        mono[0] += 1.0
        poller.run_fast_cycle()
        tx.advance_cycle()

    assert poller.pending_cycles == 2
    assert poller.pending_snapshots == 1
    assert poller.flush() is False  # still inside backoff window

    # Advance past backoff and recover DB
    sink.fail_persist = False
    mono[0] += 10.0
    assert poller.flush() is True
    assert poller.pending_cycles == 0
    assert poller.pending_snapshots == 0
    assert len(sink.snapshots) == 1
    assert len(sink.telemetry) == 2


def test_slow_snapshot_ignores_volatile_diffs_and_handles_legacy_expansion() -> None:
    from sprsun_monitor.poller.snapshot import SlowSnapshotTracker
    from sprsun_monitor.registers.loader import load_register_map
    from sprsun_monitor.registers.schema import PollTier

    reg_map = load_register_map(Path("config/registers.yaml"))
    slow_defs = reg_map.raw_blocks_for_tier(PollTier.SLOW)
    tracker = SlowSnapshotTracker(slow_defs)
    t0 = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)

    # Seed legacy 3-block snapshot (unmasked legacy fingerprint string).
    legacy_blocks: dict[str, list[int] | list[bool]] = {
        "raw_fc01_coils_0_59": [False] * 60,
        "raw_fc03_config_0_50": [0] * 51,
        "raw_fc03_fw_325_329": [1, 3, 2, 2325, 0],
    }
    legacy_blocks["raw_fc03_config_0_50"][1] = 285
    legacy_blocks["raw_fc03_config_0_50"][18] = 500
    legacy_blocks["raw_fc03_config_0_50"][19] = 10
    tracker.seed(t0, "legacy-unmasked-fp", legacy_blocks)

    # Expand to all 10 blocks with unchanged overlapping registers (only volatile 18/19 moved).
    expanded: dict[str, list[int] | list[bool]] = {
        b.key: ([False] * b.count if b.fc == FunctionCode.COILS else [0] * b.count)
        for b in slow_defs
    }
    expanded["raw_fc03_config_0_50"][1] = 285
    expanded["raw_fc03_config_0_50"][18] = 400
    expanded["raw_fc03_config_0_50"][19] = 99
    expanded["raw_fc03_fw_325_329"] = [1, 3, 2, 2325, 0]
    expanded["raw_fc03_rtc_182_187"] = [26, 12, 28, 18, 56, 1]

    d_expand = tracker.evaluate(t0 + timedelta(minutes=15), expanded)
    assert d_expand.should_persist is True
    assert d_expand.reason == "startup"
    assert d_expand.diff == {}

    # Volatile updates to fc3:18, fc3:19, and RTC 185..186 must NOT trigger a changed snapshot.
    noisy = {k: list(v) for k, v in expanded.items()}
    noisy["raw_fc03_config_0_50"][18] = 500
    noisy["raw_fc03_config_0_50"][19] = 123
    noisy["raw_fc03_rtc_182_187"] = [26, 12, 28, 20, 15, 1]
    d_noisy = tracker.evaluate(t0 + timedelta(minutes=30), noisy)
    assert d_noisy.should_persist is False

    # Genuine user edit (fc3:1 heating_setpoint 285 -> 286) emits changed with NO volatile keys.
    edited = {k: list(v) for k, v in noisy.items()}
    edited["raw_fc03_config_0_50"][1] = 286
    d_edit = tracker.evaluate(t0 + timedelta(minutes=45), edited)
    assert d_edit.should_persist is True
    assert d_edit.reason == "changed"
    assert d_edit.diff == {"fc3:1": {"old": 285, "new": 286}}


def test_fast_cycle_persists_verified_non_column_active_target_in_candidates() -> None:
    from sprsun_monitor.registers.loader import load_register_map

    reg_map = load_register_map(Path("config/registers.yaml"))
    tx = MockFW2325Transport()
    sink = InMemorySink()
    t0 = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    poller = TwoTierPoller(
        tx,
        reg_map,
        sink,
        PollerConfig(),
        retries=0,
        now_fn=lambda: t0,
        sleep_fn=lambda _s: None,
    )
    row = poller.run_fast_cycle()
    assert row is not None
    assert "active_target_temp_candidate" in row.candidates
    assert row.candidates["active_target_temp_candidate"] == pytest.approx(30.2)
