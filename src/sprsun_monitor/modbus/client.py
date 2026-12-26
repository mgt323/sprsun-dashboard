"""Strictly read-only Modbus TCP / RTU-over-TCP client wrapper."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Protocol, Self, runtime_checkable

from pymodbus import FramerType, ModbusException
from pymodbus.client import ModbusTcpClient

from sprsun_monitor.modbus.types import FramerMode, FunctionCode, ReadResult


@runtime_checkable
class ReadOnlyTransport(Protocol):
    """Narrow read-only Modbus transport interface (FC01-FC04 only)."""

    def connect(self) -> bool: ...

    def close(self) -> None: ...

    def __enter__(self) -> Self: ...

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None: ...

    def read_coils(self, address: int, count: int) -> ReadResult: ...

    def read_discrete_inputs(self, address: int, count: int) -> ReadResult: ...

    def read_holding_registers(self, address: int, count: int) -> ReadResult: ...

    def read_input_registers(self, address: int, count: int) -> ReadResult: ...

    def read_fc(self, fc: FunctionCode, address: int, count: int) -> ReadResult: ...


class ReadOnlyModbusClient:
    """Read-only pymodbus TCP client exposing strictly FC01-FC04 operations.

    No write methods are exposed or invoked anywhere in this class.
    """

    def __init__(
        self,
        host: str,
        port: int = 502,
        unit_id: int = 1,
        framer: FramerMode = FramerMode.TCP,
        timeout_ms: int = 1000,
        delay_ms: int = 200,
        *,
        client_factory: Callable[..., ModbusTcpClient] = ModbusTcpClient,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.host = host
        self.port = port
        self.unit_id = unit_id
        self.framer = framer
        self.timeout_ms = timeout_ms
        self.delay_ms = delay_ms
        self._clock = clock
        self._sleep_fn = sleep_fn
        self._last_request_at: float | None = None

        pymodbus_framer = FramerType.RTU if framer == FramerMode.RTU_OVER_TCP else FramerType.SOCKET
        self._client = client_factory(
            host=host,
            port=port,
            framer=pymodbus_framer,
            timeout=timeout_ms / 1000.0,
            retries=0,
        )

    def connect(self) -> bool:
        return bool(self._client.connect())

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Self:
        self.connect()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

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

    def _execute_read(self, fc: FunctionCode, address: int, count: int) -> ReadResult:
        if count < 1:
            raise ValueError(f"count must be >= 1, got {count}")

        self._throttle()
        start = self._clock()
        try:
            if fc == FunctionCode.COILS:
                response = self._client.read_coils(
                    address=address,
                    count=count,
                    device_id=self.unit_id,
                )
            elif fc == FunctionCode.DISCRETE_INPUTS:
                response = self._client.read_discrete_inputs(
                    address=address,
                    count=count,
                    device_id=self.unit_id,
                )
            elif fc == FunctionCode.HOLDING_REGISTERS:
                response = self._client.read_holding_registers(
                    address=address,
                    count=count,
                    device_id=self.unit_id,
                )
            elif fc == FunctionCode.INPUT_REGISTERS:
                response = self._client.read_input_registers(
                    address=address,
                    count=count,
                    device_id=self.unit_id,
                )
            else:
                raise ValueError(f"Unsupported read-only function code: {fc}")
        except (ModbusException, OSError, TimeoutError) as exc:
            latency_ms = max(0.0, (self._clock() - start) * 1000.0)
            return ReadResult(
                fc=fc,
                address=address,
                count=count,
                latency_ms=latency_ms,
                error=f"{type(exc).__name__}: {exc}",
            )

        latency_ms = max(0.0, (self._clock() - start) * 1000.0)
        if response is None:
            return ReadResult(
                fc=fc,
                address=address,
                count=count,
                latency_ms=latency_ms,
                error="No response received",
            )

        if response.isError():
            exc_code = getattr(response, "exception_code", None)
            return ReadResult(
                fc=fc,
                address=address,
                count=count,
                latency_ms=latency_ms,
                error_code=int(exc_code) if exc_code is not None else None,
                error=str(response),
            )

        if fc in (FunctionCode.COILS, FunctionCode.DISCRETE_INPUTS):
            # pymodbus pads bits to a multiple of 8; strictly slice to requested count.
            bits = [bool(b) for b in list(response.bits)[:count]]
            return ReadResult(
                fc=fc,
                address=address,
                count=count,
                values=bits,
                latency_ms=latency_ms,
            )

        regs = [int(r) for r in list(response.registers)[:count]]
        return ReadResult(
            fc=fc,
            address=address,
            count=count,
            values=regs,
            latency_ms=latency_ms,
        )

    def read_coils(self, address: int, count: int) -> ReadResult:
        return self._execute_read(FunctionCode.COILS, address, count)

    def read_discrete_inputs(self, address: int, count: int) -> ReadResult:
        return self._execute_read(FunctionCode.DISCRETE_INPUTS, address, count)

    def read_holding_registers(self, address: int, count: int) -> ReadResult:
        return self._execute_read(FunctionCode.HOLDING_REGISTERS, address, count)

    def read_input_registers(self, address: int, count: int) -> ReadResult:
        return self._execute_read(FunctionCode.INPUT_REGISTERS, address, count)

    def read_fc(self, fc: FunctionCode, address: int, count: int) -> ReadResult:
        return self._execute_read(fc, address, count)
