"""Strictly read-only two-tier polling daemon with bounded outage buffering."""

from __future__ import annotations

import contextlib
import logging
import signal
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Protocol

from sprsun_monitor.config import PollerConfig
from sprsun_monitor.discovery.reader import read_with_retry
from sprsun_monitor.energy.integrator import BasisIntegrator
from sprsun_monitor.energy.models import PowerSample
from sprsun_monitor.modbus.client import ReadOnlyTransport
from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.poller.planner import (
    MergedBatch,
    bits_to_mask,
    plan_tier_batches,
    reassemble_raw_blocks,
)
from sprsun_monitor.poller.snapshot import SlowSnapshotTracker
from sprsun_monitor.registers.codec import decode_register
from sprsun_monitor.registers.schema import DataType, PollTier, RegisterMap
from sprsun_monitor.storage.models import (
    ConfigSnapshotRow,
    PollDiagnosticRow,
    StorageUnavailableError,
    TelemetryFastRow,
)

logger = logging.getLogger(__name__)

# Mapping from RegisterDef.key (config/registers.yaml) to TelemetryFastRow field names.
_VERIFIED_FLOAT_FIELDS: dict[str, str] = {
    "inlet_temp": "inlet_temp_c",
    "outlet_temp": "outlet_temp_c",
    "outdoor_temp": "outdoor_temp_c",
    "discharge_gas_temp": "discharge_gas_temp_c",
    "suction_gas_temp": "suction_gas_temp_c",
    "hot_water_temp": "hot_water_temp_c",
    "coil_temp": "coil_temp_c",
    "evaporation_temp": "evaporation_temp_c",
    "suction_superheat": "suction_superheat_k",
    "discharge_pressure": "discharge_pressure_bar",
    "suction_pressure": "suction_pressure_bar",
    "fan_output_pct": "fan_output_pct",
    "pump_output_pct": "pump_output_pct",
    "compressor_required_capacity_pct": "comp_req_capacity_pct",
    "compressor_actual_capacity_pct": "comp_act_capacity_pct",
    "compressor_actual_speed_rps": "comp_act_speed_rps",
    "motor_power_kw": "motor_power_kw",
    "motor_current_a": "motor_current_a",
}

_VERIFIED_INT_FIELDS: dict[str, str] = {
    "dc_fan1_output_rpm": "dc_fan1_output_rpm",
    "dc_fan1_feedback_rpm": "dc_fan1_feedback_rpm",
    "dc_fan2_output_rpm": "dc_fan2_output_rpm",
    "dc_fan2_feedback_rpm": "dc_fan2_feedback_rpm",
    "motor_voltage_v": "motor_voltage_v",
}

_VERIFIED_BOOL_FIELDS: dict[str, str] = {
    "do2_fan_low_speed": "do2_fan_low_speed",
    "do6_crank_heater": "do6_crank_heater",
}


class StorageSink(Protocol):
    """Storage interface required by `TwoTierPoller` (decoupled from psycopg)."""

    def migrate(self) -> list[str]: ...

    def fetch_latest_power_sample(self) -> PowerSample | None: ...

    def fetch_latest_timestamp(self) -> datetime | None: ...

    def fetch_latest_config_snapshot(self) -> ConfigSnapshotRow | None: ...

    def persist_batch(
        self,
        telemetry: Sequence[TelemetryFastRow],
        diagnostics: Sequence[PollDiagnosticRow],
        snapshots: Sequence[ConfigSnapshotRow],
    ) -> None: ...


class _CycleBufferEntry:
    __slots__ = ("telemetry", "diagnostic")

    def __init__(
        self,
        telemetry: TelemetryFastRow | None,
        diagnostic: PollDiagnosticRow,
    ) -> None:
        self.telemetry = telemetry
        self.diagnostic = diagnostic


