"""Core Modbus enums and result types (strictly read-only FC01-FC04)."""

from __future__ import annotations

from enum import IntEnum, StrEnum

from pydantic import BaseModel


class FunctionCode(IntEnum):
    """Supported read-only Modbus function codes."""

    COILS = 1
    DISCRETE_INPUTS = 2
    HOLDING_REGISTERS = 3
    INPUT_REGISTERS = 4


class FramerMode(StrEnum):
    """Wire framing mode for Elfin-EW11 communication."""

    TCP = "tcp"
    RTU_OVER_TCP = "rtu-over-tcp"


class ModbusExceptionCode(IntEnum):
    """Standard Modbus exception codes relevant to safe Carel scanning."""

    ILLEGAL_FUNCTION = 1
    ILLEGAL_DATA_ADDRESS = 2
    ILLEGAL_DATA_VALUE = 3
    SLAVE_DEVICE_FAILURE = 4
    SLAVE_DEVICE_BUSY = 6


class ReadResult(BaseModel):
    """Result of a single read-only Modbus transaction."""

    fc: FunctionCode
    address: int
    count: int
    values: list[int] | list[bool] | None = None
    latency_ms: float = 0.0
    error_code: int | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        """Return True when values were read without error."""
        return self.values is not None and self.error is None and self.error_code is None
