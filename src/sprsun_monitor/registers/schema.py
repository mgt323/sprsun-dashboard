"""Canonical Pydantic schema for `config/registers.yaml`."""

from __future__ import annotations

import math
import re
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from sprsun_monitor.modbus.types import FunctionCode

_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*$")

_FC_ALIASES: dict[str, FunctionCode] = {
    "1": FunctionCode.COILS,
    "01": FunctionCode.COILS,
    "fc1": FunctionCode.COILS,
    "fc01": FunctionCode.COILS,
    "coil": FunctionCode.COILS,
    "coils": FunctionCode.COILS,
    "2": FunctionCode.DISCRETE_INPUTS,
    "02": FunctionCode.DISCRETE_INPUTS,
    "fc2": FunctionCode.DISCRETE_INPUTS,
    "fc02": FunctionCode.DISCRETE_INPUTS,
    "di": FunctionCode.DISCRETE_INPUTS,
    "discrete": FunctionCode.DISCRETE_INPUTS,
    "discrete_input": FunctionCode.DISCRETE_INPUTS,
    "discrete_inputs": FunctionCode.DISCRETE_INPUTS,
    "3": FunctionCode.HOLDING_REGISTERS,
    "03": FunctionCode.HOLDING_REGISTERS,
    "fc3": FunctionCode.HOLDING_REGISTERS,
    "fc03": FunctionCode.HOLDING_REGISTERS,
    "holding": FunctionCode.HOLDING_REGISTERS,
    "holding_register": FunctionCode.HOLDING_REGISTERS,
    "holding_registers": FunctionCode.HOLDING_REGISTERS,
    "hr": FunctionCode.HOLDING_REGISTERS,
    "4": FunctionCode.INPUT_REGISTERS,
    "04": FunctionCode.INPUT_REGISTERS,
    "fc4": FunctionCode.INPUT_REGISTERS,
    "fc04": FunctionCode.INPUT_REGISTERS,
    "input": FunctionCode.INPUT_REGISTERS,
    "input_register": FunctionCode.INPUT_REGISTERS,
    "input_registers": FunctionCode.INPUT_REGISTERS,
    "ir": FunctionCode.INPUT_REGISTERS,
}


def parse_fc(value: object) -> FunctionCode:
    """Parse a read-only Modbus function code (FC01-FC04) from enum, int, or alias string."""
    if isinstance(value, FunctionCode):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return FunctionCode(value)
    if isinstance(value, str):
        norm = value.strip().lower().replace("-", "_").replace(" ", "_")
        if norm in _FC_ALIASES:
            return _FC_ALIASES[norm]
    raise ValueError(f"Unsupported or non-read-only function code: {value!r}")


class DataType(StrEnum):
    """Supported Modbus value representations."""

    BOOL = "bool"
    UINT16 = "uint16"
    INT16 = "int16"
    UINT32 = "uint32"
    INT32 = "int32"
    FLOAT32 = "float32"
    BITMASK = "bitmask"
    ENUM = "enum"


class WordOrder(StrEnum):
    """Word order for 32-bit multi-register values."""

    BIG = "big"
    LITTLE = "little"


class PollTier(StrEnum):
    """Suggested polling cadence for Stage 2 poller."""

    FAST = "fast"
    MEDIUM = "medium"
    SLOW = "slow"


class DeviceMetadata(BaseModel):
    """Header metadata describing the heat pump and controller."""

    model: str = "Sprsun Select CGK-025V3L"
    controller: str = "Carel"
    firmware: str | None = None
    default_unit_id: int = Field(default=1, ge=1, le=247)
    address_base: Literal[0, 1] = 0


class WritePolicy(BaseModel):
    """Declarative write allowlist bounds for a verified slow-tier single register."""

    enabled: bool = False
    min_value: float | None = None
    max_value: float | None = None
    step: float | None = None
    allowed_values: list[int] | None = None
    side_effect_note: str | None = None


