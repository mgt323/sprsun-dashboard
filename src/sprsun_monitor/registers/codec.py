"""Pure decoding helpers for Modbus register and coil values."""

from __future__ import annotations

import struct
from collections.abc import Sequence

from pydantic import BaseModel

from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.registers.schema import DataType, RegisterDef, WordOrder


class DecodedValue(BaseModel):
    """Decoded reading ready for CLI display, JSON export, or Stage 2 storage."""

    key: str
    name: str
    fc: FunctionCode
    address: int
    raw: int | list[int] | bool
    value: float | int | bool | str | list[str]
    formatted: str
    unit: str | None = None
    group: str = "general"
    verified: bool = False
    active_bits: list[str] | None = None


def decode_int16(raw: int) -> int:
    """Decode a 16-bit unsigned integer as signed two's-complement int16."""
    val = raw & 0xFFFF
    return val - 0x10000 if val >= 0x8000 else val


def _pack_u32(regs: Sequence[int], word_order: WordOrder) -> bytes:
    if len(regs) < 2:
        raise ValueError(f"32-bit decode requires 2 registers, got {len(regs)}")
    hi, lo = (
        (regs[0] & 0xFFFF, regs[1] & 0xFFFF)
        if word_order == WordOrder.BIG
        else (
            regs[1] & 0xFFFF,
            regs[0] & 0xFFFF,
        )
    )
    return struct.pack(">HH", hi, lo)


def decode_uint32(regs: Sequence[int], word_order: WordOrder = WordOrder.BIG) -> int:
    return int(struct.unpack(">I", _pack_u32(regs, word_order))[0])


def decode_int32(regs: Sequence[int], word_order: WordOrder = WordOrder.BIG) -> int:
    return int(struct.unpack(">i", _pack_u32(regs, word_order))[0])


def decode_float32(regs: Sequence[int], word_order: WordOrder = WordOrder.BIG) -> float:
    return float(struct.unpack(">f", _pack_u32(regs, word_order))[0])


def _format_number(val: float | int, scale: float, unit: str | None) -> str:
    if isinstance(val, int) or scale == 1.0:
        num = f"{int(val)}" if float(val).is_integer() else f"{val:.3f}".rstrip("0").rstrip(".")
    else:
        decimals = 1 if scale >= 0.1 else (2 if scale >= 0.01 else 3)
        num = f"{val:.{decimals}f}"
    return f"{num} {unit}" if unit else num


def _apply_scale_offset(raw_num: int | float, scale: float, offset: float) -> int | float:
    scaled = raw_num * scale + offset
    if scale == 1.0 and offset == 0.0 and isinstance(raw_num, int):
        return raw_num
    return round(scaled, 6)


