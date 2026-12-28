"""Unit tests for Modbus register codec (signed int16, 32-bit, float, enum, bitmask, bool)."""

from __future__ import annotations

import struct

import pytest

from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.registers.codec import (
    decode_float32,
    decode_int16,
    decode_int32,
    decode_register,
    decode_uint32,
)
from sprsun_monitor.registers.schema import DataType, RegisterDef, WordOrder


def test_decode_int16_negative_and_extremes() -> None:
    assert decode_int16(0) == 0
    assert decode_int16(32767) == 32767
    assert decode_int16(0x8000) == -32768
    assert decode_int16(0xFF85) == -123  # -12.3 C at scale 0.1
    assert decode_int16(65491) == -45  # -4.5 C at scale 0.1


def test_decode_negative_outdoor_temperature() -> None:
    reg = RegisterDef(
        key="outdoor_temp",
        name="Outdoor Temp",
        fc=FunctionCode.HOLDING_REGISTERS,
        address=2,
        data_type=DataType.INT16,
        scale=0.1,
        unit="°C",
    )
    decoded = decode_register(reg, [65413])  # 0xFF85 -> -123 -> -12.3 C
    assert decoded.value == -12.3
    assert decoded.formatted == "-12.3 °C"
    assert decoded.raw == 65413


def test_decode_32bit_word_orders() -> None:
    assert decode_uint32([0x0001, 0x0002], WordOrder.BIG) == 0x00010002
    assert decode_uint32([0x0002, 0x0001], WordOrder.LITTLE) == 0x00010002
    assert decode_int32([0xFFFF, 0xFFFF], WordOrder.BIG) == -1

    packed = struct.pack(">f", 12.5)
    hi, lo = struct.unpack(">HH", packed)
    assert decode_float32([hi, lo], WordOrder.BIG) == pytest.approx(12.5)
    assert decode_float32([lo, hi], WordOrder.LITTLE) == pytest.approx(12.5)


def test_decode_enum_known_and_unknown() -> None:
    reg = RegisterDef(
        key="operating_mode",
        name="Operating Mode",
        fc=FunctionCode.HOLDING_REGISTERS,
        address=22,
        data_type=DataType.ENUM,
        enum_values={0: "standby", 1: "heating"},
    )
    known = decode_register(reg, [1])
    assert known.value == "heating"
    assert known.formatted == "heating (1)"

    unknown = decode_register(reg, [9])
    assert unknown.value == "unknown_9"
    assert unknown.formatted == "unknown (9)"


def test_decode_bitmask_active_fields() -> None:
    reg = RegisterDef(
        key="alarm_bitmask",
        name="Alarm Bitmask",
        fc=FunctionCode.HOLDING_REGISTERS,
        address=23,
        data_type=DataType.BITMASK,
        bit_fields={0: "flow_fault", 2: "low_pressure"},
    )
    empty = decode_register(reg, [0])
    assert empty.active_bits == []
    assert empty.formatted == "none (0x0000)"

    active = decode_register(reg, [0b0101])
    assert active.active_bits == ["flow_fault", "low_pressure"]
    assert active.formatted == "flow_fault, low_pressure"


def test_decode_bool_coil() -> None:
    reg = RegisterDef(
        key="defrost_active",
        name="Defrost Active",
        fc=FunctionCode.COILS,
        address=2,
        data_type=DataType.BOOL,
    )
    assert decode_register(reg, [True]).formatted == "ON"
    assert decode_register(reg, [False]).formatted == "OFF"


def test_decode_fw2325_antilegionella_float32_and_signed_config_temps() -> None:
    from pathlib import Path

    from sprsun_monitor.registers.loader import load_register_map

    reg_map = load_register_map(Path("config/registers.yaml"))
    antileg = reg_map.by_key("antilegionella_temp_setpoint")
    assert antileg is not None
    assert decode_register(antileg, (17026, 0)).value == pytest.approx(65.0)
    assert decode_register(antileg, (17026, 26214)).value == pytest.approx(65.2, abs=1e-4)
    assert decode_register(antileg, (17026, 26214)).formatted == "65.2 °C"
    assert decode_register(antileg, (17027, 0)).value == pytest.approx(65.5)

    ext_temp = reg_map.by_key("aux_heater_ext_temp_setpoint")
    heat_x1 = reg_map.by_key("eco_heat_x1_temp")
    assert ext_temp is not None and heat_x1 is not None
    assert decode_register(ext_temp, [(-150) & 0xFFFF]).value == pytest.approx(-15.0)
    assert decode_register(heat_x1, [(-96) & 0xFFFF]).value == pytest.approx(-9.6)
