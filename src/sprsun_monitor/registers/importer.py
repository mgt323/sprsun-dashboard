"""CSV importer to seed `registers.yaml` from community Carel/SPRSUN tables."""

from __future__ import annotations

import csv
import re
from pathlib import Path

from pydantic import BaseModel, Field

from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.registers.schema import DataType, DeviceMetadata, RegisterDef, RegisterMap

_SLUG_RE = re.compile(r"[^a-z0-9]+")


class ImportReport(BaseModel):
    """Result summary from importing a community register CSV."""

    register_map: RegisterMap
    imported_count: int = 0
    preserved_verified_count: int = 0
    skipped_rows: list[str] = Field(default_factory=list)


def _slugify(name: str, fallback: str) -> str:
    slug = _SLUG_RE.sub("_", name.strip().lower()).strip("_")
    if not slug:
        return fallback
    if not slug[0].isalpha():
        slug = f"reg_{slug}"
    return slug


def _pick_column(row: dict[str, str], candidates: tuple[str, ...]) -> str:
    for col in candidates:
        val = row.get(col, "").strip()
        if val:
            return val
    return ""


def _infer_fc(raw: str) -> FunctionCode:
    norm = raw.strip().lower()
    if any(tok in norm for tok in ("coil", "fc01", "fc1", "01", "bit")) and "discrete" not in norm:
        return FunctionCode.COILS
    if any(tok in norm for tok in ("discrete", "fc02", "fc2", "02", "binary_in")):
        return FunctionCode.DISCRETE_INPUTS
    if any(tok in norm for tok in ("input", "fc04", "fc4", "04")) and "holding" not in norm:
        return FunctionCode.INPUT_REGISTERS
    return FunctionCode.HOLDING_REGISTERS


def _infer_data_type(fc: FunctionCode, raw_type: str, name: str, unit: str) -> DataType:
    if fc in (FunctionCode.COILS, FunctionCode.DISCRETE_INPUTS):
        return DataType.BOOL
    norm = raw_type.strip().lower()
    if "float" in norm:
        return DataType.FLOAT32
    if "uint32" in norm or "u32" in norm or "dword" in norm:
        return DataType.UINT32
    if "int32" in norm or "i32" in norm or "s32" in norm:
        return DataType.INT32
    if "bitmask" in norm or "mask" in norm:
        return DataType.BITMASK
    if "enum" in norm:
        return DataType.ENUM
    if any(tok in norm for tok in ("int16", "i16", "s16", "signed")):
        return DataType.INT16
    if any(tok in norm for tok in ("uint16", "u16", "unsigned", "word")):
        return DataType.UINT16
    # Default heuristic: temperatures on Carel can go negative -> signed int16
    if "temp" in name.lower() or "°c" in unit.lower() or "℃" in unit:
        return DataType.INT16
    return DataType.UINT16


def _infer_group(name: str, fc: FunctionCode) -> str:
    low = name.lower()
    if any(tok in low for tok in ("alarm", "fault", "error")):
        return "alarms"
    if any(tok in low for tok in ("heater", "crankcase", "drip")):
        return "heaters"
    if any(
        tok in low for tok in ("temp", "suction", "discharge", "dhw", "outdoor", "supply", "return")
    ):
        return "temperatures"
    if any(
        tok in low
        for tok in (
            "motor",
            "dc bus",
            "dcbus",
            "power",
            "watt",
            "kwh",
            "energy",
            "current",
            "voltage",
        )
    ):
        return "power_inverter"
    if any(tok in low for tok in ("comp", "freq", "fan", "rpm", "hz")):
        return "compressor_fan"
    if fc in (FunctionCode.COILS, FunctionCode.DISCRETE_INPUTS):
        return "states_coils"
    return "general"


def _parse_float(raw: str, default: float = 1.0) -> float:
    if not raw:
        return default
    cleaned = raw.strip().replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return default


