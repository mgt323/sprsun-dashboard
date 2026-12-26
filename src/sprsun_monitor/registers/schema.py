"""Canonical Pydantic schema for `config/registers.yaml`."""

from __future__ import annotations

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
        return self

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
