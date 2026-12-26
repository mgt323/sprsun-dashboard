"""Offline comparison engine for two recorded JSONL Modbus dumps."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.recording.recorder import JsonlReader
from sprsun_monitor.registers.codec import decode_int16, decode_register
from sprsun_monitor.registers.schema import RegisterMap

CycleSelector = Literal["first", "last"] | int


def parse_cycle_selector(raw: str) -> CycleSelector:
    """Parse ``"first"``, ``"last"``, or a non-negative cycle integer."""
    norm = raw.strip().lower()
    if norm in ("first", "last"):
        return norm  # type: ignore[return-value]
    try:
        idx = int(norm)
    except ValueError as exc:
        raise ValueError(
            f"Invalid cycle selector {raw!r}: expected 'first', 'last', or a non-negative integer"
        ) from exc
    if idx < 0:
        raise ValueError(f"Cycle index must be >= 0, got {idx}")
    return idx


def extract_snapshot(
    reader: JsonlReader,
    cycle: CycleSelector = "last",
) -> tuple[dict[tuple[FunctionCode, int], int | bool], str]:
    """Extract an address-value map from a JSONL recording for the requested cycle.

    - ``"first"``: first observed non-None value per ``(fc, address)`` (starts at cycle 0).
    - ``"last"``: latest observed non-None value per ``(fc, address)`` across all cycles,
      so a Ctrl+C-interrupted partial final cycle still retains complete coverage from the
      preceding cycle.
    - ``int``: values strictly from frames with ``frame.cycle == cycle``.
    """
    snapshot: dict[tuple[FunctionCode, int], int | bool] = {}
    seen_cycles: set[int] = set()

    for frame in reader.frames:
        if frame.values is None:
            continue
        seen_cycles.add(frame.cycle)
        if isinstance(cycle, int) and frame.cycle != cycle:
            continue
        for offset, value in enumerate(frame.values):
            slot = (frame.fc, frame.address + offset)
            if cycle == "first":
                if slot not in snapshot:
                    snapshot[slot] = value
            else:
                snapshot[slot] = value

    if isinstance(cycle, int):
        label = f"cycle {cycle}"
    elif not seen_cycles:
        label = f"{cycle} (empty)"
    else:
        lo, hi = min(seen_cycles), max(seen_cycles)
        label = f"{cycle} (cycle {lo})" if cycle == "first" else f"{cycle} (up to cycle {hi})"
    return snapshot, label


class CompareEntry(BaseModel):
    """Comparison result for a single shared `(fc, address)` across two dumps."""

    fc: FunctionCode
    address: int
    key: str | None = None
    name: str | None = None
    value_a: int | bool
    value_b: int | bool
    changed: bool
    signed_a: int | None = None
    signed_b: int | None = None
    delta: int | None = None
    decoded_a: str | None = None
    decoded_b: str | None = None


class CompareReport(BaseModel):
    """Structured offline comparison summary between two JSONL dumps."""

    file_a: str
    file_b: str
    note_a: str | None = None
    note_b: str | None = None
    cycle_a: str
    cycle_b: str
    fcs_compared: list[FunctionCode] = Field(default_factory=list)
    shared_count: int = 0
    changed_count: int = 0
    only_in_a_count: int = 0
    only_in_b_count: int = 0
    entries: list[CompareEntry] = Field(default_factory=list)


def _decode_single_or_pair(
    register_map: RegisterMap | None,
    fc: FunctionCode,
    address: int,
    snapshot: dict[tuple[FunctionCode, int], int | bool],
) -> tuple[str | None, str | None, str | None]:
    if register_map is None:
        return None, None, None
    reg = register_map.by_fc_address(fc, address)
    if reg is None:
        return None, None, None
    if reg.register_count == 1 and reg.address == address:
        raw = snapshot.get((fc, address))
        if raw is not None:
            return reg.key, reg.name, decode_register(reg, [raw]).formatted
    elif reg.register_count == 2:
        hi = snapshot.get((fc, reg.address))
        lo = snapshot.get((fc, reg.address + 1))
        if hi is not None and lo is not None:
            return reg.key, reg.name, decode_register(reg, [hi, lo]).formatted
    return reg.key, reg.name, None


def compare_jsonl_files(
    path_a: Path,
    path_b: Path,
    *,
    fc_filter: set[FunctionCode] | None = None,
    cycle_a: CycleSelector = "last",
    cycle_b: CycleSelector = "last",
    register_map: RegisterMap | None = None,
    only_changed: bool = True,
) -> CompareReport:
    """Compare two JSONL dumps at shared `(fc, address)` slots."""
    reader_a = JsonlReader(path_a)
    reader_b = JsonlReader(path_b)
    snap_a, cycle_a_label = extract_snapshot(reader_a, cycle=cycle_a)
    snap_b, cycle_b_label = extract_snapshot(reader_b, cycle=cycle_b)

    if fc_filter:
        snap_a = {k: v for k, v in snap_a.items() if k[0] in fc_filter}
        snap_b = {k: v for k, v in snap_b.items() if k[0] in fc_filter}

    keys_a = set(snap_a.keys())
    keys_b = set(snap_b.keys())
    shared_keys = sorted(keys_a & keys_b, key=lambda item: (int(item[0]), item[1]))
    fcs_compared = sorted({fc for fc, _ in shared_keys}, key=int)

    entries: list[CompareEntry] = []
    changed_count = 0

    for fc, address in shared_keys:
        val_a = snap_a[(fc, address)]
        val_b = snap_b[(fc, address)]
        is_changed = val_a != val_b
        if is_changed:
            changed_count += 1
        if only_changed and not is_changed:
            continue

        signed_a: int | None = None
        signed_b: int | None = None
        delta: int | None = None
        if (
            fc in (FunctionCode.HOLDING_REGISTERS, FunctionCode.INPUT_REGISTERS)
            and isinstance(val_a, int)
            and not isinstance(val_a, bool)
            and isinstance(val_b, int)
            and not isinstance(val_b, bool)
        ):
            signed_a = decode_int16(val_a)
            signed_b = decode_int16(val_b)
            delta = signed_b - signed_a

        key, name, decoded_a = _decode_single_or_pair(register_map, fc, address, snap_a)
        _, _, decoded_b = _decode_single_or_pair(register_map, fc, address, snap_b)

        entries.append(
            CompareEntry(
                fc=fc,
                address=address,
                key=key,
                name=name,
                value_a=val_a,
                value_b=val_b,
                changed=is_changed,
                signed_a=signed_a,
                signed_b=signed_b,
                delta=delta,
                decoded_a=decoded_a,
                decoded_b=decoded_b,
            )
        )

    return CompareReport(
        file_a=str(path_a),
        file_b=str(path_b),
        note_a=reader_a.header.note if reader_a.header else None,
        note_b=reader_b.header.note if reader_b.header else None,
        cycle_a=cycle_a_label,
        cycle_b=cycle_b_label,
        fcs_compared=fcs_compared,
        shared_count=len(shared_keys),
        changed_count=changed_count,
        only_in_a_count=len(keys_a - keys_b),
        only_in_b_count=len(keys_b - keys_a),
        entries=entries,
    )
