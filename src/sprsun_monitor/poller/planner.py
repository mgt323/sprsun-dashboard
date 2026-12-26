"""Unified tier batch planner merging RegisterDef and RawBlockDef spans."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from pydantic import BaseModel, Field

from sprsun_monitor.discovery.reader import plan_contiguous_batches
from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.registers.schema import PollTier, RawBlockDef, RegisterDef, RegisterMap


class RawBlockSlice(BaseModel):
    """Maps a slice of a `MergedBatch` back onto its parent `RawBlockDef`."""

    block_key: str
    block_offset: int
    batch_offset: int
    count: int


class MergedBatch(BaseModel):
    """Single Modbus read request covering decoded registers and/or raw block slices."""

    fc: FunctionCode
    start: int
    count: int
    registers: list[RegisterDef] = Field(default_factory=list)
    raw_slices: list[RawBlockSlice] = Field(default_factory=list)


def bits_to_mask(bits: Sequence[bool]) -> int:
    """Pack a sequence of boolean bits into an integer where bit `i` = `bits[i]`."""
    mask = 0
    for idx, bit in enumerate(bits):
        if bit:
            mask |= 1 << idx
    return mask


def _split_span(start: int, count: int, max_block_size: int) -> list[tuple[int, int]]:
    if count <= max_block_size:
        return [(start, count)]
    chunks: list[tuple[int, int]] = []
    pos = start
    end = start + count
    while pos < end:
        chunk_count = min(max_block_size, end - pos)
        chunks.append((pos, chunk_count))
        pos += chunk_count
    return chunks


def _merge_spans(
    spans: Sequence[tuple[int, int]],
    *,
    max_block_size: int,
    max_gap: int,
) -> list[tuple[int, int]]:
    if not spans:
        return []
    ordered = sorted(spans, key=lambda s: (s[0], s[1]))
    merged: list[tuple[int, int]] = []
    cur_start, cur_end = ordered[0]
    for start, end in ordered[1:]:
        gap = start - cur_end
        if gap <= max_gap and (max(cur_end, end) - cur_start) <= max_block_size:
            cur_end = max(cur_end, end)
        else:
            merged.append((cur_start, cur_end))
            cur_start, cur_end = start, end
    merged.append((cur_start, cur_end))
    return merged


def plan_tier_batches(
    reg_map: RegisterMap,
    tier: PollTier,
    *,
    max_block_size: int = 36,
    max_gap: int = 6,
    include_registers: bool = True,
) -> list[MergedBatch]:
    """Plan minimal read-only Modbus batches for `tier` from `reg_map`.

    - When ``include_registers=True``, unions `RegisterDef` batches (via
      `plan_contiguous_batches`) with `RawBlockDef` spans for the same `(tier, fc)`.
    - When ``include_registers=False``, plans `RawBlockDef` spans only (used by the
      slow loop so frozen `FC03 182..187` registers are excluded).
    - Uniformly splits spans exceeding `max_block_size` across all FCs.
    """
    if max_block_size < 1:
        raise ValueError(f"max_block_size must be >= 1, got {max_block_size}")

    tier_blocks = reg_map.raw_blocks_for_tier(tier)
    tier_regs = reg_map.registers_for_tier(tier) if include_registers else []

    by_fc_spans: dict[FunctionCode, list[tuple[int, int]]] = {}
    by_fc_regs: dict[FunctionCode, list[RegisterDef]] = {}
    by_fc_blocks: dict[FunctionCode, list[RawBlockDef]] = {}

    if tier_regs:
        for reg_batch in plan_contiguous_batches(
            tier_regs, max_block_size=max_block_size, max_gap=max_gap
        ):
            by_fc_spans.setdefault(reg_batch.fc, []).append(
                (reg_batch.start, reg_batch.start + reg_batch.count)
            )
        for reg in tier_regs:
            by_fc_regs.setdefault(reg.fc, []).append(reg)

    for block in tier_blocks:
        by_fc_blocks.setdefault(block.fc, []).append(block)
        for chunk_start, chunk_count in _split_span(block.start, block.count, max_block_size):
            by_fc_spans.setdefault(block.fc, []).append((chunk_start, chunk_start + chunk_count))

    batches: list[MergedBatch] = []
    for fc in sorted(by_fc_spans.keys(), key=int):
        spans = _merge_spans(
            by_fc_spans[fc],
            max_block_size=max_block_size,
            max_gap=max_gap,
        )
        fc_regs = by_fc_regs.get(fc, [])
        fc_blocks = by_fc_blocks.get(fc, [])

        for span_start, span_end in spans:
            span_count = span_end - span_start
            attached_regs = [
                reg
                for reg in fc_regs
                if reg.address >= span_start and (reg.address + reg.register_count) <= span_end
            ]
            attached_regs.sort(key=lambda r: r.address)

            raw_slices: list[RawBlockSlice] = []
            for block in fc_blocks:
                blk_end = block.start + block.count
                ov_start = max(span_start, block.start)
                ov_end = min(span_end, blk_end)
                if ov_start < ov_end:
                    raw_slices.append(
                        RawBlockSlice(
                            block_key=block.key,
                            block_offset=ov_start - block.start,
                            batch_offset=ov_start - span_start,
                            count=ov_end - ov_start,
                        )
                    )

            batches.append(
                MergedBatch(
                    fc=fc,
                    start=span_start,
                    count=span_count,
                    registers=attached_regs,
                    raw_slices=raw_slices,
                )
            )

    return batches


def reassemble_raw_blocks(
    batches: Sequence[MergedBatch],
    raw_results: Mapping[tuple[FunctionCode, int, int], Sequence[int | bool]],
    block_defs: Sequence[RawBlockDef],
) -> dict[str, list[int] | list[bool]]:
    """Reassemble full contiguous raw block arrays from potentially split batch results."""
    defs_by_key = {b.key: b for b in block_defs}
    buffers: dict[str, list[int | bool | None]] = {
        b.key: [None] * b.count for b in block_defs
    }

    for batch in batches:
        key = (batch.fc, batch.start, batch.count)
        values = raw_results.get(key)
        if values is None:
            continue
        for sl in batch.raw_slices:
            buf = buffers.get(sl.block_key)
            if buf is None:
                continue
            for idx in range(sl.count):
                buf[sl.block_offset + idx] = values[sl.batch_offset + idx]

    assembled: dict[str, list[int] | list[bool]] = {}
    for block_key, buf in buffers.items():
        if any(item is None for item in buf):
            continue
        bdef = defs_by_key[block_key]
        if bdef.fc in (FunctionCode.COILS, FunctionCode.DISCRETE_INPUTS):
            assembled[block_key] = [bool(v) for v in buf]
        else:
            assembled[block_key] = [int(v) for v in buf]  # type: ignore[arg-type]
    return assembled
