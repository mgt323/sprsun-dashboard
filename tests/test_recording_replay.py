"""Tests for JSONL recording, crash tolerance (missing footer), and deterministic replay."""

from __future__ import annotations

from pathlib import Path

from sprsun_monitor.discovery.reader import RegisterReader
from sprsun_monitor.modbus.replay import MockCarelTransport, ReplayTransport
from sprsun_monitor.recording.format import TargetInfo
from sprsun_monitor.recording.recorder import JsonlReader, JsonlRecorder, RecordingTransport
from sprsun_monitor.registers.loader import load_register_map

_STARTER_MAP = Path(__file__).resolve().parent.parent / "config" / "registers.yaml"


def test_record_and_replay_roundtrip_with_metadata(tmp_path: Path) -> None:
    reg_map = load_register_map(_STARTER_MAP)
    dump_file = tmp_path / "session.jsonl"
    target = TargetInfo(
        host="mock",
        port=0,
        unit_id=1,
        framer="tcp",
        transport_kind="mock",
    )

    with (
        JsonlRecorder(
            dump_file,
            target,
            note="DHW heating check",
            panel_readings={"supply_c": "38.5", "power_kw": "1.9"},
            registers_map=str(_STARTER_MAP),
        ) as recorder,
        MockCarelTransport() as mock,
    ):
        wrapped = RecordingTransport(mock, recorder)
        reader = RegisterReader(wrapped)
        reader.read(reg_map.registers)
        wrapped.advance_cycle()
        reader.read(reg_map.registers)

    with ReplayTransport(dump_file) as rtx:
        assert rtx.header is not None
        assert rtx.header.note == "DHW heating check"
        assert rtx.header.panel_readings == {"supply_c": "38.5", "power_kw": "1.9"}
        assert rtx.cycle_count == 2
        assert not rtx.warnings

        report_c0 = RegisterReader(rtx).read(reg_map.registers)
        supply_c0 = next(r for r in report_c0.readings if r.key == "supply_water_temp")
        assert supply_c0.value == 38.5

        rtx.advance_cycle()
        report_c1 = RegisterReader(rtx).read(reg_map.registers)
        supply_c1 = next(r for r in report_c1.readings if r.key == "supply_water_temp")
        assert supply_c1.value == 38.7


def test_reader_tolerates_interrupted_recording_without_footer(tmp_path: Path) -> None:
    reg_map = load_register_map(_STARTER_MAP)
    dump_file = tmp_path / "interrupted.jsonl"
    target = TargetInfo(host="mock", port=0, unit_id=1, framer="tcp", transport_kind="mock")

    with JsonlRecorder(dump_file, target) as recorder, MockCarelTransport() as mock:
        RegisterReader(RecordingTransport(mock, recorder)).read(reg_map.registers[:2])

    # Remove the trailing footer line and append a truncated JSON line to simulate Ctrl+C crash.
    lines = dump_file.read_text(encoding="utf-8").splitlines()
    dump_file.write_text("\n".join(lines[:-1] + ['{"type": "frame", "seq": 99']), encoding="utf-8")

    jr = JsonlReader(dump_file)
    assert jr.header is not None
    assert jr.footer is None
    assert len(jr.frames) >= 1
    assert any("corrupt JSON" in w for w in jr.warnings)
    assert any("Missing session footer" in w for w in jr.warnings)