def import_csv_to_register_map(
    csv_path: Path,
    *,
    source: str = "remcovn/ha-sprsun-modbus",
    address_offset: int = 0,
    existing: RegisterMap | None = None,
) -> ImportReport:
    """Import candidate registers from a CSV file, always forcing `verified=False`.

    When `existing` is supplied, any entries already marked `verified=True` are preserved
    without being overwritten or overlapped.
    """
    text = csv_path.read_text(encoding="utf-8-sig")
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel

    reader = csv.DictReader(text.splitlines(), dialect=dialect)

    registers: list[RegisterDef] = []
    seen_keys: set[str] = set()
    occupied: set[tuple[FunctionCode, int]] = set()
    preserved_count = 0
    skipped: list[str] = []

    if existing is not None:
        for reg in existing.registers:
            if reg.verified:
                registers.append(reg)
                seen_keys.add(reg.key)
                for off in range(reg.register_count):
                    occupied.add((reg.fc, reg.address + off))
                preserved_count += 1

    imported_count = 0
    for row_idx, raw_row in enumerate(reader, start=2):
        row = {
            (k or "").strip().lower().replace(" ", "_"): (v or "").strip()
            for k, v in raw_row.items()
            if k is not None
        }
        addr_str = _pick_column(
            row, ("address", "register", "reg", "addr", "modbus_address", "offset")
        )
        name = _pick_column(row, ("name", "description", "parameter", "label", "signal"))
        if not addr_str or not name:
            skipped.append(f"Row {row_idx}: missing address or name")
            continue

        try:
            doc_addr = int(addr_str, 0)
        except ValueError:
            skipped.append(f"Row {row_idx}: non-integer address {addr_str!r}")
            continue

        address = doc_addr + address_offset
        if not (0 <= address <= 65535):
            skipped.append(
                f"Row {row_idx}: address {address} out of range after offset {address_offset}"
            )
            continue

        fc_raw = _pick_column(
            row, ("fc", "function", "function_code", "type", "register_type", "table")
        )
        fc = _infer_fc(fc_raw)
        unit = _pick_column(row, ("unit", "units", "uom")) or None
        raw_type = _pick_column(row, ("data_type", "datatype", "format", "signed", "encoding"))
        data_type = _infer_data_type(fc, raw_type, name, unit or "")
        scale = _parse_float(
            _pick_column(row, ("scale", "factor", "multiplier", "scaling")), default=1.0
        )
        notes = _pick_column(row, ("notes", "comment", "comments", "remarks")) or None

        reg_count = 2 if data_type in (DataType.UINT32, DataType.INT32, DataType.FLOAT32) else 1
        if any((fc, address + off) in occupied for off in range(reg_count)):
            skipped.append(
                f"Row {row_idx}: overlaps existing/verified FC{fc:02d}@{address} ({name})"
            )
            continue

        base_key = _slugify(name, fallback=f"fc{fc}_{address}")
        key = base_key
        suffix = 2
        while key in seen_keys:
            key = f"{base_key}_{suffix}"
            suffix += 1

        reg = RegisterDef(
            key=key,
            name=name,
            fc=fc,
            address=address,
            doc_address=doc_addr if address_offset != 0 else None,
            data_type=data_type,
            scale=scale,
            unit=unit,
            group=_infer_group(name, fc),
            verified=False,
            source=source,
            notes=notes,
        )
        registers.append(reg)
        seen_keys.add(key)
        for off in range(reg_count):
            occupied.add((fc, address + off))
        imported_count += 1

    device = existing.device if existing is not None else DeviceMetadata()
    raw_blocks = list(existing.raw_blocks) if existing is not None else []
    result_map = RegisterMap(
        schema_version=1,
        device=device,
        registers=registers,
        raw_blocks=raw_blocks,
    )
    return ImportReport(
        register_map=result_map,
        imported_count=imported_count,
        preserved_verified_count=preserved_count,
        skipped_rows=skipped,
    )
