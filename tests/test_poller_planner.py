"""Unit tests for the unified tier batch planner, raw block reassembly, and bitmasks."""

from __future__ import annotations

from pathlib import Path

from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.poller.planner import bits_to_mask, plan_tier_batches, reassemble_raw_blocks
from sprsun_monitor.registers.loader import load_register_map
from sprsun_monitor.registers.schema import PollTier, RegisterMap


def test_fast_tier_plan_merges_to_exact_five_requests_on_live_config() -> None:
    reg_map = load_register_map(Path("config/registers.yaml"))
    batches = plan_tier_batches(reg_map, PollTier.FAST, include_registers=True)
    specs = [(b.fc, b.start, b.count) for b in batches]

    assert specs == [
        (FunctionCode.DISCRETE_INPUTS, 0, 15),
        (FunctionCode.DISCRETE_INPUTS, 178, 9),
        (FunctionCode.HOLDING_REGISTERS, 188, 30),
        (FunctionCode.HOLDING_REGISTERS, 309, 1),
        (FunctionCode.HOLDING_REGISTERS, 333, 3),
    ]
    # Verify raw slices attach cleanly to the merged FC02 batches.
    assert [s.block_key for s in batches[0].raw_slices] == ["raw_fc02_io_0_14"]
    assert [s.block_key for s in batches[1].raw_slices] == ["raw_fc02_status_178_186"]


def test_slow_tier_splits_uniformly_and_excludes_frozen_rtc(
    fw2325_mock_register_map: RegisterMap,
) -> None:
    batches = plan_tier_batches(
        fw2325_mock_register_map,
        PollTier.SLOW,
        max_block_size=36,
        max_gap=6,
        include_registers=False,
    )
    specs = [(b.fc, b.start, b.count) for b in batches]
    assert specs == [
        (FunctionCode.COILS, 0, 36),
        (FunctionCode.COILS, 36, 24),
        (FunctionCode.HOLDING_REGISTERS, 0, 36),
        (FunctionCode.HOLDING_REGISTERS, 36, 15),
        (FunctionCode.HOLDING_REGISTERS, 325, 5),
    ]
    # Reassemble split raw blocks back into contiguous arrays.
    raw_results: dict[tuple[FunctionCode, int, int], list[int] | list[bool]] = {
        (FunctionCode.COILS, 0, 36): [i % 2 == 0 for i in range(36)],
        (FunctionCode.COILS, 36, 24): [i % 3 == 0 for i in range(24)],
        (FunctionCode.HOLDING_REGISTERS, 0, 36): list(range(36)),
        (FunctionCode.HOLDING_REGISTERS, 36, 15): list(range(36, 51)),
        (FunctionCode.HOLDING_REGISTERS, 325, 5): [10, 20, 30, 2325, 1],
    }
    assembled = reassemble_raw_blocks(
        batches,
        raw_results,
        fw2325_mock_register_map.raw_blocks_for_tier(PollTier.SLOW),
    )
    assert len(assembled["raw_fc01_coils_0_59"]) == 60
    assert assembled["raw_fc03_config_0_50"] == list(range(51))
    assert assembled["raw_fc03_fw_325_329"] == [10, 20, 30, 2325, 1]


def test_bits_to_mask() -> None:
    assert bits_to_mask([]) == 0
    assert bits_to_mask([True, False, True, False, False, False, False, False, True, True]) == (
        (1 << 0) | (1 << 2) | (1 << 8) | (1 << 9)
    )
