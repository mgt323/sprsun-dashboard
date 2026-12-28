"""Quarantined Modbus write gate (sole `src/` module allowed FC05/FC06 write symbols).

Do not re-export from `sprsun_monitor.modbus.__init__`. Only `poller/` and `sprsun poll`
(live mode) may import `ControlledModbusClient`.
"""

from __future__ import annotations

from pymodbus import ModbusException

from sprsun_monitor.modbus.client import ReadOnlyModbusClient
from sprsun_monitor.modbus.control_protocol import (
    RawWriteAttempt,
    WriteExecutionResult,
    run_gated_write_sequence,
)
from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.registers.schema import RegisterDef


class ControlledModbusClient(ReadOnlyModbusClient):
    """Read-only Modbus TCP client extended with a single gated FC05/FC06 entrypoint.

    Shares one TCP socket and one monotonic `delay_ms` throttle across polling and control.
    Exposes no public raw write methods.
    """

    def _send_single_write(
        self,
        fc: FunctionCode,
        address: int,
        target_raw: bool | int,
    ) -> RawWriteAttempt:
        self._throttle()
        start = self._clock()
        try:
            if fc == FunctionCode.COILS:
                response = self._client.write_coil(
                    address=address,
                    value=bool(target_raw),
                    device_id=self.unit_id,
                )
            elif fc == FunctionCode.HOLDING_REGISTERS:
                response = self._client.write_register(
                    address=address,
                    value=int(target_raw),
                    device_id=self.unit_id,
                )
            else:
                return RawWriteAttempt(
                    ok=False,
                    transport_error=False,
                    error_message=f"Unsupported write function code: {fc}",
                    latency_ms=0.0,
                )
        except (ModbusException, OSError, TimeoutError) as exc:
            latency_ms = max(0.0, (self._clock() - start) * 1000.0)
            return RawWriteAttempt(
                ok=False,
                transport_error=True,
                error_message=f"{type(exc).__name__}: {exc}",
                latency_ms=latency_ms,
            )
        finally:
            self._last_request_at = self._clock()

        latency_ms = max(0.0, (self._clock() - start) * 1000.0)
        if response is None:
            return RawWriteAttempt(
                ok=False,
                transport_error=True,
                error_message="No response received",
                latency_ms=latency_ms,
            )
        if response.isError():
            exc_code = getattr(response, "exception_code", None)
            return RawWriteAttempt(
                ok=False,
                transport_error=False,
                error_code=int(exc_code) if exc_code is not None else None,
                error_message=str(response),
                latency_ms=latency_ms,
            )
        return RawWriteAttempt(ok=True, latency_ms=latency_ms)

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
        """Execute one validated, kill-switch-gated FC05/FC06 write with read-after-write."""
        return run_gated_write_sequence(
            reg,
            target_raw,
            expected_current_raw,
            dry_run=dry_run,
            control_enabled=control_enabled,
            post_write_settle_ms=post_write_settle_ms,
            delay_ms=self.delay_ms,
            read_fn=self.read_fc,
            write_fn=self._send_single_write,
            close_fn=self.close,
            connect_fn=self.connect,
            clock=self._clock,
            sleep_fn=self._sleep_fn,
        )
