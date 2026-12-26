"""Batch planner and decoded reader driven by canonical `registers.yaml`."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from pydantic import BaseModel, Field

from sprsun_monitor.modbus.client import ReadOnlyTransport
from sprsun_monitor.modbus.types import FunctionCode, ModbusExceptionCode
from sprsun_monitor.registers.codec import DecodedValue, decode_register
from sprsun_monitor.registers.schema import RegisterDef


class RegisterBatch(BaseModel):
    """Strictly contiguous group of registers sharing the same function code."""

    fc: FunctionCode
    start: int
    count: int
    registers: list[RegisterDef]


class ReadReport(BaseModel):
    """Snapshot of decoded values and any per-register errors from one read pass."""

    timestamp: datetime
    readings: list[DecodedValue] = Field(default_factory=list)
    errors: dict[str, str] = Field(default_factory=dict)


def plan_contiguous_batches(
    registers: Sequence[RegisterDef],
    max_block_size: int = 10,
) -> list[RegisterBatch]:
    """Group strictly contiguous registers per FC without bridging unmapped gaps."""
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
        can_extend = (
            reg.fc == cur_fc and reg.address == cur_end and (reg_end - cur_start) <= max_block_size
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


class RegisterReader:
    """Reads and decodes a set of `RegisterDef` entries with per-register fallback."""

    def __init__(self, transport: ReadOnlyTransport, *, max_block_size: int = 10) -> None:
        self._transport = transport
        self.max_block_size = max_block_size

    def read(self, registers: Sequence[RegisterDef]) -> ReadReport:
        report = ReadReport(timestamp=datetime.now(UTC))
        batches = plan_contiguous_batches(registers, max_block_size=self.max_block_size)

        for batch in batches:
            result = self._transport.read_fc(batch.fc, batch.start, batch.count)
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
                for reg in batch.registers:
                    single = self._transport.read_fc(reg.fc, reg.address, reg.register_count)
                    if single.ok and single.values is not None:
                        report.readings.append(decode_register(reg, single.values))
                    else:
                        report.errors[reg.key] = single.error or f"error_code={single.error_code}"
                continue

            err_msg = result.error or f"error_code={result.error_code}"
            for reg in batch.registers:
                report.errors[reg.key] = err_msg

        return report
