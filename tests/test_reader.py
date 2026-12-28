"""Tests for compact RegisterReader batch coalescing, fallback, and FW 2325 replay."""

from __future__ import annotations

from pathlib import Path

from sprsun_monitor.discovery.reader import RegisterReader, plan_contiguous_batches
from sprsun_monitor.modbus.replay import ReplayTransport
from sprsun_monitor.modbus.types import FunctionCode, ReadResult
from sprsun_monitor.recording.format import TargetInfo
from sprsun_monitor.recording.recorder import JsonlRecorder
from sprsun_monitor.registers.loader import load_register_map

_LIVE_MAP = Path(__file__).resolve().parent.parent / "config" / "registers.yaml"


def test_compact_batch_plan_for_fw2325_register_map() -> None:
    reg_map = load_register_map(_LIVE_MAP)
    batches = plan_contiguous_batches(reg_map.registers, max_block_size=36, max_gap=6)
    summary = [(b.fc, b.start, b.start + b.count - 1) for b in batches]

    # Coalesce into compact FC01/FC02/FC03 blocks without FC04 or large holes.
    assert summary == [
        (FunctionCode.COILS, 1, 2),
        (FunctionCode.COILS, 38, 52),
        (FunctionCode.COILS, 109, 109),
        (FunctionCode.DISCRETE_INPUTS, 0, 11),
        (FunctionCode.DISCRETE_INPUTS, 178, 183),
        (FunctionCode.HOLDING_REGISTERS, 0, 15),
        (FunctionCode.HOLDING_REGISTERS, 28, 29),
        (FunctionCode.HOLDING_REGISTERS, 182, 217),
        (FunctionCode.HOLDING_REGISTERS, 218, 253),
        (FunctionCode.HOLDING_REGISTERS, 254, 261),
        (FunctionCode.HOLDING_REGISTERS, 276, 296),
        (FunctionCode.HOLDING_REGISTERS, 309, 309),
        (FunctionCode.HOLDING_REGISTERS, 325, 338),
        (FunctionCode.HOLDING_REGISTERS, 432, 459),
        (FunctionCode.HOLDING_REGISTERS, 471, 476),
        (FunctionCode.HOLDING_REGISTERS, 488, 488),
    ]
    assert all(fc != FunctionCode.INPUT_REGISTERS for fc, _, _ in summary)

    # Active telemetry only (fast + medium tiers) coalesces 188..217, 309, 333..335, 488 + FC02.
    active_regs = [r for r in reg_map.registers if r.poll_tier.value in ("fast", "medium")]
    active_batches = plan_contiguous_batches(active_regs, max_block_size=36, max_gap=6)
    active_summary = [(b.fc, b.start, b.start + b.count - 1) for b in active_batches]
    assert active_summary == [
        (FunctionCode.DISCRETE_INPUTS, 0, 11),
        (FunctionCode.DISCRETE_INPUTS, 178, 183),
        (FunctionCode.HOLDING_REGISTERS, 188, 217),
        (FunctionCode.HOLDING_REGISTERS, 309, 309),
        (FunctionCode.HOLDING_REGISTERS, 333, 335),
        (FunctionCode.HOLDING_REGISTERS, 488, 488),
    ]


def test_reader_falls_back_cleanly_on_partial_replay_fixture(tmp_path: Path) -> None:
    """Verify RegisterReader decodes active 188..211 even when 182..187 and 217 are absent."""
    reg_map = load_register_map(_LIVE_MAP)
    dump = tmp_path / "partial_188_216.jsonl"
    target = TargetInfo(host="mock", port=0, unit_id=1, framer="tcp", transport_kind="mock")

    # Values matching realistic FW 2325 active heating snapshot (188..216).
    vals_188_216 = [
        286,  # 188 inlet_temp = 28.6 C
        342,  # 189 outlet_temp = 34.2 C
        57,  # 190 outdoor_temp = 5.7 C
        637,  # 191 discharge_gas_temp = 63.7 C
        65533,  # 192 suction_gas_temp = -0.3 C
        203,  # 193 discharge_pressure = 20.3 bar
        69,  # 194 suction_pressure = 6.9 bar
        311,  # 195 hot_water_temp = 31.1 C
        6,  # 196 coil_temp = 0.6 C
        557,  # 197 fan_output_pct = 55.7 %
        1000,  # 198 pump_output_pct = 100.0 %
        450,  # 199 dc_fan1_output_rpm = 450 rpm
        0,  # 200 dc_fan1_feedback_rpm = 0 rpm
        450,  # 201 dc_fan2_output_rpm = 450 rpm
        445,  # 202 dc_fan2_feedback_rpm = 445 rpm
        454,  # 203 compressor_required_capacity_pct = 45.4 %
        454,  # 204 compressor_actual_capacity_pct = 45.4 %
        495,  # 205 compressor_actual_speed_rps = 49.5 rps
        65526,  # 206 evaporation_temp = -1.0 C
        278,  # 207 unknown_eev_or_ctrl_207 = 278
        298,  # 208 drive_temp_candidate = 29.8 C
        0,  # 209
        1,  # 210
        7,  # 211 suction_superheat = 0.7 K
        1,
        5,
        30,
        1,
        286,  # 212..216
    ]
    with JsonlRecorder(dump, target, note="Synthetic FW 2325 check") as rec:
        rec.record(
            ReadResult(
                fc=FunctionCode.HOLDING_REGISTERS,
                address=188,
                count=len(vals_188_216),
                values=vals_188_216,
            )
        )

    fc3_regs = [r for r in reg_map.registers if r.fc == FunctionCode.HOLDING_REGISTERS]
    with ReplayTransport(dump) as rtx:
        report = RegisterReader(rtx).read(fc3_regs)

    by_key = {r.key: r for r in report.readings}
    assert by_key["inlet_temp"].formatted == "28.6 °C"
    assert by_key["outlet_temp"].formatted == "34.2 °C"
    assert by_key["suction_gas_temp"].formatted == "-0.3 °C"
    assert by_key["evaporation_temp"].formatted == "-1.0 °C"
    assert by_key["suction_superheat"].formatted == "0.7 K"
    assert by_key["pump_output_pct"].formatted == "100.0 %"
    assert by_key["compressor_actual_speed_rps"].formatted == "49.5 rps"
    assert by_key["drive_temp_candidate"].formatted == "29.8 K"
    assert "rtc_year" in report.errors
    assert "unit_status_candidate" in report.errors
