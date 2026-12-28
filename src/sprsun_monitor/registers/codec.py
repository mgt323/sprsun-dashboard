"""Pure decoding helpers for Modbus register and coil values."""

from __future__ import annotations

import math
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


def raw_values_equal(a: int | bool, b: int | bool) -> bool:
    """Compare two raw Modbus values strictly without bool/int cross-type coercion."""
    return (isinstance(a, bool) is isinstance(b, bool)) and a == b


def encode_register_value(reg: RegisterDef, value: bool | int | float) -> int | bool:
    """Validate and encode a logical value into a single-register FC05/FC06 wire value."""
    if not reg.is_writable or reg.write_policy is None:
        raise ValueError(f"Register {reg.key!r} is not in the writable allowlist")
    wp = reg.write_policy

    if reg.data_type == DataType.BOOL:
        if not isinstance(value, bool):
            raise ValueError(
                f"Register {reg.key!r} expects a boolean value, got {type(value).__name__}"
            )
        return value

    if reg.data_type in (DataType.INT16, DataType.UINT16):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"Register {reg.key!r} expects a numeric value, got {value!r}")
        if not math.isfinite(value):
            raise ValueError(f"Register {reg.key!r} value must be finite, got {value!r}")
        assert wp.min_value is not None and wp.max_value is not None and wp.step is not None
        if value < wp.min_value - 1e-9 or value > wp.max_value + 1e-9:
            raise ValueError(
                f"Register {reg.key!r} value {value} out of bounds "
                f"[{wp.min_value}, {wp.max_value}]"
            )
        steps_from_min = (float(value) - wp.min_value) / wp.step
        if abs(steps_from_min - round(steps_from_min)) > 1e-6:
            raise ValueError(
                f"Register {reg.key!r} value {value} is not aligned to step {wp.step} "
                f"from min {wp.min_value}"
            )
        raw_int = round((float(value) - reg.offset) / reg.scale)
        lo_bound, hi_bound = (
            (-32768, 32767) if reg.data_type == DataType.INT16 else (0, 65535)
        )
        if not (lo_bound <= raw_int <= hi_bound):
            raise ValueError(
                f"Register {reg.key!r} encoded raw {raw_int} exceeds {reg.data_type.value} bounds"
            )
        raw_u16 = raw_int & 0xFFFF
        decoded_val = decode_register(reg, [raw_u16]).value
        if not isinstance(decoded_val, (int, float)) or isinstance(decoded_val, bool):
            raise ValueError(f"Register {reg.key!r} round-trip decode produced non-numeric value")
        if abs(float(decoded_val) - float(value)) > 1e-6:
            raise ValueError(
                f"Register {reg.key!r} value {value} does not round-trip cleanly "
                f"(decoded {decoded_val})"
            )
        return raw_u16

    if reg.data_type == DataType.ENUM:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(
                f"Register {reg.key!r} expects an integer enum code, got {value!r}"
            )
        allowed = wp.allowed_values or []
        if value not in allowed:
            raise ValueError(
                f"Register {reg.key!r} enum code {value} not in allowed_values {allowed}"
            )
        return value & 0xFFFF

    raise ValueError(f"Unsupported writable data_type: {reg.data_type!r}")


def parse_cli_value(
    data_type: DataType,
    raw_text: str,
    *,
    enum_values: dict[int, str] | None = None,
) -> bool | int | float:
    """Parse CLI text into a typed logical value before calling the control API."""
    cleaned = raw_text.strip()
    if not cleaned:
        raise ValueError("Value must not be empty")

    if data_type == DataType.BOOL:
        lower = cleaned.lower()
        if lower in ("true", "on", "1", "yes"):
            return True
        if lower in ("false", "off", "0", "no"):
            return False
        raise ValueError(f"Invalid boolean value {raw_text!r}; expected true/false/on/off/1/0")

    if data_type in (DataType.INT16, DataType.UINT16):
        if not any(ch in cleaned for ch in (".", "e", "E")):
            try:
                return int(cleaned)
            except ValueError:
                pass
        try:
            num = float(cleaned)
        except ValueError as exc:
            raise ValueError(f"Invalid numeric value {raw_text!r}") from exc
        if not math.isfinite(num):
            raise ValueError(f"Numeric value must be finite: {raw_text!r}")
        return num

    if data_type == DataType.ENUM:
        try:
            return int(cleaned)
        except ValueError:
            pass
        lower = cleaned.lower()
        for code, label in (enum_values or {}).items():
            if label.strip().lower() == lower:
                return code
        raise ValueError(f"Invalid enum value {raw_text!r}; expected integer code or known label")

    raise ValueError(f"Unsupported CLI value data_type: {data_type.value!r}")
