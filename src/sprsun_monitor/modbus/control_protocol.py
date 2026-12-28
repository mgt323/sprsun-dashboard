"""Zero-write control protocol, shared 8-step state machine, and offline mock.

Contains zero pymodbus write symbols so CLI `--mock` flows and offline tests never
import `sprsun_monitor.modbus.write_gate`.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel

from sprsun_monitor.modbus.client import ReadOnlyTransport
from sprsun_monitor.modbus.replay import MockFW2325Transport
from sprsun_monitor.modbus.types import FunctionCode, ReadResult
from sprsun_monitor.registers.codec import raw_values_equal
from sprsun_monitor.registers.schema import RegisterDef

WriteOutcomeStatus = Literal[
    "succeeded",
    "dry_run_ok",
    "skipped_noop",
    "rejected_disabled",
    "failed_stale_state",
    "failed_validation",
    "failed_modbus",
    "failed_verify_mismatch",
    "failed_ambiguous",
]


class WriteExecutionResult(BaseModel):
    """Structured outcome returned by `execute_gated_write`."""

    status: WriteOutcomeStatus
    pre_read_raw: bool | int | None = None
    post_read_raw: bool | int | None = None
    error_code: int | None = None
    error_message: str | None = None
    write_latency_ms: float | None = None
    verify_latency_ms: float | None = None


class RawWriteAttempt(BaseModel):
    """Result of one single-shot FC05/FC06 PDU attempt (never retried)."""

    ok: bool
    transport_error: bool = False
    error_code: int | None = None
    error_message: str | None = None
    latency_ms: float = 0.0


@runtime_checkable
class ControlledWriteTransport(ReadOnlyTransport, Protocol):
    """Transport extending `ReadOnlyTransport` with the single gated write entrypoint."""

    def execute_gated_write(
        self,
        reg: RegisterDef,
        target_raw: bool | int,
        expected_current_raw: bool | int,
        *,
        dry_run: bool,
        control_enabled: bool,
        post_write_settle_ms: int,
    ) -> WriteExecutionResult: ...


def _is_valid_wire_value(fc: FunctionCode, value: object) -> bool:
    if fc == FunctionCode.COILS:
        return isinstance(value, bool)
    if fc == FunctionCode.HOLDING_REGISTERS:
        return isinstance(value, int) and not isinstance(value, bool) and (0 <= value <= 65535)
    return False


def _extract_single_raw(fc: FunctionCode, result: ReadResult) -> bool | int:
    assert result.values is not None and len(result.values) >= 1
    raw = result.values[0]
    if fc == FunctionCode.COILS:
        return bool(raw)
    return int(raw) & 0xFFFF


def _read_with_single_reconnect_retry(
    fc: FunctionCode,
    address: int,
    *,
    delay_ms: int,
    read_fn: Callable[[FunctionCode, int, int], ReadResult],
    close_fn: Callable[[], None],
    connect_fn: Callable[[], bool],
    sleep_fn: Callable[[float], None],
) -> tuple[ReadResult | None, str | None]:
    result = read_fn(fc, address, 1)
    if result.ok and result.values is not None and len(result.values) >= 1:
        return result, None

    close_fn()
    if delay_ms > 0:
        sleep_fn(delay_ms / 1000.0)
    if not connect_fn():
        return None, result.error or "Reconnect failed before read retry"

    retry = read_fn(fc, address, 1)
    if retry.ok and retry.values is not None and len(retry.values) >= 1:
        return retry, None
    return retry, retry.error or f"Read failed (error_code={retry.error_code})"


def run_gated_write_sequence(
    reg: RegisterDef,
    target_raw: bool | int,
    expected_current_raw: bool | int,
    *,
    dry_run: bool,
    control_enabled: bool,
    post_write_settle_ms: int,
    delay_ms: int,
    read_fn: Callable[[FunctionCode, int, int], ReadResult],
    write_fn: Callable[[FunctionCode, int, bool | int], RawWriteAttempt],
    close_fn: Callable[[], None],
    connect_fn: Callable[[], bool],
    clock: Callable[[], float],
    sleep_fn: Callable[[float], None],
) -> WriteExecutionResult:
    """Execute the canonical 8-step gated FC05/FC06 sequence with zero blind write retries."""
    # Step 1: Structural validation
    if not reg.is_writable or reg.register_count != 1:
        return WriteExecutionResult(
            status="failed_validation",
            error_message=f"Register {reg.key!r} is not writable or multi-register",
        )
    if not _is_valid_wire_value(reg.fc, target_raw):
        return WriteExecutionResult(
            status="failed_validation",
            error_message=(
                f"Invalid target_raw wire type/value for FC{int(reg.fc):02d}: {target_raw!r}"
            ),
        )
    if not _is_valid_wire_value(reg.fc, expected_current_raw):
        return WriteExecutionResult(
            status="failed_validation",
            error_message=(
                f"Invalid expected_current_raw wire type/value for FC{int(reg.fc):02d}: "
                f"{expected_current_raw!r}"
            ),
        )

    # Step 2: Kill-switch check
    if not dry_run and not control_enabled:
        return WriteExecutionResult(
            status="rejected_disabled",
            error_message="Control writes are disabled (SPRSUN_CONTROL_ENABLED=false)",
        )

    # Step 3: Live pre-read (with single reconnect + read-only retry)
    pre_res, pre_err = _read_with_single_reconnect_retry(
        reg.fc,
        reg.address,
        delay_ms=delay_ms,
        read_fn=read_fn,
        close_fn=close_fn,
        connect_fn=connect_fn,
        sleep_fn=sleep_fn,
    )
    if pre_res is None or pre_err is not None or not pre_res.ok or not pre_res.values:
        return WriteExecutionResult(
            status="failed_modbus",
            error_code=pre_res.error_code if pre_res is not None else None,
            error_message=pre_err or "Pre-read failed",
        )
    pre_read_raw = _extract_single_raw(reg.fc, pre_res)

    # Step 4: No-op suppression (protects Carel EEPROM)
    if raw_values_equal(pre_read_raw, target_raw):
        return WriteExecutionResult(
            status="skipped_noop",
            pre_read_raw=pre_read_raw,
        )

    # Step 5: End-to-end live CAS
    if not raw_values_equal(pre_read_raw, expected_current_raw):
        return WriteExecutionResult(
            status="failed_stale_state",
            pre_read_raw=pre_read_raw,
            error_message=(
                f"Live value {pre_read_raw!r} differs from expected {expected_current_raw!r}"
            ),
        )

    # Step 6: Dry-run stop (zero write PDUs emitted)
    if dry_run:
        return WriteExecutionResult(
            status="dry_run_ok",
            pre_read_raw=pre_read_raw,
        )

    # Step 7: Single-shot FC05/FC06 PDU (zero blind retries)
    attempt = write_fn(reg.fc, reg.address, target_raw)
    if not attempt.ok:
        if not attempt.transport_error:
            return WriteExecutionResult(
                status="failed_modbus",
                pre_read_raw=pre_read_raw,
                error_code=attempt.error_code,
                error_message=attempt.error_message or "Controller returned Modbus error",
                write_latency_ms=attempt.latency_ms,
            )

        # Ambiguous transport error/timeout: never retry the write PDU; run one read probe.
        close_fn()
        wait_ms = max(delay_ms, post_write_settle_ms)
        if wait_ms > 0:
            sleep_fn(wait_ms / 1000.0)
        probe_raw: bool | int | None = None
        if connect_fn():
            probe = read_fn(reg.fc, reg.address, 1)
            if probe.ok and probe.values:
                probe_raw = _extract_single_raw(reg.fc, probe)
        return WriteExecutionResult(
            status="failed_ambiguous",
            pre_read_raw=pre_read_raw,
            post_read_raw=probe_raw,
            error_code=attempt.error_code,
            error_message=attempt.error_message or "Write transport timeout/ambiguity",
            write_latency_ms=attempt.latency_ms,
        )

    # Step 8: Read-after-write verification (wait post_write_settle_ms after write completion)
    if post_write_settle_ms > 0:
        sleep_fn(post_write_settle_ms / 1000.0)

    verify_start = clock()
    post_res, post_err = _read_with_single_reconnect_retry(
        reg.fc,
        reg.address,
        delay_ms=delay_ms,
        read_fn=read_fn,
        close_fn=close_fn,
        connect_fn=connect_fn,
        sleep_fn=sleep_fn,
    )
    verify_latency_ms = max(0.0, (clock() - verify_start) * 1000.0)

    if post_res is None or post_err is not None or not post_res.ok or not post_res.values:
        return WriteExecutionResult(
            status="failed_ambiguous",
            pre_read_raw=pre_read_raw,
            error_code=post_res.error_code if post_res is not None else None,
            error_message=post_err or "Read-after-write verification failed",
            write_latency_ms=attempt.latency_ms,
            verify_latency_ms=verify_latency_ms,
        )

    post_read_raw = _extract_single_raw(reg.fc, post_res)
    if not raw_values_equal(post_read_raw, target_raw):
        return WriteExecutionResult(
            status="failed_verify_mismatch",
            pre_read_raw=pre_read_raw,
            post_read_raw=post_read_raw,
            error_message=(
                f"Read-after-write mismatch: expected {target_raw!r}, read {post_read_raw!r}"
            ),
            write_latency_ms=attempt.latency_ms,
            verify_latency_ms=verify_latency_ms,
        )

    return WriteExecutionResult(
        status="succeeded",
        pre_read_raw=pre_read_raw,
        post_read_raw=post_read_raw,
        write_latency_ms=attempt.latency_ms,
        verify_latency_ms=verify_latency_ms,
    )


class MockWritableFW2325Transport(MockFW2325Transport):
    """Offline FW 2325 simulator implementing `ControlledWriteTransport` with fault injection."""

    def __init__(
        self,
        *,
        delay_ms: int = 0,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__()
        # Override only on this subclass so MockFW2325Transport stays untouched for Phase 2 tests.
        self._holding[0] = 1  # work_mode = Heating
        self._holding[1] = 285  # heating_setpoint = 28.5 C (inside 15.0..45.0 C)
        self._coils[40] = True  # unit_power_on = ON

        self.delay_ms = delay_ms
        self._clock = clock
        self._sleep_fn = sleep_fn
        self._last_request_at: float | None = None

        # Fault-injection hooks for offline tests
        self.fail_pre_read = False
        self.fail_pre_read_once = False
        self.fail_connect = False
        self.fail_write_timeout = False
        self.fail_write_timeout_applies = False
        self.fail_write_exception_code: int | None = None
        self.clamp_value: bool | int | None = None
        self.drift_before_write: bool | int | None = None
        self.fail_post_read = False
        self.fail_post_read_once = False

        # Observability for unit tests
        self.write_calls: list[tuple[FunctionCode, int, bool | int]] = []
        self.connect_calls = 0
        self.close_calls = 0

        self._in_post_phase = False

    def connect(self) -> bool:
        self.connect_calls += 1
        if self.fail_connect:
            self.connected = False
            return False
        self.connected = True
        return True

    def close(self) -> None:
        self.close_calls += 1
        self.connected = False

    def _throttle(self) -> None:
        if self.delay_ms <= 0:
            self._last_request_at = self._clock()
            return
        now = self._clock()
        if self._last_request_at is not None:
            min_interval = self.delay_ms / 1000.0
            elapsed = now - self._last_request_at
            if elapsed < min_interval:
                self._sleep_fn(min_interval - elapsed)
                now = self._clock()
        self._last_request_at = now

    def _apply_store_value(self, fc: FunctionCode, address: int, value: bool | int) -> None:
        if fc == FunctionCode.COILS:
            self._coils[address] = bool(value)
        elif fc == FunctionCode.HOLDING_REGISTERS:
            self._holding[address] = int(value) & 0xFFFF

    def _mock_read(self, fc: FunctionCode, address: int, count: int) -> ReadResult:
        self._throttle()
        if not self._in_post_phase:
            if self.fail_pre_read:
                return ReadResult(
                    fc=fc, address=address, count=count, latency_ms=1.0, error="Simulated pre error"
                )
            if self.fail_pre_read_once:
                self.fail_pre_read_once = False
                return ReadResult(
                    fc=fc,
                    address=address,
                    count=count,
                    latency_ms=1.0,
                    error="Simulated transient pre error",
                )
            if self.drift_before_write is not None:
                drift = self.drift_before_write
                self.drift_before_write = None
                self._apply_store_value(fc, address, drift)
        else:
            if self.fail_post_read:
                return ReadResult(
                    fc=fc,
                    address=address,
                    count=count,
                    latency_ms=1.0,
                    error="Simulated post error",
                )
            if self.fail_post_read_once:
                self.fail_post_read_once = False
                return ReadResult(
                    fc=fc,
                    address=address,
                    count=count,
                    latency_ms=1.0,
                    error="Simulated transient post error",
                )
        return self.read_fc(fc, address, count)

    def _mock_write(
        self,
        fc: FunctionCode,
        address: int,
        target_raw: bool | int,
    ) -> RawWriteAttempt:
        self._throttle()
        start = self._clock()
        self.write_calls.append((fc, address, target_raw))
        self._in_post_phase = True
        try:
            if self.fail_write_timeout:
                if self.fail_write_timeout_applies:
                    self._apply_store_value(fc, address, target_raw)
                return RawWriteAttempt(
                    ok=False,
                    transport_error=True,
                    error_message="Simulated write timeout",
                    latency_ms=max(0.0, (self._clock() - start) * 1000.0),
                )
            if self.fail_write_exception_code is not None:
                return RawWriteAttempt(
                    ok=False,
                    transport_error=False,
                    error_code=self.fail_write_exception_code,
                    error_message=f"Simulated exception {self.fail_write_exception_code}",
                    latency_ms=max(0.0, (self._clock() - start) * 1000.0),
                )
            stored = self.clamp_value if self.clamp_value is not None else target_raw
            self._apply_store_value(fc, address, stored)
            return RawWriteAttempt(
                ok=True,
                latency_ms=max(0.0, (self._clock() - start) * 1000.0),
            )
        finally:
            self._last_request_at = self._clock()

    def execute_gated_write(
        self,
        reg: RegisterDef,
        target_raw: bool | int,
        expected_current_raw: bool | int,
        *,
        dry_run: bool,
        control_enabled: bool,
        post_write_settle_ms: int,
    ) -> WriteExecutionResult:
        self._in_post_phase = False
        try:
            return run_gated_write_sequence(
                reg,
                target_raw,
                expected_current_raw,
                dry_run=dry_run,
                control_enabled=control_enabled,
                post_write_settle_ms=post_write_settle_ms,
                delay_ms=self.delay_ms,
                read_fn=self._mock_read,
                write_fn=self._mock_write,
                close_fn=self.close,
                connect_fn=self.connect,
                clock=self._clock,
                sleep_fn=self._sleep_fn,
            )
        finally:
            self._in_post_phase = False
