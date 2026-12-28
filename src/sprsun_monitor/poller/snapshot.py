"""Slow-tier configuration snapshot fingerprinting and change detection."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.registers.schema import PollTier, RawBlockDef, RegisterMap

DEFAULT_IGNORED_DIFF_ADDRESSES: frozenset[str] = frozenset(
    {
        "fc3:18",
        "fc3:19",
        "fc3:182",
        "fc3:183",
        "fc3:184",
        "fc3:185",
        "fc3:186",
        "fc3:187",
    }
)


class SnapshotDecision(BaseModel):
    """Decision returned by `SlowSnapshotTracker.evaluate`."""

    should_persist: bool
    reason: Literal["startup", "changed", "audit"] | None = None
    fingerprint: str
    diff: dict[str, dict[str, int | bool]] = Field(default_factory=dict)


def canonical_fingerprint(
    blocks: Mapping[str, Sequence[int | bool]],
    *,
    raw_block_defs: Sequence[RawBlockDef] | None = None,
    ignored_addresses: frozenset[str] = frozenset(),
) -> str:
    """Compute a deterministic SHA-256 hex digest over sorted raw block keys and values.

    When ``raw_block_defs`` and ``ignored_addresses`` are provided, volatile registers
    are masked to ``None`` in the hashed representation while remaining intact in storage.
    """
    defs_by_key = {b.key: b for b in raw_block_defs} if raw_block_defs is not None else {}
    normalized: dict[str, list[int | bool | None]] = {}
    for key in sorted(blocks.keys()):
        raw_vals = list(blocks[key])
        bdef = defs_by_key.get(key)
        if bdef is not None and ignored_addresses:
            normalized[key] = [
                None if f"fc{int(bdef.fc)}:{bdef.start + idx}" in ignored_addresses else val
                for idx, val in enumerate(raw_vals)
            ]
        else:
            normalized[key] = raw_vals
    payload = json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def compute_diff(
    prev_blocks: Mapping[str, Sequence[int | bool]],
    curr_blocks: Mapping[str, Sequence[int | bool]],
    raw_block_defs: Sequence[RawBlockDef],
    *,
    ignored_addresses: frozenset[str] = frozenset(),
    overlap_only: bool = False,
) -> dict[str, dict[str, int | bool]]:
    """Compute address-level diff keyed by ``fc{fc}:{addr}`` with ``old``/``new`` values."""
    defs_by_key = {b.key: b for b in raw_block_defs}
    diff: dict[str, dict[str, int | bool]] = {}

    for block_key in sorted(curr_blocks.keys()):
        bdef = defs_by_key.get(block_key)
        if bdef is None:
            continue
        prev_vals = prev_blocks.get(block_key)
        curr_vals = curr_blocks[block_key]
        if prev_vals is None:
            if overlap_only:
                continue
            for idx, new_val in enumerate(curr_vals):
                addr_key = f"fc{int(bdef.fc)}:{bdef.start + idx}"
                if addr_key in ignored_addresses:
                    continue
                diff[addr_key] = {"new": new_val}
            continue
        if len(prev_vals) != len(curr_vals):
            for idx, new_val in enumerate(curr_vals):
                addr_key = f"fc{int(bdef.fc)}:{bdef.start + idx}"
                if addr_key in ignored_addresses:
                    continue
                entry: dict[str, int | bool] = {"new": new_val}
                if idx < len(prev_vals):
                    entry["old"] = prev_vals[idx]
                diff[addr_key] = entry
            continue
        for idx, (old_val, new_val) in enumerate(zip(prev_vals, curr_vals, strict=True)):
            if old_val != new_val:
                addr_key = f"fc{int(bdef.fc)}:{bdef.start + idx}"
                if addr_key in ignored_addresses:
                    continue
                diff[addr_key] = {"old": old_val, "new": new_val}

    return diff


def build_address_lookup(
    blocks: Mapping[str, Sequence[int | bool]],
    reg_map: RegisterMap,
) -> tuple[dict[tuple[FunctionCode, int], int | bool], list[str]]:
    """Expand slow-tier snapshot blocks into a `(fc, address) -> raw_value` lookup map."""
    lookup: dict[tuple[FunctionCode, int], int | bool] = {}
    missing_blocks: list[str] = []

    for bdef in reg_map.raw_blocks_for_tier(PollTier.SLOW):
        vals = blocks.get(bdef.key)
        if vals is None or len(vals) < bdef.count:
            missing_blocks.append(bdef.key)
            continue
        for idx in range(bdef.count):
            lookup[(bdef.fc, bdef.start + idx)] = vals[idx]

    return lookup, missing_blocks


class SlowSnapshotTracker:
    """Tracks the baseline slow configuration snapshot for deduplication and daily audits."""

    def __init__(
        self,
        raw_block_defs: Sequence[RawBlockDef],
        *,
        ignored_addresses: frozenset[str] = DEFAULT_IGNORED_DIFF_ADDRESSES,
    ) -> None:
        self._raw_block_defs = list(raw_block_defs)
        self._ignored_addresses = ignored_addresses
        self._last_ts: datetime | None = None
        self._last_fingerprint: str | None = None
        self._last_blocks: dict[str, list[int] | list[bool]] | None = None

    @property
    def last_blocks(self) -> dict[str, list[int] | list[bool]] | None:
        """Return a shallow copy of the latest tracked slow blocks, or None if unseeded."""
        if self._last_blocks is None:
            return None
        return {k: list(v) for k, v in self._last_blocks.items()}  # type: ignore[misc]

    def seed(
        self,
        ts: datetime,
        fingerprint: str,
        blocks: Mapping[str, Sequence[int | bool]],
    ) -> None:
        """Seed baseline state from persisted storage across restarts."""
        self._last_ts = ts
        self._last_blocks = {
            key: [bool(v) if isinstance(v, bool) else int(v) for v in vals]  # type: ignore[misc]
            for key, vals in blocks.items()
        }
        self._last_fingerprint = canonical_fingerprint(
            self._last_blocks,
            raw_block_defs=self._raw_block_defs,
            ignored_addresses=self._ignored_addresses,
        )

    def evaluate(
        self,
        ts: datetime,
        blocks: Mapping[str, Sequence[int | bool]],
        *,
        audit_interval_s: float = 86400.0,
    ) -> SnapshotDecision:
        """Decide whether a slow snapshot should be persisted."""
        fp = canonical_fingerprint(
            blocks,
            raw_block_defs=self._raw_block_defs,
            ignored_addresses=self._ignored_addresses,
        )

        if self._last_fingerprint is None or self._last_blocks is None or self._last_ts is None:
            self.seed(ts, fp, blocks)
            return SnapshotDecision(should_persist=True, reason="startup", fingerprint=fp, diff={})

        if set(blocks.keys()) != set(self._last_blocks.keys()):
            # Block-set expansion (e.g. legacy 3-block -> 10-block): compare overlapping keys only.
            diff = compute_diff(
                self._last_blocks,
                blocks,
                self._raw_block_defs,
                ignored_addresses=self._ignored_addresses,
                overlap_only=True,
            )
            self.seed(ts, fp, blocks)
            if not diff:
                return SnapshotDecision(
                    should_persist=True, reason="startup", fingerprint=fp, diff={}
                )
            return SnapshotDecision(
                should_persist=True, reason="changed", fingerprint=fp, diff=diff
            )

        if fp != self._last_fingerprint:
            diff = compute_diff(
                self._last_blocks,
                blocks,
                self._raw_block_defs,
                ignored_addresses=self._ignored_addresses,
            )
            if diff:
                self.seed(ts, fp, blocks)
                return SnapshotDecision(
                    should_persist=True, reason="changed", fingerprint=fp, diff=diff
                )
            self.seed(ts, fp, blocks)

        elapsed_s = (ts - self._last_ts).total_seconds()
        if elapsed_s >= audit_interval_s:
            self.seed(ts, fp, blocks)
            return SnapshotDecision(should_persist=True, reason="audit", fingerprint=fp, diff={})

        return SnapshotDecision(should_persist=False, reason=None, fingerprint=fp, diff={})