def decode_register(reg: RegisterDef, raw_values: Sequence[int | bool]) -> DecodedValue:
    """Decode raw Modbus register/coil values according to `reg`."""
    expected = reg.register_count
    if len(raw_values) < expected:
        raise ValueError(f"Register {reg.key!r} expects {expected} value(s), got {len(raw_values)}")

    active_bits: list[str] | None = None

    if reg.data_type == DataType.BOOL:
        raw_bool = bool(raw_values[0])
        return DecodedValue(
            key=reg.key,
            name=reg.name,
            fc=reg.fc,
            address=reg.address,
            raw=raw_bool,
            value=raw_bool,
            formatted="ON" if raw_bool else "OFF",
            unit=reg.unit,
            group=reg.group,
            verified=reg.verified,
        )

    if reg.data_type == DataType.UINT16:
        raw_u16 = int(raw_values[0]) & 0xFFFF
        val = _apply_scale_offset(raw_u16, reg.scale, reg.offset)
        return DecodedValue(
            key=reg.key,
            name=reg.name,
            fc=reg.fc,
            address=reg.address,
            raw=raw_u16,
            value=val,
            formatted=_format_number(val, reg.scale, reg.unit),
            unit=reg.unit,
            group=reg.group,
            verified=reg.verified,
        )

    if reg.data_type == DataType.INT16:
        raw_u16 = int(raw_values[0]) & 0xFFFF
        signed = decode_int16(raw_u16)
        val = _apply_scale_offset(signed, reg.scale, reg.offset)
        return DecodedValue(
            key=reg.key,
            name=reg.name,
            fc=reg.fc,
            address=reg.address,
            raw=raw_u16,
            value=val,
            formatted=_format_number(val, reg.scale, reg.unit),
            unit=reg.unit,
            group=reg.group,
            verified=reg.verified,
        )

    if reg.data_type == DataType.UINT32:
        regs = [int(raw_values[0]) & 0xFFFF, int(raw_values[1]) & 0xFFFF]
        raw_u32 = decode_uint32(regs, reg.word_order)
        val = _apply_scale_offset(raw_u32, reg.scale, reg.offset)
        return DecodedValue(
            key=reg.key,
            name=reg.name,
            fc=reg.fc,
            address=reg.address,
            raw=regs,
            value=val,
            formatted=_format_number(val, reg.scale, reg.unit),
            unit=reg.unit,
            group=reg.group,
            verified=reg.verified,
        )

    if reg.data_type == DataType.INT32:
        regs = [int(raw_values[0]) & 0xFFFF, int(raw_values[1]) & 0xFFFF]
        raw_i32 = decode_int32(regs, reg.word_order)
        val = _apply_scale_offset(raw_i32, reg.scale, reg.offset)
        return DecodedValue(
            key=reg.key,
            name=reg.name,
            fc=reg.fc,
            address=reg.address,
            raw=regs,
            value=val,
            formatted=_format_number(val, reg.scale, reg.unit),
            unit=reg.unit,
            group=reg.group,
            verified=reg.verified,
        )

    if reg.data_type == DataType.FLOAT32:
        regs = [int(raw_values[0]) & 0xFFFF, int(raw_values[1]) & 0xFFFF]
        fval = decode_float32(regs, reg.word_order)
        val = round(fval * reg.scale + reg.offset, 6)
        return DecodedValue(
            key=reg.key,
            name=reg.name,
            fc=reg.fc,
            address=reg.address,
            raw=regs,
            value=val,
            formatted=f"{val:.3f}".rstrip("0").rstrip(".") + (f" {reg.unit}" if reg.unit else ""),
            unit=reg.unit,
            group=reg.group,
            verified=reg.verified,
        )

    if reg.data_type == DataType.ENUM:
        raw_u16 = int(raw_values[0]) & 0xFFFF
        label = (reg.enum_values or {}).get(raw_u16)
        formatted = f"{label} ({raw_u16})" if label is not None else f"unknown ({raw_u16})"
        return DecodedValue(
            key=reg.key,
            name=reg.name,
            fc=reg.fc,
            address=reg.address,
            raw=raw_u16,
            value=label if label is not None else f"unknown_{raw_u16}",
            formatted=formatted,
            unit=reg.unit,
            group=reg.group,
            verified=reg.verified,
        )

    if reg.data_type == DataType.BITMASK:
        raw_u16 = int(raw_values[0]) & 0xFFFF
        active_bits = []
        for bit in range(16):
            if raw_u16 & (1 << bit):
                bit_label = (reg.bit_fields or {}).get(bit, f"bit_{bit}")
                active_bits.append(bit_label)
        formatted = ", ".join(active_bits) if active_bits else "none (0x0000)"
        return DecodedValue(
            key=reg.key,
            name=reg.name,
            fc=reg.fc,
            address=reg.address,
            raw=raw_u16,
            value=active_bits,
            formatted=formatted,
            unit=reg.unit,
            group=reg.group,
            verified=reg.verified,
            active_bits=active_bits,
        )

    raise ValueError(f"Unsupported data_type: {reg.data_type!r}")