class TwoTierPoller:
    """Single-threaded monotonic two-tier read-only Modbus poller."""

    def __init__(
        self,
        transport: ReadOnlyTransport,
        reg_map: RegisterMap,
        repository: StorageSink | None,
        poller_cfg: PollerConfig,
        *,
        retries: int = 1,
        max_block_size: int = 36,
        max_gap: int = 6,
        clock: Callable[[], float] = time.monotonic,
        now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._transport = transport
        self._reg_map = reg_map
        self._repository = repository
        self._cfg = poller_cfg
        self._retries = retries
        self._clock = clock
        self._now_fn = now_fn
        self._sleep_fn = sleep_fn

        self._fast_batches: list[MergedBatch] = plan_tier_batches(
            reg_map,
            PollTier.FAST,
            max_block_size=max_block_size,
            max_gap=max_gap,
            include_registers=True,
        )
        self._slow_batches: list[MergedBatch] = plan_tier_batches(
            reg_map,
            PollTier.SLOW,
            max_block_size=max_block_size,
            max_gap=max_gap,
            include_registers=False,
        )
        self._fast_block_defs = reg_map.raw_blocks_for_tier(PollTier.FAST)
        self._slow_block_defs = reg_map.raw_blocks_for_tier(PollTier.SLOW)

        self._integrator = BasisIntegrator(max_gap_s=poller_cfg.max_gap_s)
        self._snapshot_tracker = SlowSnapshotTracker(self._slow_block_defs)
        self._last_emitted_ts: datetime | None = None

        # Cycle-bounded buffer for fast/slow diagnostics + telemetry; non-evicting for snapshots.
        self._cycle_buffer: deque[_CycleBufferEntry] = deque(maxlen=poller_cfg.buffer_max_cycles)
        self._snapshot_buffer: list[ConfigSnapshotRow] = []

        self._db_backoff_s = 5.0
        self._db_retry_after: float | None = None
        self._stop_requested = False
        self._started = False

        # Observability counters
        self.fast_cycles_completed = 0
        self.slow_cycles_completed = 0
        self.last_telemetry: TelemetryFastRow | None = None
        self.last_fast_diagnostic: PollDiagnosticRow | None = None
        self.last_slow_diagnostic: PollDiagnosticRow | None = None
        self.last_snapshot: ConfigSnapshotRow | None = None

    @property
    def fast_batches(self) -> list[MergedBatch]:
        return list(self._fast_batches)

    @property
    def slow_batches(self) -> list[MergedBatch]:
        return list(self._slow_batches)

    @property
    def pending_cycles(self) -> int:
        return len(self._cycle_buffer)

    @property
    def pending_snapshots(self) -> int:
        return len(self._snapshot_buffer)

    def request_stop(self) -> None:
        self._stop_requested = True

    def _next_timestamp(self) -> datetime:
        now = self._now_fn()
        now = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)

        if self._last_emitted_ts is not None and now <= self._last_emitted_ts:
            clamped = self._last_emitted_ts + timedelta(milliseconds=1)
            logger.warning(
                "Backward wall-clock step detected (now=%s <= last=%s); clamping to %s",
                now.isoformat(),
                self._last_emitted_ts.isoformat(),
                clamped.isoformat(),
            )
            now = clamped
        self._last_emitted_ts = now
        return now

    def _touch_heartbeat(self) -> None:
        path = self._cfg.heartbeat_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        except OSError as exc:
            logger.warning("Failed to update heartbeat file %s: %s", path, exc)

    def startup(self) -> None:
        """Run migrations, seed continuity state from DB, and perform initial slow snapshot."""
        if self._repository is not None:
            backoff = 2.0
            while True:
                try:
                    applied = self._repository.migrate()
                    if applied:
                        logger.info("Applied database migration(s): %s", ", ".join(applied))
                    break
                except StorageUnavailableError as exc:
                    if self._stop_requested:
                        raise
                    logger.warning(
                        "Database unavailable during startup migration (%s); retrying in %.1fs",
                        exc,
                        backoff,
                    )
                    self._sleep_fn(backoff)
                    backoff = min(30.0, backoff * 2.0)

            try:
                latest_sample = self._repository.fetch_latest_power_sample()
                if latest_sample is not None:
                    self._integrator.seed(latest_sample)
                latest_ts = self._repository.fetch_latest_timestamp()
                if latest_ts is not None:
                    self._last_emitted_ts = latest_ts
                latest_snap = self._repository.fetch_latest_config_snapshot()
                if latest_snap is not None:
                    self._snapshot_tracker.seed(
                        latest_snap.ts, latest_snap.fingerprint, latest_snap.blocks
                    )
            except StorageUnavailableError as exc:
                logger.warning("Failed to seed continuity state from DB: %s", exc)

        self.run_slow_cycle()
        self.flush(force=True)
        self._started = True

    def _core_fast_batches_ok(
        self,
        succeeded_keys: set[tuple[FunctionCode, int, int]],
    ) -> bool:
        """When require_all_fast_batches=False, require FC03 188..217 and 333..335 batches."""
        required_targets = (188, 333)
        for addr in required_targets:
            covering = [
                b
                for b in self._fast_batches
                if b.fc == FunctionCode.HOLDING_REGISTERS
                and b.start <= addr < (b.start + b.count)
            ]
            if not covering:
                continue
            if not any((b.fc, b.start, b.count) in succeeded_keys for b in covering):
                return False
        return True

    def run_fast_cycle(self) -> TelemetryFastRow | None:
        """Execute one fast-tier Modbus poll cycle and enqueue diagnostic/telemetry rows."""
        ts = self._next_timestamp()
        start_mono = self._clock()
        recovered_total = 0
        errors: dict[str, str] = {}
        raw_results: dict[tuple[FunctionCode, int, int], Sequence[int | bool]] = {}
        decoded: dict[str, object] = {}
        candidates: dict[str, int | float | bool] = {}

        for batch in self._fast_batches:
            result, recovered = read_with_retry(
                self._transport,
                batch.fc,
                batch.start,
                batch.count,
                retries=self._retries,
                backoff_ms=self._cfg.backoff_ms,
                reconnect_on_error=True,
                sleep_fn=self._sleep_fn,
            )
            recovered_total += recovered
            batch_key = (batch.fc, batch.start, batch.count)
            if result.ok and result.values is not None:
                raw_results[batch_key] = result.values
                for reg in batch.registers:
                    rel = reg.address - batch.start
                    raw_slice = result.values[rel : rel + reg.register_count]
                    val = decode_register(reg, raw_slice).value
                    decoded[reg.key] = val
                    if (
                        not reg.verified
                        and reg.fc in (FunctionCode.HOLDING_REGISTERS, FunctionCode.INPUT_REGISTERS)
                        and reg.data_type != DataType.BITMASK
                        and isinstance(val, (int, float, bool))
                    ):
                        candidates[reg.key] = val
            else:
                err_key = f"fc{int(batch.fc)}:{batch.start}:{batch.count}"
                errors[err_key] = result.error or f"error_code={result.error_code}"

        latency_ms = max(0.0, (self._clock() - start_mono) * 1000.0)
        error_count = len(errors)

        can_emit = (
            error_count == 0
            if self._cfg.require_all_fast_batches
            else self._core_fast_batches_ok(set(raw_results.keys()))
        )

        diag = PollDiagnosticRow(
            ts=ts,
            tier="fast",
            ok=can_emit and error_count == 0,
            poll_latency_ms=latency_ms,
            batches_count=len(self._fast_batches),
            recovered_retries=recovered_total,
            error_count=error_count,
            errors=errors,
        )
        self.last_fast_diagnostic = diag
        self.fast_cycles_completed += 1

        if not can_emit:
            self._cycle_buffer.append(_CycleBufferEntry(telemetry=None, diagnostic=diag))
            self.last_telemetry = None
            return None

        assembled = reassemble_raw_blocks(self._fast_batches, raw_results, self._fast_block_defs)
        bits_0_14 = assembled.get("raw_fc02_io_0_14")
        bits_178_186 = assembled.get("raw_fc02_status_178_186")
        mask_0_14 = bits_to_mask([bool(b) for b in bits_0_14]) if bits_0_14 is not None else None
        mask_178_186 = (
            bits_to_mask([bool(b) for b in bits_178_186]) if bits_178_186 is not None else None
        )

        def _float(key: str) -> float | None:
            v = decoded.get(key)
            if isinstance(v, bool) or v is None:
                return None
            return float(v) if isinstance(v, (int, float)) else None

        def _int(key: str) -> int | None:
            v = decoded.get(key)
            if isinstance(v, bool) or v is None:
                return None
            return int(v) if isinstance(v, (int, float)) else None

        def _bool_or_mask(key: str, mask: int | None, bit: int) -> bool | None:
            v = decoded.get(key)
            if isinstance(v, bool):
                return v
            if mask is not None:
                return bool((mask >> bit) & 1)
            return None

        sample = PowerSample(
            ts=ts,
            compressor_actual_speed_rps=_float("compressor_actual_speed_rps"),
            motor_power_kw=_float("motor_power_kw"),
            motor_voltage_v=_float("motor_voltage_v"),
            motor_current_a=_float("motor_current_a"),
            dc_fan1_feedback_rpm=_float("dc_fan1_feedback_rpm"),
            dc_fan2_feedback_rpm=_float("dc_fan2_feedback_rpm"),
            fan_output_pct=_float("fan_output_pct"),
            pump_output_pct=_float("pump_output_pct"),
            do4_pump_candidate=_bool_or_mask("do4_pump_candidate", mask_0_14, 8),
            do5_chassis_heater_candidate=_bool_or_mask(
                "do5_chassis_heater_candidate", mask_0_14, 9
            ),
            do6_crank_heater=_bool_or_mask("do6_crank_heater", mask_0_14, 10),
            do9_backup_heater=(
                decoded.get("do9_backup_heater")
                if isinstance(decoded.get("do9_backup_heater"), bool)
                else None
            ),
        )
        basis = self._integrator.step(sample)

        row_kwargs: dict[str, object] = {
            "ts": ts,
            "candidates": candidates,
            "raw_fc02_0_14_mask": mask_0_14,
            "raw_fc02_178_186_mask": mask_178_186,
            "poll_latency_ms": latency_ms,
            "recovered_retries": recovered_total,
            "error_count": error_count,
            **basis.model_dump(),
        }
        for reg_key, field_name in _VERIFIED_FLOAT_FIELDS.items():
            row_kwargs[field_name] = _float(reg_key)
        for reg_key, field_name in _VERIFIED_INT_FIELDS.items():
            row_kwargs[field_name] = _int(reg_key)
        for reg_key, field_name in _VERIFIED_BOOL_FIELDS.items():
            v = decoded.get(reg_key)
            row_kwargs[field_name] = v if isinstance(v, bool) else None

        row = TelemetryFastRow(**row_kwargs)  # type: ignore[arg-type]
        self._cycle_buffer.append(_CycleBufferEntry(telemetry=row, diagnostic=diag))
        self.last_telemetry = row
        return row

    def run_slow_cycle(self) -> ConfigSnapshotRow | None:
        """Execute one slow-tier snapshot cycle and evaluate config-change tracking."""
        ts = self._next_timestamp()
        start_mono = self._clock()
        recovered_total = 0
        errors: dict[str, str] = {}
        raw_results: dict[tuple[FunctionCode, int, int], Sequence[int | bool]] = {}

        for batch in self._slow_batches:
            result, recovered = read_with_retry(
                self._transport,
                batch.fc,
                batch.start,
                batch.count,
                retries=self._retries,
                backoff_ms=self._cfg.backoff_ms,
                reconnect_on_error=True,
                sleep_fn=self._sleep_fn,
            )
            recovered_total += recovered
            if result.ok and result.values is not None:
                raw_results[(batch.fc, batch.start, batch.count)] = result.values
            else:
                err_key = f"fc{int(batch.fc)}:{batch.start}:{batch.count}"
                errors[err_key] = result.error or f"error_code={result.error_code}"

        latency_ms = max(0.0, (self._clock() - start_mono) * 1000.0)
        error_count = len(errors)

        diag = PollDiagnosticRow(
            ts=ts,
            tier="slow",
            ok=error_count == 0,
            poll_latency_ms=latency_ms,
            batches_count=len(self._slow_batches),
            recovered_retries=recovered_total,
            error_count=error_count,
            errors=errors,
        )
        self.last_slow_diagnostic = diag
        self.slow_cycles_completed += 1
        self._cycle_buffer.append(_CycleBufferEntry(telemetry=None, diagnostic=diag))

        if error_count > 0:
            # Never emit spurious config diffs from incomplete slow reads.
            return None

        assembled = reassemble_raw_blocks(self._slow_batches, raw_results, self._slow_block_defs)
        decision = self._snapshot_tracker.evaluate(
            ts, assembled, audit_interval_s=self._cfg.slow_audit_interval_s
        )
        if not decision.should_persist or decision.reason is None:
            return None

        snapshot = ConfigSnapshotRow(
            ts=ts,
            fingerprint=decision.fingerprint,
            reason=decision.reason,
            blocks=assembled,
            diff=decision.diff,
            poll_latency_ms=latency_ms,
            recovered_retries=recovered_total,
        )
        self._snapshot_buffer.append(snapshot)
        self.last_snapshot = snapshot
        return snapshot

    def flush(self, *, force: bool = False) -> bool:
        """Persist buffered telemetry, diagnostics, and snapshots to `repository`."""
        if self._repository is None:
            self._cycle_buffer.clear()
            self._snapshot_buffer.clear()
            return True

        if not self._cycle_buffer and not self._snapshot_buffer:
            return True

        now_mono = self._clock()
        if not force and self._db_retry_after is not None and now_mono < self._db_retry_after:
            return False

        telemetry = [entry.telemetry for entry in self._cycle_buffer if entry.telemetry is not None]
        diagnostics = [entry.diagnostic for entry in self._cycle_buffer]
        snapshots = list(self._snapshot_buffer)

        try:
            self._repository.persist_batch(telemetry, diagnostics, snapshots)
        except StorageUnavailableError as exc:
            self._db_retry_after = now_mono + self._db_backoff_s
            logger.warning(
                "Database flush failed (%s); retaining %d cycle(s) and %d snapshot(s), "
                "retrying in %.1fs",
                exc,
                len(self._cycle_buffer),
                len(self._snapshot_buffer),
                self._db_backoff_s,
            )
            self._db_backoff_s = min(60.0, self._db_backoff_s * 2.0)
            return False

        self._cycle_buffer.clear()
        self._snapshot_buffer.clear()
        self._db_backoff_s = 5.0
        self._db_retry_after = None
        return True

    def run_once(self) -> TelemetryFastRow | None:
        """Execute startup (initial slow cycle), one fast cycle, and final flush."""
        if not self._started:
            self.startup()
        row = self.run_fast_cycle()
        self.flush(force=True)
        self._touch_heartbeat()
        return row

    def _install_signal_handlers(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return

        def _handle(signum: int, frame: object) -> None:
            logger.info("Received signal %d; finishing current cycle and shutting down.", signum)
            self._stop_requested = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(OSError, ValueError):
                signal.signal(sig, _handle)

    def run_forever(self) -> None:
        """Run the monotonic two-tier polling loop until stopped by SIGINT/SIGTERM."""
        self._install_signal_handlers()
        if not self._started:
            self.startup()
        self._touch_heartbeat()

        next_fast = self._clock()
        next_slow = self._clock() + self._cfg.slow_interval_s

        while not self._stop_requested:
            now_mono = self._clock()
            if now_mono >= next_fast:
                self.run_fast_cycle()
                next_fast = max(now_mono, next_fast) + self._cfg.fast_interval_s
                if now_mono >= next_slow:
                    self.run_slow_cycle()
                    next_slow = max(now_mono, next_slow) + self._cfg.slow_interval_s
                self.flush()
                if hasattr(self._transport, "advance_cycle"):
                    self._transport.advance_cycle()  # type: ignore[attr-defined]
                self._touch_heartbeat()
                continue

            sleep_s = min(0.5, max(0.01, next_fast - now_mono))
            self._sleep_fn(sleep_s)

        self.flush(force=True)
