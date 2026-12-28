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


class MockFW2325Transport:
    """Offline Sprsun Select CGK-025V3L (Carel FW 2325) simulator for poller testing.

    Models the full FW 2325 register topology matching `config/registers.yaml`:
    - `FC01 0..59` control coils
    - `FC02 0..14` and `178..186` discrete I/O and run status bits
    - `FC03 0..50` configuration/setpoints, `182..217` (frozen timestamp buffer `182..187`
      plus contiguous telemetry `188..217`), `309`, `325..329` (`fw_version=2325`),
      and `333..335` Power+ inverter telemetry
    - `advance_cycle()` toggles between active heating and idle (with `0.2 A` offset).
    """

    def __init__(self) -> None:
        self.cycle = 0
        self.connected = False

        # FC01 0..59 and AntiLegionella enable coil 109
        self._coils: dict[int, bool] = {addr: False for addr in range(60)}
        self._coils[0] = True
        self._coils[109] = False

        # FC02 0..14 and 178..186
        self._discrete_inputs: dict[int, bool] = {addr: False for addr in range(15)}
        self._discrete_inputs.update({addr: False for addr in range(178, 187)})
        self._discrete_inputs.update(
            {
                0: True,  # di1_flow_switch_candidate
                4: True,  # di5_phase_switch_or_inverted_candidate
                6: False,  # do2_fan_low_speed
                7: True,  # do3_four_way_valve_candidate (heating)
                8: True,  # do4_pump_candidate
                9: True,  # do5_chassis_heater_candidate
                10: False,  # do6_crank_heater (off while running)
                179: True,  # di_status_179_run_candidate
                180: True,  # di_status_180_run_candidate
            }
        )

        # FC03 0..50 config/setpoints
        self._holding: dict[int, int] = {addr: 0 for addr in range(51)}
        self._holding[0] = 350  # heating setpoint 35.0 C
        self._holding[1] = 480  # DHW setpoint 48.0 C

        # Frozen timestamp buffer 182..187
        self._holding[182] = 26
        self._holding[183] = 12
        self._holding[184] = 26
        self._holding[185] = 16
        self._holding[186] = 53
        self._holding[187] = 6

        # Active telemetry 188..217 (contiguous, including unmapped 209..210, 212..216)
        for addr in range(188, 218):
            self._holding[addr] = 0
        self._holding.update(
            {
                188: _to_u16(362),  # inlet_temp = 36.2 C
                189: _to_u16(414),  # outlet_temp = 41.4 C
                190: _to_u16(-25),  # outdoor_temp = -2.5 C
                191: _to_u16(640),  # discharge_gas_temp = 64.0 C
                192: _to_u16(18),  # suction_gas_temp = 1.8 C
                193: _to_u16(245),  # discharge_pressure = 24.5 bar
                194: _to_u16(72),  # suction_pressure = 7.2 bar
                195: _to_u16(475),  # hot_water_temp = 47.5 C
                196: _to_u16(-40),  # coil_temp = -4.0 C
                197: 560,  # fan_output_pct = 56.0 %
                198: 1000,  # pump_output_pct = 100.0 %
                199: 0,  # dc_fan1_output_rpm
                200: 0,  # dc_fan1_feedback_rpm
                201: 460,  # dc_fan2_output_rpm
                202: 455,  # dc_fan2_feedback_rpm
                203: 550,  # compressor_required_capacity_pct = 55.0 %
                204: 540,  # compressor_actual_capacity_pct = 54.0 %
                205: 500,  # compressor_actual_speed_rps = 50.0 rps
                206: _to_u16(-12),  # evaporation_temp = -1.2 C
                207: 120,  # unknown_eev_or_ctrl_207
                208: _to_u16(380),  # drive_temp_candidate = 38.0 C
                211: _to_u16(30),  # suction_superheat = 3.0 K
                217: 1,  # unit_status_candidate
            }
        )

        # Candidate 309
        self._holding[309] = 120

        # Firmware metadata 325..329
        self._holding[325] = 10
        self._holding[326] = 20
        self._holding[327] = 30
        self._holding[328] = 2325
        self._holding[329] = 1

        # Power+ inverter 333..335
        self._holding[333] = 14  # motor_power_kw = 1.4 kW
        self._holding[334] = 136  # motor_voltage_v = 136 V
        self._holding[335] = 59  # motor_current_a = 5.9 A

        # Extended Phase 4a slow config ranges (TIMER1 + Timezone 1-4, Eco curves, TIMER2, AntiLeg)
        for addr in range(218, 262):
            self._holding[addr] = 0
        self._holding.update(
            {
                218: 6,
                219: 0,  # TIMER1 Mon ON 06:00
                220: 6,
                221: 0,  # TIMER1 Tue ON 06:00
                232: 19,
                233: 30,  # TIMER1 Mon OFF 19:30
                234: 19,
                235: 30,  # TIMER1 Tue OFF 19:30
            }
        )
        # Eco curves U11..U13 main block (276..296)
        eco_main = {
            276: 197,
            277: 250,
            278: 300,
            279: 350,
            280: _to_u16(-96),  # -9.6 C
            281: _to_u16(-25),  # -2.5 C
            282: 27,  # 2.7 C
            283: 96,  # 9.6 C
            284: 0,
            285: 100,
            286: 198,
            287: 299,
            288: 150,
            289: 120,
            290: 120,
            291: 321,
            292: 313,
            293: 306,
            294: 369,
            295: 351,
            296: 320,
        }
        self._holding.update(eco_main)
        # Service gap 330..332 (merged wire read 325..338) and Eco upper tail 336..338
        for addr in (330, 331, 332):
            self._holding[addr] = 0
        self._holding[336] = 405  # eco_cool_y1_temp = 40.5 C
        self._holding[337] = 299  # eco_heat_y4_temp = 29.9 C
        self._holding[338] = 406  # eco_hot_water_y4_temp = 40.6 C
        # TIMER2 (432..459)
        for addr in range(432, 460):
            self._holding[addr] = 0
        # AntiLegionella U14 (471..476): 65.0 C float32 BE = (17026, 0), MON 08:00-11:00
        self._holding.update(
            {
                471: 17026,
                472: 0,
                473: 1,
                474: 8,
                475: 0,
                476: 11,
            }
        )
        # Active calculated target temperature candidate (FC03@488 = 30.2 C)
        self._holding[488] = 302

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

    def set_holding(self, address: int, value: int) -> None:
        """Update a holding register value (helper for offline tests)."""
        self._holding[address] = _to_u16(value)

    def advance_cycle(self) -> None:
        """Alternate between active heating and idle standby (with 0.2 A current offset)."""
        self.cycle += 1
        is_idle = (self.cycle % 2) == 1
        if is_idle:
            self._holding[197] = 0
            self._holding[201] = 0
            self._holding[202] = 0
            self._holding[203] = 0
            self._holding[204] = 0
            self._holding[205] = 0
            self._holding[333] = 0
            self._holding[334] = 0
            self._holding[335] = 2  # ~0.2 A idle offset
            self._discrete_inputs[6] = True
            self._discrete_inputs[10] = True  # crank heater on when idle
            self._discrete_inputs[179] = False
            self._discrete_inputs[180] = False
        else:
            step = self.cycle
            self._holding[188] = _to_u16(362 + (step % 4))
            self._holding[189] = _to_u16(414 + (step % 4))
            self._holding[197] = 560
            self._holding[201] = 460
            self._holding[202] = 455 + (step % 10)
            self._holding[203] = 550
            self._holding[204] = 540
            self._holding[205] = 500
            self._holding[333] = 14
            self._holding[334] = 136
            self._holding[335] = 59
            self._discrete_inputs[6] = False
            self._discrete_inputs[10] = False
            self._discrete_inputs[179] = True
            self._discrete_inputs[180] = True

    def _read_map(
        self, fc: FunctionCode, store: dict[int, int] | dict[int, bool], addr: int, count: int
    ) -> ReadResult:
        values: list[int] | list[bool] = []
        for offset in range(count):
            target = addr + offset
            if target not in store:
                return ReadResult(
                    fc=fc,
                    address=addr,
                    count=count,
                    latency_ms=1.0,
                    error_code=ModbusExceptionCode.ILLEGAL_DATA_ADDRESS,
                    error=f"ExceptionResponse(IllegalDataAddress at {target})",
                )
            values.append(store[target])  # type: ignore[arg-type]
        return ReadResult(fc=fc, address=addr, count=count, values=values, latency_ms=2.0)

    def read_coils(self, address: int, count: int) -> ReadResult:
        return self._read_map(FunctionCode.COILS, self._coils, address, count)

    def read_discrete_inputs(self, address: int, count: int) -> ReadResult:
        return self._read_map(FunctionCode.DISCRETE_INPUTS, self._discrete_inputs, address, count)

    def read_holding_registers(self, address: int, count: int) -> ReadResult:
        return self._read_map(FunctionCode.HOLDING_REGISTERS, self._holding, address, count)

    def read_input_registers(self, address: int, count: int) -> ReadResult:
        return ReadResult(
            fc=FunctionCode.INPUT_REGISTERS,
            address=address,
            count=count,
            latency_ms=1.0,
            error_code=ModbusExceptionCode.ILLEGAL_FUNCTION,
            error="ExceptionResponse(IllegalFunction)",
        )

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
