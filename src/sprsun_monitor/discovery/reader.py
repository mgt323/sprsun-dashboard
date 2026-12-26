"""Batch planner and decoded reader driven by canonical `registers.yaml`."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime

from pydantic import BaseModel, Field

from sprsun_monitor.modbus.client import ReadOnlyTransport
from sprsun_monitor.modbus.types import FunctionCode, ModbusExceptionCode, ReadResult
from sprsun_monitor.registers.codec import DecodedValue, decode_register
from sprsun_monitor.registers.schema import RegisterDef


class RegisterBatch(BaseModel):
    """Compact group of registers sharing the same function code."""

    fc: FunctionCode
    start: int
    count: int
    registers: list[RegisterDef]


class ReadReport(BaseModel):
    """Snapshot of decoded values, planned batches, and errors from one read pass."""

    timestamp: datetime
    readings: list[DecodedValue] = Field(default_factory=list)
    errors: dict[str, str] = Field(default_factory=dict)
    batches_planned: list[tuple[FunctionCode, int, int]] = Field(default_factory=list)
    recovered_retries: int = 0


def plan_contiguous_batches(
    registers: Sequence[RegisterDef],
    max_block_size: int = 36,
    *,
    max_gap: int = 6,
) -> list[RegisterBatch]:
    """Group registers per FC into compact blocks, optionally bridging small gaps.

    - ``max_gap=0`` groups only strictly contiguous registers.
    - ``max_gap=6`` (default) merges small known-valid gaps (e.g., Carel FC03 188..217,
      325..335, FC02 6..10) into minimal requests without bridging large unused holes.
    """
    if not registers:
        return []
    ordered = sorted(registers, key=lambda r: (int(r.fc), r.address))
    batches: list[RegisterBatch] = []
    cur_fc = ordered[0].fc
    cur_start = ordered[0].address
    cur_end = cur_start + ordered[0].register_count
    cur_regs: list[RegisterDef] = [ordered[0]]

    for reg in ordered[1:]:
        reg_end = reg.address + reg.register_count
        gap = reg.address - cur_end
        can_extend = (
            reg.fc == cur_fc and 0 <= gap <= max_gap and (reg_end - cur_start) <= max_block_size
        )
        if can_extend:
            cur_regs.append(reg)
            cur_end = reg_end
        else:
            batches.append(
                RegisterBatch(
                    fc=cur_fc,
                    start=cur_start,
                    count=cur_end - cur_start,
                    registers=cur_regs,
                )
            )
            cur_fc = reg.fc
            cur_start = reg.address
            cur_end = reg_end
            cur_regs = [reg]

    batches.append(
        RegisterBatch(
            fc=cur_fc,
            start=cur_start,
            count=cur_end - cur_start,
            registers=cur_regs,
        )
    )
    return batches


def read_with_retry(
    transport: ReadOnlyTransport,
    fc: FunctionCode,
    address: int,
    count: int,
    *,
    retries: int = 1,
    backoff_ms: int = 300,
    reconnect_on_error: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[ReadResult, int]:
    """Execute a read-only Modbus request with bounded retry and optional reconnect."""
    attempts = 0
    transient_failures = 0
    while True:
        attempts += 1
        result = transport.read_fc(fc, address, count)
        if result.ok or result.error_code in (
            ModbusExceptionCode.ILLEGAL_FUNCTION,
            ModbusExceptionCode.ILLEGAL_DATA_ADDRESS,
            ModbusExceptionCode.ILLEGAL_DATA_VALUE,
        ):
            recovered = 1 if (result.ok and transient_failures > 0) else 0
            return result, recovered
        transient_failures += 1
        if attempts > retries:
            return result, 0
        if reconnect_on_error:
            with contextlib.suppress(Exception):
                transport.close()
            with contextlib.suppress(Exception):
                transport.connect()
        if backoff_ms > 0:
            sleep_fn(backoff_ms / 1000.0)


class RegisterReader:
    """Reads and decodes a set of `RegisterDef` entries with retry and gap fallback."""

    def __init__(
        self,
        transport: ReadOnlyTransport,
        *,
        max_block_size: int = 36,
        max_gap: int = 6,
        retries: int = 1,
        backoff_ms: int = 300,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._transport = transport
        self.max_block_size = max_block_size
        self.max_gap = max_gap
        self.retries = retries
        self.backoff_ms = backoff_ms
        self._sleep_fn = sleep_fn

    def _read_with_retry(
        self, fc: FunctionCode, address: int, count: int
    ) -> tuple[ReadResult, int]:
        return read_with_retry(
            self._transport,
            fc,
            address,
            count,
            retries=self.retries,
            backoff_ms=self.backoff_ms,
            reconnect_on_error=False,
            sleep_fn=self._sleep_fn,
        )

    def _read_single_registers(
        self,
        registers: Sequence[RegisterDef],
        report: ReadReport,
    ) -> None:
        for reg in registers:
            single, recovered = self._read_with_retry(reg.fc, reg.address, reg.register_count)
            report.recovered_retries += recovered
            if single.ok and single.values is not None:
                report.readings.append(decode_register(reg, single.values))
            else:
                report.errors[reg.key] = single.error or f"error_code={single.error_code}"

    def read(self, registers: Sequence[RegisterDef]) -> ReadReport:
        report = ReadReport(timestamp=datetime.now(UTC))
        batches = plan_contiguous_batches(
            registers,
            max_block_size=self.max_block_size,
            max_gap=self.max_gap,
        )
        report.batches_planned = [(b.fc, b.start, b.count) for b in batches]

        for batch in batches:
            result, recovered = self._read_with_retry(batch.fc, batch.start, batch.count)
            report.recovered_retries += recovered
            if result.ok and result.values is not None:
                for reg in batch.registers:
                    rel = reg.address - batch.start
                    raw_slice = result.values[rel : rel + reg.register_count]
                    report.readings.append(decode_register(reg, raw_slice))
                continue

            if (
                result.error_code == ModbusExceptionCode.ILLEGAL_DATA_ADDRESS
                and len(batch.registers) > 1
            ):
                # First fall back to strictly contiguous sub-batches (no bridged gaps).
                strict_batches = plan_contiguous_batches(
                    batch.registers,
                    max_block_size=self.max_block_size,
                    max_gap=0,
                )
                if len(strict_batches) > 1:
                    for sub in strict_batches:
                        sub_res, sub_rec = self._read_with_retry(sub.fc, sub.start, sub.count)
                        report.recovered_retries += sub_rec
                        if sub_res.ok and sub_res.values is not None:
                            for reg in sub.registers:
                                rel = reg.address - sub.start
                                raw_slice = sub_res.values[rel : rel + reg.register_count]
                                report.readings.append(decode_register(reg, raw_slice))
                        elif (
                            sub_res.error_code == ModbusExceptionCode.ILLEGAL_DATA_ADDRESS
                            and len(sub.registers) > 1
                        ):
                            self._read_single_registers(sub.registers, report)
                        else:
                            err_msg = sub_res.error or f"error_code={sub_res.error_code}"
                            for reg in sub.registers:
                                report.errors[reg.key] = err_msg
                else:
                    self._read_single_registers(batch.registers, report)
                continue

            err_msg = result.error or f"error_code={result.error_code}"
            for reg in batch.registers:
                report.errors[reg.key] = err_msg

        return report
