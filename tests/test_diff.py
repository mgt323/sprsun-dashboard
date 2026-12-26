"""Tests for LiveDiffEngine baseline caching, signed deltas, ignore filters, and enrichment."""

from __future__ import annotations

from pathlib import Path

from sprsun_monitor.config import ScanRange
from sprsun_monitor.discovery.diff import LiveDiffEngine
from sprsun_monitor.discovery.scanner import ScanOptions
from sprsun_monitor.modbus.replay import MockCarelTransport
from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.registers.loader import load_register_map

_STARTER_MAP = Path(__file__).resolve().parent.parent / "config" / "registers.yaml"


def test_live_diff_detects_negative_temp_and_respects_ignore() -> None:
    reg_map = load_register_map(_STARTER_MAP)
    mock = MockCarelTransport()

    with mock:
        engine = LiveDiffEngine(
            mock,
            [ScanRange(fc=FunctionCode.HOLDING_REGISTERS, start=0, end=50)],
            scan_options=ScanOptions(block_size=10),
            register_map=reg_map,
            ignore_addresses={(FunctionCode.HOLDING_REGISTERS, 20)},  # ignore compressor_freq
        )
        baseline = engine.capture_baseline()
        assert baseline.total_requests > 0
        assert engine.valid_blocks  # cached contiguous blocks

        mock.advance_cycle()
        deltas = engine.poll_once()

    by_addr = {d.address: d for d in deltas}
    assert 20 not in by_addr  # ignored
    assert 2 in by_addr  # outdoor_temp moved from -4.5 C to -4.6 C
    outdoor = by_addr[2]
    assert outdoor.key == "outdoor_temp"
    assert outdoor.signed_int16 == -46
    assert outdoor.scaled_tenth == -4.6
    assert outdoor.delta == -1
    assert outdoor.decoded_str == "-4.6 °C"
