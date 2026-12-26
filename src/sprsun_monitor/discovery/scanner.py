"""Adaptive safe Modbus scanner for Carel controllers behind Elfin-EW11."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from typing import Literal

from pydantic import BaseModel, Field

from sprsun_monitor.config import ScanRange
from sprsun_monitor.modbus.client import ReadOnlyTransport
from sprsun_monitor.modbus.types import FunctionCode, ModbusExceptionCode, ReadResult


class ScanOptions(BaseModel):
    """Tuning parameters for safe chunked scanning with adaptive gap fallback."""

    block_size: int = Field(default=10, ge=1, le=125)
    min_split_size: int = Field(default=4, ge=1, le=64)
    fallback_mode: Literal["bisect", "single"] = "bisect"
    retries: int = Field(default=1, ge=0, le=5)
    backoff_ms: int = Field(default=500, ge=0, le=10000)
    stop_fc_on_illegal_function: bool = True


class ScanSummary(BaseModel):
    """Aggregated result of scanning one or more function-code ranges."""

    results_by_fc: dict[FunctionCode, dict[int, int | bool]] = Field(default_factory=dict)
    errors_by_fc: dict[FunctionCode, dict[int, int | str]] = Field(default_factory=dict)
    transient_errors_by_fc: dict[FunctionCode, int] = Field(default_factory=dict)
    recovered_by_fc: dict[FunctionCode, int] = Field(default_factory=dict)
    skipped_fcs: dict[FunctionCode, str] = Field(default_factory=dict)
    valid_blocks: list[tuple[FunctionCode, int, int]] = Field(default_factory=list)
    total_requests: int = 0
    duration_s: float = 0.0

    @property
    def total_recovered_retries(self) -> int:
        return sum(self.recovered_by_fc.values())

    @property
    def total_transient_errors(self) -> int:
        return sum(self.transient_errors_by_fc.values())

    def non_zero_by_fc(self) -> dict[FunctionCode, dict[int, int | bool]]:
        return {
            fc: {addr: val for addr, val in sorted(items.items()) if val not in (0, False)}
            for fc, items in self.results_by_fc.items()
        }


def compute_contiguous_blocks(
    results_by_fc: dict[FunctionCode, dict[int, int | bool]],
    max_block_size: int = 10,
) -> list[tuple[FunctionCode, int, int]]:
    """Collapse discovered valid addresses into contiguous `(fc, start, count)` blocks."""
    blocks: list[tuple[FunctionCode, int, int]] = []
    for fc, mapping in sorted(results_by_fc.items(), key=lambda kv: int(kv[0])):
        addrs = sorted(mapping.keys())
        if not addrs:
            continue
        start = addrs[0]
        count = 1
        for addr in addrs[1:]:
            if addr == start + count and count < max_block_size:
                count += 1
            else:
                blocks.append((fc, start, count))
                start = addr
                count = 1
        blocks.append((fc, start, count))
    return blocks


class AdaptiveSafeScanner:
    """Scans FC01-FC04 ranges cautiously, bisecting around IllegalDataAddress gaps."""

    def __init__(
        self,
        transport: ReadOnlyTransport,
        options: ScanOptions | None = None,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._transport = transport
        self.options = options or ScanOptions()
        self._sleep_fn = sleep_fn
        self._clock = clock

    def _read_with_retry(
        self, fc: FunctionCode, address: int, count: int
    ) -> tuple[ReadResult, int, int]:
        attempts = 0
        transient_failures = 0
        while True:
            attempts += 1
            result = self._transport.read_fc(fc, address, count)
            # Modbus protocol exceptions (0x01, 0x02, 0x03) are deterministic; do not retry them.
            if result.ok or result.error_code in (
                ModbusExceptionCode.ILLEGAL_FUNCTION,
                ModbusExceptionCode.ILLEGAL_DATA_ADDRESS,
                ModbusExceptionCode.ILLEGAL_DATA_VALUE,
            ):
                return result, attempts, transient_failures

            transient_failures += 1
            if attempts > self.options.retries:
                return result, attempts, transient_failures

            if self.options.backoff_ms > 0:
                self._sleep_fn(self.options.backoff_ms / 1000.0)

    def _probe_chunk(
        self,
        fc: FunctionCode,
        start: int,
        count: int,
        summary: ScanSummary,
        progress_cb: Callable[[FunctionCode, int, int], None] | None,
    ) -> bool:
        """Probe `[start, start+count)`. Returns False if the entire FC was skipped."""
        result, attempts, transient_failures = self._read_with_retry(fc, start, count)
        summary.total_requests += attempts
        if transient_failures > 0:
            summary.transient_errors_by_fc[fc] = (
                summary.transient_errors_by_fc.get(fc, 0) + transient_failures
            )
            if result.ok:
                summary.recovered_by_fc[fc] = summary.recovered_by_fc.get(fc, 0) + 1
        if progress_cb is not None:
            progress_cb(fc, start, count)

        if result.ok and result.values is not None:
            fc_store = summary.results_by_fc.setdefault(fc, {})
            for offset, val in enumerate(result.values[:count]):
                fc_store[start + offset] = val
            return True

        if (
            result.error_code == ModbusExceptionCode.ILLEGAL_FUNCTION
            and self.options.stop_fc_on_illegal_function
        ):
            summary.skipped_fcs[fc] = result.error or "IllegalFunction (0x01)"
            return False

        is_gap_error = result.error_code in (
            ModbusExceptionCode.ILLEGAL_DATA_ADDRESS,
            ModbusExceptionCode.ILLEGAL_DATA_VALUE,
        )
        if is_gap_error and count > 1:
            if self.options.fallback_mode == "bisect" and count > self.options.min_split_size:
                mid = count // 2
                if not self._probe_chunk(fc, start, mid, summary, progress_cb):
                    return False
                return self._probe_chunk(fc, start + mid, count - mid, summary, progress_cb)
            for offset in range(count):
                if not self._probe_chunk(fc, start + offset, 1, summary, progress_cb):
                    return False
            return True

        fc_errors = summary.errors_by_fc.setdefault(fc, {})
        if count == 1:
            fc_errors[start] = (
                result.error_code if result.error_code is not None else (result.error or "error")
            )
        else:
            for offset in range(count):
                fc_errors[start + offset] = (
                    result.error_code
                    if result.error_code is not None
                    else (result.error or "error")
                )
        return True

    def scan(
        self,
        ranges: Sequence[ScanRange],
        *,
        progress_cb: Callable[[FunctionCode, int, int], None] | None = None,
    ) -> ScanSummary:
        """Scan all supplied ranges and return discovered values, errors, and valid blocks."""
        started = self._clock()
        summary = ScanSummary()
        for scan_range in ranges:
            fc = scan_range.fc
            if fc in summary.skipped_fcs:
                continue
            summary.results_by_fc.setdefault(fc, {})
            summary.errors_by_fc.setdefault(fc, {})
            addr = scan_range.start
            while addr <= scan_range.end:
                count = min(self.options.block_size, scan_range.end - addr + 1)
                keep_going = self._probe_chunk(fc, addr, count, summary, progress_cb)
                if not keep_going:
                    break
                addr += count

        summary.valid_blocks = compute_contiguous_blocks(
            summary.results_by_fc,
            max_block_size=self.options.block_size,
        )
        summary.duration_s = max(0.0, self._clock() - started)
        return summary
