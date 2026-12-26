"""Offline Carel/SPRSUN simulator and JSONL replay transports."""

from __future__ import annotations

from pathlib import Path
from typing import Self

from sprsun_monitor.modbus.types import FunctionCode, ModbusExceptionCode, ReadResult
from sprsun_monitor.recording.format import FrameRecord
from sprsun_monitor.recording.recorder import JsonlReader


def _to_u16(value: int) -> int:
    return value & 0xFFFF


class MockCarelTransport:
    """Realistic offline Sprsun Select CGK-025V3L (Carel) simulator.

    Includes mapped address islands, unmapped gaps returning IllegalDataAddress (0x02),
    negative two's-complement outdoor temperatures, inverter metrics, coils, and drift
    across polling cycles for offline testing of scan, diff, read, and record flows.
    """

    def __init__(self, *, fc4_unsupported: bool = False) -> None:
        self.fc4_unsupported = fc4_unsupported
        self.cycle = 0
        self.connected = False

        # Coils (FC01) with realistic gaps
        self._coils: dict[int, bool] = {
            0: True,  # unit_power_on
            1: True,  # circulation_pump
            2: False,  # defrost_active
            3: False,  # main_electric_heater
            4: False,  # aux_crankcase_heater
            5: False,  # aux_drip_tray_heater
            10: False,  # alarm_active
        }

        # Discrete Inputs (FC02)
        self._discrete_inputs: dict[int, bool] = {
            0: True,  # flow_switch_ok
            1: False,  # high_pressure_alarm_switch
            2: False,  # low_pressure_alarm_switch
        }

        # Holding Registers (FC03) with gaps between islands to exercise bisection
        self._holding: dict[int, int] = {
            # Temperatures island (0..5) - signed int16, scale 0.1 C
            0: _to_u16(385),  # supply_water_temp = 38.5 C
            1: _to_u16(332),  # return_water_temp = 33.2 C
            2: _to_u16(-45),  # outdoor_temp = -4.5 C (negative!)
            3: _to_u16(478),  # dhw_temp = 47.8 C
            4: _to_u16(684),  # discharge_temp = 68.4 C
            5: _to_u16(12),  # suction_temp = 1.2 C
            # Compressor / Fan / Mode island (20..23)
            20: 54,  # compressor_freq = 54 Hz
            21: 68,  # fan_output = 68 %
            22: 1,  # operating_mode = heating (1)
            23: 0,  # alarm_bitmask = 0
            # Inverter motor & DC bus island (40..47)
            40: 1840,  # motor_power = 1840 W
            41: 42,  # motor_current = 4.2 A (scale 0.1)
            42: 231,  # motor_voltage = 231 V
            43: 562,  # dc_bus_voltage = 562 V
            44: 18,  # dc_bus_ripple = 1.8 V (scale 0.1)
            45: 1920,  # input_power_candidate = 1920 W
            # Cumulative energy candidate uint32 BE (46..47) = 1234.5 kWh (12345 * 0.1)
            46: 0,
            47: 12345,
        }

        # Input Registers (FC04)
        self._input: dict[int, int] = {
            0: 100,  # firmware_version_hint = 1.00
            1: 350,  # target_heating_temp = 35.0 C (scale 0.1)
        }

    def connect(self) -> bool:
        self.connected = True
        return True

    def close(self) -> None:
        self.connected = False

    def __enter__(self) -> Self:
        self.connect()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def advance_cycle(self) -> None:
        """Advance simulated telemetry deterministically for live-diff testing."""
        self.cycle += 1
        delta = self.cycle
        self._holding[0] = _to_u16(385 + (delta % 5) * 2)  # supply ticks up
        self._holding[1] = _to_u16(332 + (delta % 4))  # return ticks up
        self._holding[2] = _to_u16(-45 - (delta % 3))  # outdoor gets slightly colder
        self._holding[20] = 54 + (delta % 6) * 2  # compressor Hz ramps
        self._holding[40] = 1840 + (delta % 6) * 45  # motor power rises
        self._holding[41] = 42 + (delta % 5)  # motor current rises
        self._holding[43] = 562 - (delta % 3)  # DC bus voltage dips slightly
        self._holding[44] = 18 + (delta % 4)  # DC bus ripple moves
        self._holding[45] = 1920 + (delta % 6) * 50  # input power rises
        self._holding[47] = 12345 + delta  # kWh counter increments
        if delta % 3 == 0:
            self._coils[2] = not self._coils[2]  # defrost toggles occasionally
            self._coils[5] = self._coils[2]  # drip tray follows defrost

    def _read_map(
        self, fc: FunctionCode, store: dict[int, int] | dict[int, bool], addr: int, count: int
    ) -> ReadResult:
        if fc == FunctionCode.INPUT_REGISTERS and self.fc4_unsupported:
            return ReadResult(
                fc=fc,
                address=addr,
                count=count,
                latency_ms=1.5,
                error_code=ModbusExceptionCode.ILLEGAL_FUNCTION,
                error="ExceptionResponse(IllegalFunction)",
            )
        values: list[int] | list[bool] = []
        for offset in range(count):
            target = addr + offset
            if target not in store:
                return ReadResult(
                    fc=fc,
                    address=addr,
                    count=count,
                    latency_ms=2.0,
                    error_code=ModbusExceptionCode.ILLEGAL_DATA_ADDRESS,
                    error=f"ExceptionResponse(IllegalDataAddress at {target})",
                )
            values.append(store[target])  # type: ignore[arg-type]
        return ReadResult(fc=fc, address=addr, count=count, values=values, latency_ms=2.5)

    def read_coils(self, address: int, count: int) -> ReadResult:
        return self._read_map(FunctionCode.COILS, self._coils, address, count)

    def read_discrete_inputs(self, address: int, count: int) -> ReadResult:
        return self._read_map(FunctionCode.DISCRETE_INPUTS, self._discrete_inputs, address, count)

    def read_holding_registers(self, address: int, count: int) -> ReadResult:
        return self._read_map(FunctionCode.HOLDING_REGISTERS, self._holding, address, count)

    def read_input_registers(self, address: int, count: int) -> ReadResult:
        return self._read_map(FunctionCode.INPUT_REGISTERS, self._input, address, count)

    def read_fc(self, fc: FunctionCode, address: int, count: int) -> ReadResult:
        if fc == FunctionCode.COILS:
            return self.read_coils(address, count)
        if fc == FunctionCode.DISCRETE_INPUTS:
            return self.read_discrete_inputs(address, count)
        if fc == FunctionCode.HOLDING_REGISTERS:
            return self.read_holding_registers(address, count)
        if fc == FunctionCode.INPUT_REGISTERS:
            return self.read_input_registers(address, count)
        raise ValueError(f"Unsupported function code: {fc}")


