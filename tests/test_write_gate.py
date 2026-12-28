"""Offline unit tests for control_protocol, MockWritableFW2325Transport, and write_gate."""

from __future__ import annotations

from typing import Any

from sprsun_monitor.modbus.control_protocol import (
    ControlledWriteTransport,
    MockWritableFW2325Transport,
)
from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.modbus.write_gate import ControlledModbusClient
from sprsun_monitor.registers.schema import RegisterMap


class _FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _FakeResp:
    def __init__(
        self,
        *,
        bits: list[bool] | None = None,
        registers: list[int] | None = None,
        error: bool = False,
        exception_code: int | None = None,
    ) -> None:
        self.bits = bits or []
        self.registers = registers or []
        self._error = error
        self.exception_code = exception_code

    def isError(self) -> bool:
        return self._error


class _StubPymodbusClient:
    def __init__(self, **_kwargs: Any) -> None:
        self.coils: dict[int, bool] = {40: True}
        self.holding: dict[int, int] = {1: 285}
        self.write_calls: list[tuple[str, int, bool | int, int]] = []
        self.fail_write_exc: Exception | None = None
        self.fail_write_none = False
        self.write_error_code: int | None = None
        self.write_timeout_applies = False
        self.fail_read_count = 0
        self.fail_connect = False

    def connect(self) -> bool:
        return not self.fail_connect

    def close(self) -> None:
        return None

    def read_coils(self, address: int, count: int, device_id: int) -> _FakeResp:
        if self.fail_read_count > 0:
            self.fail_read_count -= 1
            raise TimeoutError("read timeout")
        return _FakeResp(bits=[self.coils[address + i] for i in range(count)])

    def read_holding_registers(self, address: int, count: int, device_id: int) -> _FakeResp:
        if self.fail_read_count > 0:
            self.fail_read_count -= 1
            raise TimeoutError("read timeout")
        return _FakeResp(registers=[self.holding[address + i] for i in range(count)])

    def write_coil(self, address: int, value: bool, device_id: int) -> _FakeResp | None:
        self.write_calls.append(("coil", address, value, device_id))
        if self.fail_write_exc is not None:
            if self.write_timeout_applies:
                self.coils[address] = bool(value)
            raise self.fail_write_exc
        if self.fail_write_none:
            return None
        if self.write_error_code is not None:
            return _FakeResp(error=True, exception_code=self.write_error_code)
        self.coils[address] = bool(value)
        return _FakeResp(bits=[bool(value)])

    def write_register(self, address: int, value: int, device_id: int) -> _FakeResp | None:
        self.write_calls.append(("reg", address, value, device_id))
        if self.fail_write_exc is not None:
            if self.write_timeout_applies:
                self.holding[address] = int(value) & 0xFFFF
            raise self.fail_write_exc
        if self.fail_write_none:
            return None
        if self.write_error_code is not None:
            return _FakeResp(error=True, exception_code=self.write_error_code)
        self.holding[address] = int(value) & 0xFFFF
        return _FakeResp(registers=[int(value) & 0xFFFF])