def _is_close_to_int(val: float, *, tol: float = 1e-6) -> bool:
    return math.isfinite(val) and abs(val - round(val)) <= tol


class RegisterDef(BaseModel):
    """Single canonical Modbus register or coil definition."""

    key: str
    name: str
    fc: FunctionCode
    address: int = Field(ge=0, le=65535)
    doc_address: int | None = Field(default=None, ge=0, le=65535)
    data_type: DataType
    word_order: WordOrder = WordOrder.BIG
    scale: float = 1.0
    offset: float = 0.0
    unit: str | None = None
    enum_values: dict[int, str] | None = None
    bit_fields: dict[int, str] | None = None
    group: str = "general"
    poll_tier: PollTier = PollTier.MEDIUM
    verified: bool = False
    source: str | None = None
    notes: str | None = None
    write_policy: WritePolicy | None = None

    @field_validator("key")
    @classmethod
    def _validate_key(cls, value: str) -> str:
        if not _KEY_RE.match(value):
            raise ValueError(
                f"Register key {value!r} must match {_KEY_RE.pattern} (lowercase snake_case)"
            )
        return value

    @field_validator("fc", mode="before")
    @classmethod
    def _parse_fc(cls, value: object) -> FunctionCode:
        return parse_fc(value)

    @model_validator(mode="after")
    def _validate_fc_and_type(self) -> RegisterDef:
        if self.fc in (FunctionCode.COILS, FunctionCode.DISCRETE_INPUTS):
            if self.data_type != DataType.BOOL:
                raise ValueError(
                    f"Register {self.key!r} (FC{self.fc:02d}) must use data_type 'bool', "
                    f"got {self.data_type.value!r}"
                )
        elif self.data_type == DataType.BOOL:
            raise ValueError(
                f"Register {self.key!r} (FC{self.fc:02d}) cannot use data_type 'bool'; "
                "use 'bitmask' or 'uint16'"
            )
        if self.data_type == DataType.BITMASK and self.bit_fields:
            for bit_index in self.bit_fields:
                if not (0 <= bit_index <= 15):
                    raise ValueError(
                        f"Register {self.key!r} bit index {bit_index} out of range 0..15"
                    )
        return self

    @model_validator(mode="after")
    def _validate_write_policy(self) -> RegisterDef:
        wp = self.write_policy
        if wp is None or not wp.enabled:
            return self
        if not self.verified:
            raise ValueError(f"Writable register {self.key!r} must have verified=True")
        if self.poll_tier != PollTier.SLOW:
            raise ValueError(f"Writable register {self.key!r} must have poll_tier='slow'")
        if self.fc not in (FunctionCode.COILS, FunctionCode.HOLDING_REGISTERS):
            raise ValueError(
                f"Writable register {self.key!r} (FC{int(self.fc):02d}) must use FC01 or FC03"
            )
        if self.register_count != 1:
            raise ValueError(
                f"Writable register {self.key!r} must occupy exactly 1 register "
                f"(got {self.register_count})"
            )
        if self.group in ("rtc", "metadata"):
            raise ValueError(
                f"Writable register {self.key!r} cannot belong to protected group {self.group!r}"
            )
        if self.fc == FunctionCode.HOLDING_REGISTERS and (
            182 <= self.address <= 187 or 325 <= self.address <= 329
        ):
            raise ValueError(
                f"Writable register {self.key!r} targets protected address FC03@{self.address}"
            )

        if self.data_type == DataType.BOOL:
            if any(
                v is not None for v in (wp.min_value, wp.max_value, wp.step, wp.allowed_values)
            ):
                raise ValueError(
                    f"Writable bool register {self.key!r} must not set min/max/step/allowed_values"
                )
            return self

        if self.data_type in (DataType.INT16, DataType.UINT16):
            if wp.allowed_values is not None:
                raise ValueError(
                    f"Writable numeric register {self.key!r} must not set allowed_values"
                )
            if not math.isfinite(self.scale) or self.scale <= 0.0:
                raise ValueError(
                    f"Writable numeric register {self.key!r} requires finite scale > 0"
                )
            if not math.isfinite(self.offset):
                raise ValueError(
                    f"Writable numeric register {self.key!r} requires finite offset"
                )
            if wp.min_value is None or wp.max_value is None or wp.step is None:
                raise ValueError(
                    f"Writable numeric register {self.key!r} requires min_value, max_value, step"
                )
            if not (
                math.isfinite(wp.min_value)
                and math.isfinite(wp.max_value)
                and math.isfinite(wp.step)
            ):
                raise ValueError(
                    f"Writable numeric register {self.key!r} bounds and step must be finite"
                )
            if wp.min_value > wp.max_value:
                raise ValueError(
                    f"Writable numeric register {self.key!r} requires min_value <= max_value"
                )
            if wp.step <= 0.0:
                raise ValueError(
                    f"Writable numeric register {self.key!r} requires step > 0"
                )

            raw_min_f = (wp.min_value - self.offset) / self.scale
            raw_max_f = (wp.max_value - self.offset) / self.scale
            raw_step_f = wp.step / self.scale
            if not (
                _is_close_to_int(raw_min_f)
                and _is_close_to_int(raw_max_f)
                and _is_close_to_int(raw_step_f)
            ):
                raise ValueError(
                    f"Writable numeric register {self.key!r} min/max/step must align "
                    "to the integer register grid within 1e-6"
                )
            if round(raw_step_f) < 1:
                raise ValueError(
                    f"Writable numeric register {self.key!r} step must be >= 1 raw unit"
                )
            raw_min = round(raw_min_f)
            raw_max = round(raw_max_f)
            lo_bound, hi_bound = (
                (-32768, 32767) if self.data_type == DataType.INT16 else (0, 65535)
            )
            if not (lo_bound <= raw_min <= hi_bound and lo_bound <= raw_max <= hi_bound):
                raise ValueError(
                    f"Writable numeric register {self.key!r} raw range [{raw_min}, {raw_max}] "
                    f"exceeds {self.data_type.value} bounds [{lo_bound}, {hi_bound}]"
                )
            return self

        if self.data_type == DataType.ENUM:
            if any(v is not None for v in (wp.min_value, wp.max_value, wp.step)):
                raise ValueError(
                    f"Writable enum register {self.key!r} must not set min_value/max_value/step"
                )
            if not wp.allowed_values:
                raise ValueError(
                    f"Writable enum register {self.key!r} requires non-empty allowed_values"
                )
            enum_map = self.enum_values or {}
            for code in wp.allowed_values:
                if isinstance(code, bool) or code not in enum_map:
                    raise ValueError(
                        f"Writable enum register {self.key!r} allowed_value {code!r} "
                        "is missing from enum_values"
                    )
            return self

        raise ValueError(
            f"Register {self.key!r} with data_type {self.data_type.value!r} cannot be writable"
        )

    @property
    def is_writable(self) -> bool:
        """Return True when this register is explicitly enabled in the write allowlist."""
        return bool(self.write_policy is not None and self.write_policy.enabled)

    @property
    def register_count(self) -> int:
        """Number of consecutive Modbus registers occupied by this definition."""
        if self.data_type in (DataType.UINT32, DataType.INT32, DataType.FLOAT32):
            return 2
        return 1


