"""Slow-tier configuration snapshot fingerprinting and change detection."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from sprsun_monitor.registers.schema import RawBlockDef


class SnapshotDecision(BaseModel):
    """Decision returned by `SlowSnapshotTracker.evaluate`."""

    should_persist: bool
    reason: Literal["startup", "changed", "audit"] | None = None
    fingerprint: str
    diff: dict[str, dict[str, int | bool]] = Field(default_factory=dict)


def canonical_fingerprint(blocks: Mapping[str, Sequence[int | bool]]) -> str:
    """Compute a deterministic SHA-256 hex digest over sorted raw block keys and values."""
    normalized = {key: list(blocks[key]) for key in sorted(blocks.keys())}
    payload = json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def compute_diff(
    prev_blocks: Mapping[str, Sequence[int | bool]],
    curr_blocks: Mapping[str, Sequence[int | bool]],
    raw_block_defs: Sequence[RawBlockDef],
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
        if prev_vals is None or len(prev_vals) != len(curr_vals):
            for idx, new_val in enumerate(curr_vals):
                addr_key = f"fc{int(bdef.fc)}:{bdef.start + idx}"
                entry: dict[str, int | bool] = {"new": new_val}
                if prev_vals is not None and idx < len(prev_vals):
                    entry["old"] = prev_vals[idx]
                diff[addr_key] = entry
            continue
        for idx, (old_val, new_val) in enumerate(zip(prev_vals, curr_vals, strict=True)):
            if old_val != new_val:
                addr_key = f"fc{int(bdef.fc)}:{bdef.start + idx}"
                diff[addr_key] = {"old": old_val, "new": new_val}

    return diff


class SlowSnapshotTracker:
    """Tracks the baseline slow configuration snapshot for deduplication and daily audits."""

    def __init__(self, raw_block_defs: Sequence[RawBlockDef]) -> None:
        self._raw_block_defs = list(raw_block_defs)
        self._last_ts: datetime | None = None
        self._last_fingerprint: str | None = None
        self._last_blocks: dict[str, list[int] | list[bool]] | None = None

    def seed(
        self,
        ts: datetime,
        fingerprint: str,
        blocks: Mapping[str, Sequence[int | bool]],
    ) -> None:
        """Seed baseline state from persisted storage across restarts."""
        self._last_ts = ts
        self._last_fingerprint = fingerprint
        self._last_blocks = {
            key: [bool(v) if isinstance(v, bool) else int(v) for v in vals]  # type: ignore[misc]
            for key, vals in blocks.items()
        }

    def evaluate(
        self,
        ts: datetime,
        blocks: Mapping[str, Sequence[int | bool]],
        *,
        audit_interval_s: float = 86400.0,
    ) -> SnapshotDecision:
        """Decide whether a slow snapshot should be persisted."""
        fp = canonical_fingerprint(blocks)

        if self._last_fingerprint is None or self._last_blocks is None or self._last_ts is None:
            self.seed(ts, fp, blocks)
            return SnapshotDecision(should_persist=True, reason="startup", fingerprint=fp, diff={})

        if fp != self._last_fingerprint:
            diff = compute_diff(self._last_blocks, blocks, self._raw_block_defs)
            self.seed(ts, fp, blocks)
            return SnapshotDecision(
                should_persist=True, reason="changed", fingerprint=fp, diff=diff
            )

        elapsed_s = (ts - self._last_ts).total_seconds()
        if elapsed_s >= audit_interval_s:
            self.seed(ts, fp, blocks)
            return SnapshotDecision(should_persist=True, reason="audit", fingerprint=fp, diff={})

        return SnapshotDecision(should_persist=False, reason=None, fingerprint=fp, diff={})