class ReplayTransport:
    """Deterministic offline transport backed by a recorded JSONL frame log."""

    def __init__(self, jsonl_path: Path) -> None:
        self.path = jsonl_path
        reader = JsonlReader(jsonl_path)
        self.header = reader.header
        self.footer = reader.footer
        self.frames: list[FrameRecord] = reader.frames
        self.warnings: list[str] = reader.warnings
        self._cycles: dict[int, dict[tuple[FunctionCode, int], int | bool]] = {}
        self._errors: dict[int, dict[tuple[FunctionCode, int], tuple[int | None, str | None]]] = {}
        self._latest: dict[tuple[FunctionCode, int], int | bool] = {}
        self._sorted_cycle_ids: list[int] = []
        self._cycle_idx = 0
        self._index_frames()

    def _index_frames(self) -> None:
        for frame in self.frames:
            cycle_store = self._cycles.setdefault(frame.cycle, {})
            err_store = self._errors.setdefault(frame.cycle, {})
            if frame.values is not None:
                for offset, val in enumerate(frame.values):
                    key = (frame.fc, frame.address + offset)
                    cycle_store[key] = val
                    self._latest[key] = val
            else:
                for offset in range(frame.count):
                    err_store[(frame.fc, frame.address + offset)] = (frame.error_code, frame.error)
        self._sorted_cycle_ids = sorted(self._cycles.keys())

    @property
    def cycle_count(self) -> int:
        return len(self._sorted_cycle_ids)

    def advance_cycle(self) -> None:
        if self._sorted_cycle_ids and self._cycle_idx < len(self._sorted_cycle_ids) - 1:
            self._cycle_idx += 1

    def connect(self) -> bool:
        return True

    def close(self) -> None:
        return None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    def _current_store(
        self,
    ) -> tuple[
        dict[tuple[FunctionCode, int], int | bool],
        dict[tuple[FunctionCode, int], tuple[int | None, str | None]],
    ]:
        if not self._sorted_cycle_ids:
            return {}, {}
        cycle_id = self._sorted_cycle_ids[self._cycle_idx]
        return self._cycles.get(cycle_id, {}), self._errors.get(cycle_id, {})

    def read_fc(self, fc: FunctionCode, address: int, count: int) -> ReadResult:
        cycle_vals, cycle_errs = self._current_store()
        values: list[int] | list[bool] = []
        for offset in range(count):
            key = (fc, address + offset)
            if key in cycle_vals:
                values.append(cycle_vals[key])  # type: ignore[arg-type]
            elif key in self._latest:
                values.append(self._latest[key])  # type: ignore[arg-type]
            elif key in cycle_errs:
                code, err = cycle_errs[key]
                return ReadResult(
                    fc=fc,
                    address=address,
                    count=count,
                    latency_ms=0.0,
                    error_code=code,
                    error=err or "Recorded error",
                )
            else:
                return ReadResult(
                    fc=fc,
                    address=address,
                    count=count,
                    latency_ms=0.0,
                    error_code=ModbusExceptionCode.ILLEGAL_DATA_ADDRESS,
                    error=f"Not present in replay fixture (FC{fc:02d} @ {address + offset})",
                )
        return ReadResult(fc=fc, address=address, count=count, values=values, latency_ms=0.0)

    def read_coils(self, address: int, count: int) -> ReadResult:
        return self.read_fc(FunctionCode.COILS, address, count)

    def read_discrete_inputs(self, address: int, count: int) -> ReadResult:
        return self.read_fc(FunctionCode.DISCRETE_INPUTS, address, count)

    def read_holding_registers(self, address: int, count: int) -> ReadResult:
        return self.read_fc(FunctionCode.HOLDING_REGISTERS, address, count)

    def read_input_registers(self, address: int, count: int) -> ReadResult:
        return self.read_fc(FunctionCode.INPUT_REGISTERS, address, count)