class RawBlockDef(BaseModel):
    """Explicit contiguous raw-capture block definition for fast or slow polling."""

    key: str
    fc: FunctionCode
    start: int = Field(ge=0, le=65535)
    count: int = Field(ge=1)
    poll_tier: Literal[PollTier.FAST, PollTier.SLOW]
    purpose: str | None = None

    @field_validator("key")
    @classmethod
    def _validate_key(cls, value: str) -> str:
        if not _KEY_RE.match(value):
            raise ValueError(
                f"Raw block key {value!r} must match {_KEY_RE.pattern} (lowercase snake_case)"
            )
        return value

    @field_validator("fc", mode="before")
    @classmethod
    def _parse_fc(cls, value: object) -> FunctionCode:
        return parse_fc(value)

    @model_validator(mode="after")
    def _validate_bounds(self) -> RawBlockDef:
        max_count = 2000 if self.fc in (FunctionCode.COILS, FunctionCode.DISCRETE_INPUTS) else 125
        if self.count > max_count:
            raise ValueError(
                f"Raw block {self.key!r} (FC{self.fc:02d}) count {self.count} exceeds "
                f"protocol limit {max_count}"
            )
        if self.start + self.count > 65536:
            raise ValueError(
                f"Raw block {self.key!r} range {self.start}..{self.start + self.count - 1} "
                "exceeds Modbus address space (0..65535)"
            )
        return self


