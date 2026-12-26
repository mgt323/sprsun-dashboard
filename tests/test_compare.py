"""Unit tests for offline JSONL comparison engine (FC01, FC02, FC03, cycle selection)."""

from __future__ import annotations

from pathlib import Path

import pytest

from sprsun_monitor.discovery.compare import compare_jsonl_files, parse_cycle_selector
from sprsun_monitor.modbus.types import FunctionCode, ReadResult
from sprsun_monitor.recording.format import TargetInfo
from sprsun_monitor.recording.recorder import JsonlRecorder
from sprsun_monitor.registers.schema import RegisterMap


def _write_dump(
    path: Path,
    frames: list[tuple[int, FunctionCode, int, list[int] | list[bool]]],
    *,
    note: str | None = None,
) -> None:
    target = TargetInfo(host="mock", port=0, unit_id=1, framer="tcp", transport_kind="mock")
    with JsonlRecorder(path, target, note=note) as rec:
        for cycle, fc, addr, vals in frames:
            rec.record(
                ReadResult(fc=fc, address=addr, count=len(vals), values=vals, latency_ms=1.0),
                cycle=cycle,
            )


def test_parse_cycle_selector() -> None:
    assert parse_cycle_selector("first") == "first"
    assert parse_cycle_selector("LAST") == "last"
    assert parse_cycle_selector("3") == 3
    with pytest.raises(ValueError):
        parse_cycle_selector("-1")
    with pytest.raises(ValueError):
        parse_cycle_selector("middle")


def test_compare_fc01_and_fc02_bits_with_partial_last_cycle(tmp_path: Path) -> None:
    file_a = tmp_path / "running.jsonl"
    file_b = tmp_path / "stopped.jsonl"

    _write_dump(
        file_a,
        [
            (0, FunctionCode.COILS, 0, [True, True, False, True]),
            (0, FunctionCode.DISCRETE_INPUTS, 0, [True, False, True, True]),
        ],
        note="running",
    )
    # File B has cycle 0 complete (bits 0..3) and cycle 1 interrupted after bits 0..1.
    _write_dump(
        file_b,
        [
            (0, FunctionCode.COILS, 0, [True, False, False, False]),
            (0, FunctionCode.DISCRETE_INPUTS, 0, [True, True, False, True]),
            (1, FunctionCode.COILS, 0, [False, False]),
            (1, FunctionCode.DISCRETE_INPUTS, 0, [False, True]),
        ],
        note="stopped",
    )

    # Default cycle="last" coalesces cycle 1 updates onto cycle 0 so bits 2..3 are retained.
    rep_last = compare_jsonl_files(file_a, file_b, fc_filter={FunctionCode.DISCRETE_INPUTS})
    assert rep_last.shared_count == 4
    assert rep_last.changed_count == 3
    changed_addrs = [(e.address, e.value_a, e.value_b) for e in rep_last.entries]
    assert changed_addrs == [
        (0, True, False),
        (1, False, True),
        (2, True, False),
    ]

    # Cycle="first" uses cycle 0 of file_b (bit 0 still True, only bits 1 and 2 changed).
    rep_first = compare_jsonl_files(
        file_a,
        file_b,
        fc_filter={FunctionCode.DISCRETE_INPUTS},
        cycle_b="first",
    )
    assert [(e.address, e.value_a, e.value_b) for e in rep_first.entries] == [
        (1, False, True),
        (2, True, False),
    ]

    # FC01 coils work identically.
    rep_fc1 = compare_jsonl_files(file_a, file_b, fc_filter={FunctionCode.COILS})
    assert [(e.address, e.value_a, e.value_b) for e in rep_fc1.entries] == [
        (0, True, False),
        (1, True, False),
        (3, True, False),
    ]


def test_compare_fc03_signed_int16_delta_and_enrichment(
    tmp_path: Path,
    mock_register_map: RegisterMap,
) -> None:
    file_a = tmp_path / "a.jsonl"
    file_b = tmp_path / "b.jsonl"
    # addr 0: 385 -> 360 (-25); addr 1: 332 -> 332 (unchanged); addr 2: -45 (65491) -> -50 (65486)
    _write_dump(file_a, [(0, FunctionCode.HOLDING_REGISTERS, 0, [385, 332, 65491])])
    _write_dump(file_b, [(0, FunctionCode.HOLDING_REGISTERS, 0, [360, 332, 65486])])

    rep = compare_jsonl_files(file_a, file_b, register_map=mock_register_map)
    assert rep.shared_count == 3
    assert rep.changed_count == 2
    by_addr = {e.address: e for e in rep.entries}
    assert by_addr[0].key == "supply_water_temp"
    assert by_addr[0].delta == -25
    assert by_addr[0].decoded_a == "38.5 °C"
    assert by_addr[0].decoded_b == "36.0 °C"
    assert by_addr[2].signed_a == -45
    assert by_addr[2].signed_b == -50
    assert by_addr[2].delta == -5
