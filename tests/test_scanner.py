"""Tests for ReadOnlyModbusClient hygiene and AdaptiveSafeScanner gap handling."""

from __future__ import annotations

from dataclasses import dataclass

from sprsun_monitor.config import ScanRange
from sprsun_monitor.discovery.scanner import AdaptiveSafeScanner, ScanOptions
from sprsun_monitor.modbus.client import ReadOnlyModbusClient
from sprsun_monitor.modbus.replay import MockCarelTransport
from sprsun_monitor.modbus.types import FunctionCode, ModbusExceptionCode


@dataclass
class _FakeBitResponse:
    bits: list[bool]

    def isError(self) -> bool:  # noqa: N802
        return False


@dataclass
class _FakeExceptionResponse:
    function_code: int
    exception_code: int

    def isError(self) -> bool:  # noqa: N802
        return True


class _FakePymodbusClient:
    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.calls: list[tuple[str, int, int, int]] = []

    def connect(self) -> bool:
        return True

    def close(self) -> None:
        return None

    def read_coils(self, address: int, count: int, device_id: int) -> object:
        self.calls.append(("coils", address, count, device_id))
        # Simulate pymodbus 8-bit padding when requesting 3 coils.
        return _FakeBitResponse(bits=[True, False, True, False, True, True, True, True])

    def read_discrete_inputs(self, address: int, count: int, device_id: int) -> object:
        self.calls.append(("di", address, count, device_id))
        return _FakeExceptionResponse(
            function_code=2, exception_code=ModbusExceptionCode.ILLEGAL_DATA_ADDRESS
        )


def test_readonly_client_slices_padded_coils_and_enforces_delay() -> None:
    fake_clock = [0.0]
    sleeps: list[float] = []

    def clock() -> float:
        return fake_clock[0]

    def sleep_fn(seconds: float) -> None:
        sleeps.append(seconds)
        fake_clock[0] += seconds

    client = ReadOnlyModbusClient(
        host="127.0.0.1",
        port=502,
        unit_id=1,
        delay_ms=200,
        client_factory=lambda **kw: _FakePymodbusClient(**kw),  # type: ignore[arg-type,return-value]
        clock=clock,
        sleep_fn=sleep_fn,
    )
    with client:
        res1 = client.read_coils(0, 3)
        res2 = client.read_discrete_inputs(0, 2)

    assert res1.ok
    assert res1.values == [True, False, True]  # padded bits sliced strictly to count=3
    assert not res2.ok
    assert res2.error_code == ModbusExceptionCode.ILLEGAL_DATA_ADDRESS
    assert len(sleeps) == 1
    assert abs(sleeps[0] - 0.2) < 1e-6


def test_adaptive_scanner_bisects_gaps_and_skips_illegal_function() -> None:
    mock = MockCarelTransport(fc4_unsupported=True)
    scanner = AdaptiveSafeScanner(
        mock,
        options=ScanOptions(block_size=10, min_split_size=4, fallback_mode="bisect"),
    )
    with mock:
        summary = scanner.scan(
            [
                ScanRange(fc=FunctionCode.HOLDING_REGISTERS, start=0, end=50),
                ScanRange(fc=FunctionCode.INPUT_REGISTERS, start=0, end=20),
            ]
        )

    found_hr = summary.results_by_fc[FunctionCode.HOLDING_REGISTERS]
    assert 0 in found_hr and 5 in found_hr
    assert 20 in found_hr and 23 in found_hr
    assert 40 in found_hr and 47 in found_hr
    assert 10 not in found_hr  # gap register properly excluded
    assert FunctionCode.INPUT_REGISTERS in summary.skipped_fcs
    # Ensure FC04 stopped after the very first probe instead of scanning 0..20.
    assert len(summary.results_by_fc[FunctionCode.INPUT_REGISTERS]) == 0


def test_default_timeout_is_2500ms_and_retries_is_1() -> None:
    from sprsun_monitor.config import ConnectionConfig

    cfg = ConnectionConfig(_env_file=None)  # type: ignore[call-arg]
    assert cfg.timeout_ms == 2500
    assert cfg.retries == 1

    client = ReadOnlyModbusClient(
        host="127.0.0.1",
        client_factory=lambda **kw: _FakePymodbusClient(**kw),  # type: ignore[arg-type,return-value]
    )
    assert client.timeout_ms == 2500


def test_adaptive_scanner_tracks_transient_errors_recovered_via_retry() -> None:
    from sprsun_monitor.modbus.types import ReadResult

    class _FlakyTransport:
        def __init__(self) -> None:
            self.calls = 0

        def connect(self) -> bool:
            return True

        def close(self) -> None:
            return None

        def __enter__(self) -> _FlakyTransport:
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def read_fc(self, fc: FunctionCode, address: int, count: int) -> ReadResult:
            self.calls += 1
            if self.calls == 1:
                return ReadResult(
                    fc=fc,
                    address=address,
                    count=count,
                    latency_ms=2500.0,
                    error="TimeoutError: EW11 Wi-Fi spike",
                )
            return ReadResult(
                fc=fc,
                address=address,
                count=count,
                values=[42] * count,
                latency_ms=15.0,
            )

        def read_coils(self, address: int, count: int) -> ReadResult:
            return self.read_fc(FunctionCode.COILS, address, count)

        def read_discrete_inputs(self, address: int, count: int) -> ReadResult:
            return self.read_fc(FunctionCode.DISCRETE_INPUTS, address, count)

        def read_holding_registers(self, address: int, count: int) -> ReadResult:
            return self.read_fc(FunctionCode.HOLDING_REGISTERS, address, count)

        def read_input_registers(self, address: int, count: int) -> ReadResult:
            return self.read_fc(FunctionCode.INPUT_REGISTERS, address, count)

    flaky = _FlakyTransport()
    scanner = AdaptiveSafeScanner(
        flaky,
        options=ScanOptions(block_size=4, retries=1, backoff_ms=0),
        sleep_fn=lambda _: None,
    )
    summary = scanner.scan([ScanRange(fc=FunctionCode.HOLDING_REGISTERS, start=188, end=191)])

    assert summary.total_requests == 2
    assert summary.results_by_fc[FunctionCode.HOLDING_REGISTERS] == {
        188: 42,
        189: 42,
        190: 42,
        191: 42,
    }
    assert summary.errors_by_fc[FunctionCode.HOLDING_REGISTERS] == {}
    assert summary.transient_errors_by_fc[FunctionCode.HOLDING_REGISTERS] == 1
    assert summary.recovered_by_fc[FunctionCode.HOLDING_REGISTERS] == 1
    assert summary.total_recovered_retries == 1
    assert summary.total_transient_errors == 1