class RegisterMap(BaseModel):
    """Canonical validated collection of heat pump register definitions."""

    schema_version: Literal[1] = 1
    device: DeviceMetadata = Field(default_factory=DeviceMetadata)
    registers: list[RegisterDef] = Field(default_factory=list)
    raw_blocks: list[RawBlockDef] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_uniqueness_and_overlaps(self) -> RegisterMap:
        seen_keys: set[str] = set()
        occupied: dict[tuple[FunctionCode, int], str] = {}
        for reg in self.registers:
            if reg.key in seen_keys:
                raise ValueError(f"Duplicate register key: {reg.key!r}")
            seen_keys.add(reg.key)
            for offset in range(reg.register_count):
                slot = (reg.fc, reg.address + offset)
                if slot in occupied:
                    raise ValueError(
                        f"Address overlap on FC{reg.fc:02d}@{slot[1]} between "
                        f"{occupied[slot]!r} and {reg.key!r}"
                    )
                occupied[slot] = reg.key
        seen_block_keys: set[str] = set()
        for block in self.raw_blocks:
            if block.key in seen_block_keys:
                raise ValueError(f"Duplicate raw block key: {block.key!r}")
            seen_block_keys.add(block.key)
        slow_blocks = [b for b in self.raw_blocks if b.poll_tier == PollTier.SLOW]
        for reg in self.registers:
            if reg.is_writable and not any(
                b.fc == reg.fc and b.start <= reg.address < (b.start + b.count)
                for b in slow_blocks
            ):
                raise ValueError(
                    f"Writable register {reg.key!r} (FC{int(reg.fc):02d}@{reg.address}) "
                    "is not covered by any slow-tier raw_block"
                )
        return self

    def writable_registers(self) -> list[RegisterDef]:
        return [reg for reg in self.registers if reg.is_writable]

    def raw_blocks_for_tier(self, tier: PollTier) -> list[RawBlockDef]:
        return [block for block in self.raw_blocks if block.poll_tier == tier]

    def registers_for_tier(self, tier: PollTier) -> list[RegisterDef]:
        return [reg for reg in self.registers if reg.poll_tier == tier]

    def by_key(self, key: str) -> RegisterDef | None:
        for reg in self.registers:
            if reg.key == key:
                return reg
        return None

    def by_fc_address(self, fc: FunctionCode, address: int) -> RegisterDef | None:
        for reg in self.registers:
            if reg.fc == fc and reg.address <= address < reg.address + reg.register_count:
                return reg
        return None

    def filter(
        self,
        *,
        groups: set[str] | None = None,
        keys: set[str] | None = None,
        verified_only: bool = False,
    ) -> list[RegisterDef]:
        items: list[RegisterDef] = []
        for reg in self.registers:
            if verified_only and not reg.verified:
                continue
            if groups and reg.group not in groups:
                continue
            if keys and reg.key not in keys:
                continue
            items.append(reg)
        return items