def test_mock_writable_transport_implements_protocol_and_safety_paths(
    control_mock_register_map: RegisterMap,
) -> None:
    heat = control_mock_register_map.by_key("heating_setpoint")
    coil = control_mock_register_map.by_key("unit_power_on")
    unver = control_mock_register_map.by_key("cooling_setpoint")
    assert heat is not None and coil is not None and unver is not None

    clk = _FakeClock()
    tx = MockWritableFW2325Transport(delay_ms=200, clock=clk.clock, sleep_fn=clk.sleep)
    assert isinstance(tx, ControlledWriteTransport)

    # Validation: unallowlisted or bool/int wire mismatch
    assert (
        tx.execute_gated_write(
            unver, 250, 250, dry_run=False, control_enabled=True, post_write_settle_ms=250
        ).status
        == "failed_validation"
    )
    assert (
        tx.execute_gated_write(
            heat, True, 285, dry_run=False, control_enabled=True, post_write_settle_ms=250
        ).status
        == "failed_validation"
    )
    assert (
        tx.execute_gated_write(
            coil, 1, True, dry_run=False, control_enabled=True, post_write_settle_ms=250
        ).status
        == "failed_validation"
    )
    assert tx.write_calls == []

    # Kill-switch rejects live write with zero Modbus traffic
    assert (
        tx.execute_gated_write(
            heat, 290, 285, dry_run=False, control_enabled=False, post_write_settle_ms=250
        ).status
        == "rejected_disabled"
    )
    assert tx.write_calls == []

    # Dry run reads live value, emits zero write PDUs
    dry = tx.execute_gated_write(
        heat, 290, 285, dry_run=True, control_enabled=False, post_write_settle_ms=250
    )
    assert dry.status == "dry_run_ok"
    assert dry.pre_read_raw == 285
    assert tx.write_calls == []

    # No-op suppression emits zero write PDUs
    noop = tx.execute_gated_write(
        heat, 285, 285, dry_run=False, control_enabled=True, post_write_settle_ms=250
    )
    assert noop.status == "skipped_noop"
    assert noop.pre_read_raw == 285
    assert tx.write_calls == []

    # Stale state CAS emits zero write PDUs
    tx.drift_before_write = 300
    stale = tx.execute_gated_write(
        heat, 290, 285, dry_run=False, control_enabled=True, post_write_settle_ms=250
    )
    assert stale.status == "failed_stale_state"
    assert stale.pre_read_raw == 300
    assert tx.write_calls == []

    # Happy-path FC06 write + post-write settle wait
    tx.set_holding(1, 285)
    clk.sleeps.clear()
    ok = tx.execute_gated_write(
        heat, 290, 285, dry_run=False, control_enabled=True, post_write_settle_ms=250
    )
    assert ok.status == "succeeded"
    assert ok.pre_read_raw == 285
    assert ok.post_read_raw == 290
    assert len(tx.write_calls) == 1
    assert tx.write_calls[0] == (FunctionCode.HOLDING_REGISTERS, 1, 290)
    assert max(clk.sleeps) >= 0.25

    # Clamped value -> failed_verify_mismatch
    tx.clamp_value = 288
    mismatch = tx.execute_gated_write(
        heat, 295, 290, dry_run=False, control_enabled=True, post_write_settle_ms=100
    )
    assert mismatch.status == "failed_verify_mismatch"
    assert mismatch.post_read_raw == 288
    tx.clamp_value = None

    # Modbus exception code -> failed_modbus with zero blind retry
    tx.write_calls.clear()
    tx.fail_write_exception_code = 3
    exc_res = tx.execute_gated_write(
        heat, 295, 288, dry_run=False, control_enabled=True, post_write_settle_ms=100
    )
    assert exc_res.status == "failed_modbus"
    assert exc_res.error_code == 3
    assert len(tx.write_calls) == 1
    tx.fail_write_exception_code = None

    # Write timeout with silent apply -> zero blind retry + read probe captures applied value
    tx.write_calls.clear()
    tx.fail_write_timeout = True
    tx.fail_write_timeout_applies = True
    amb = tx.execute_gated_write(
        heat, 300, 288, dry_run=False, control_enabled=True, post_write_settle_ms=100
    )
    assert amb.status == "failed_ambiguous"
    assert amb.pre_read_raw == 288
    assert amb.post_read_raw == 300
    assert len(tx.write_calls) == 1
    tx.fail_write_timeout = False
    tx.fail_write_timeout_applies = False

    # Pre-read reconnect fail -> failed_modbus
    tx.fail_pre_read = True
    tx.fail_connect = True
    assert (
        tx.execute_gated_write(
            heat, 305, 300, dry_run=False, control_enabled=True, post_write_settle_ms=100
        ).status
        == "failed_modbus"
    )
    tx.fail_pre_read = False
    tx.fail_connect = False

    # Transient Step 8 post-read error recovers on single read-only retry
    tx.fail_post_read_once = True
    tx.write_calls.clear()
    rec = tx.execute_gated_write(
        coil, False, True, dry_run=False, control_enabled=True, post_write_settle_ms=100
    )
    assert rec.status == "succeeded"
    assert rec.pre_read_raw is True
    assert rec.post_read_raw is False
    assert len(tx.write_calls) == 1

    # Persistent Step 8 post-read error -> failed_ambiguous (never retries write)
    tx.fail_post_read = True
    tx.write_calls.clear()
    post_amb = tx.execute_gated_write(
        coil, True, False, dry_run=False, control_enabled=True, post_write_settle_ms=100
    )
    assert post_amb.status == "failed_ambiguous"
    assert len(tx.write_calls) == 1


def test_controlled_modbus_client_fc05_fc06_and_zero_blind_retries(
    control_mock_register_map: RegisterMap,
) -> None:
    heat = control_mock_register_map.by_key("heating_setpoint")
    coil = control_mock_register_map.by_key("unit_power_on")
    assert heat is not None and coil is not None

    stub = _StubPymodbusClient()
    clk = _FakeClock()
    client = ControlledModbusClient(
        host="127.0.0.1",
        unit_id=1,
        delay_ms=200,
        client_factory=lambda **_kw: stub,  # type: ignore[arg-type, return-value]
        clock=clk.clock,
        sleep_fn=clk.sleep,
    )

    # FC06 happy path
    r_reg = client.execute_gated_write(
        heat, 290, 285, dry_run=False, control_enabled=True, post_write_settle_ms=250
    )
    assert r_reg.status == "succeeded"
    assert r_reg.post_read_raw == 290
    assert stub.write_calls == [("reg", 1, 290, 1)]

    # FC05 happy path
    r_coil = client.execute_gated_write(
        coil, False, True, dry_run=False, control_enabled=True, post_write_settle_ms=250
    )
    assert r_coil.status == "succeeded"
    assert r_coil.post_read_raw is False
    assert stub.write_calls[-1] == ("coil", 40, False, 1)

    # None write response -> failed_ambiguous, single attempt
    stub.write_calls.clear()
    stub.fail_write_none = True
    r_none = client.execute_gated_write(
        coil, True, False, dry_run=False, control_enabled=True, post_write_settle_ms=100
    )
    assert r_none.status == "failed_ambiguous"
    assert r_none.post_read_raw is False
    assert len(stub.write_calls) == 1
    stub.fail_write_none = False

    # Write exception timeout with silent apply -> probe observes new value
    stub.write_calls.clear()
    stub.fail_write_exc = TimeoutError("socket timeout")
    stub.write_timeout_applies = True
    r_exc = client.execute_gated_write(
        coil, True, False, dry_run=False, control_enabled=True, post_write_settle_ms=100
    )
    assert r_exc.status == "failed_ambiguous"
    assert r_exc.post_read_raw is True
    assert len(stub.write_calls) == 1
