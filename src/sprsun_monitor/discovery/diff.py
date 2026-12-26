"""Live-diff engine to correlate moving Modbus registers against the heat pump display."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from pydantic import BaseModel

from sprsun_monitor.config import ScanRange
from sprsun_monitor.discovery.scanner import AdaptiveSafeScanner, ScanOptions, ScanSummary
from sprsun_monitor.modbus.client import ReadOnlyTransport
from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.registers.codec import decode_int16, decode_register
from sprsun_monitor.registers.schema import RegisterMap


class AddressDelta(BaseModel):
    """Tracks changes for a single Modbus register or coil relative to baseline."""

    fc: FunctionCode
    address: int
    key: str | None = None
    name: str | None = None
    baseline_raw: int | bool
    previous_raw: int | bool
    current_raw: int | bool
    signed_int16: int | None = None
    scaled_tenth: float | None = None
    decoded_str: str | None = None
    delta: int | None = None
    change_count: int = 0
    last_changed_at: datetime


class LiveDiffEngine:
    """Captures a baseline once, caches valid blocks, and reports changing addresses."""

    def __init__(
        self,
        transport: ReadOnlyTransport,
        ranges: Sequence[ScanRange],
        *,
        scan_options: ScanOptions | None = None,
        register_map: RegisterMap | None = None,
        ignore_addresses: set[tuple[FunctionCode, int]] | None = None,
        min_delta: int = 0,
    ) -> None:
        self._transport = transport
        self._ranges = list(ranges)
        self._scan_options = scan_options or ScanOptions()
        self._register_map = register_map
        self._ignore = set(ignore_addresses or set())
        self._min_delta = min_delta

        self.valid_blocks: list[tuple[FunctionCode, int, int]] = []
        self._baseline: dict[tuple[FunctionCode, int], int | bool] = {}
        self._previous: dict[tuple[FunctionCode, int], int | bool] = {}
        self._current: dict[tuple[FunctionCode, int], int | bool] = {}
        self._deltas: dict[tuple[FunctionCode, int], AddressDelta] = {}

    def capture_baseline(self) -> ScanSummary:
        """Run an adaptive scan once to record baseline values and cache valid blocks."""
        scanner = AdaptiveSafeScanner(self._transport, options=self._scan_options)
        summary = scanner.scan(self._ranges)
        self.valid_blocks = list(summary.valid_blocks)
        for fc, mapping in summary.results_by_fc.items():
            for addr, val in mapping.items():
                slot = (fc, addr)
                self._baseline[slot] = val
                self._previous[slot] = val
                self._current[slot] = val
        return summary

    def _enrich(
        self, fc: FunctionCode, address: int, raw: int | bool
    ) -> tuple[str | None, str | None, int | None, float | None, str | None]:
        key: str | None = None
        name: str | None = None
        decoded_str: str | None = None
        signed: int | None = None
        scaled_tenth: float | None = None

        if fc in (FunctionCode.HOLDING_REGISTERS, FunctionCode.INPUT_REGISTERS) and isinstance(
            raw, int
        ):
            signed = decode_int16(raw)
            scaled_tenth = round(signed * 0.1, 1)

        if self._register_map is not None:
            reg = self._register_map.by_fc_address(fc, address)
            if reg is not None:
                key = reg.key
                name = reg.name
                if reg.register_count == 1 and reg.address == address:
                    decoded = decode_register(reg, [raw])
                    decoded_str = decoded.formatted
                elif reg.register_count == 2:
                    hi = self._current.get((fc, reg.address))
                    lo = self._current.get((fc, reg.address + 1))
                    if hi is not None and lo is not None:
                        decoded = decode_register(reg, [hi, lo])
                        decoded_str = decoded.formatted

        return key, name, signed, scaled_tenth, decoded_str

    def poll_once(self) -> list[AddressDelta]:
        """Re-read only cached valid blocks and return all tracked deltas sorted by recency."""
        now = datetime.now(UTC)
        new_values: dict[tuple[FunctionCode, int], int | bool] = {}

        for fc, start, count in self.valid_blocks:
            result = self._transport.read_fc(fc, start, count)
            if not result.ok or result.values is None:
                continue
            for offset, val in enumerate(result.values[:count]):
                new_values[(fc, start + offset)] = val

        for slot, val in new_values.items():
            if slot in self._ignore:
                continue
            fc, addr = slot
            prev = self._current.get(slot)
            if prev is None:
                self._baseline[slot] = val
                self._previous[slot] = val
                self._current[slot] = val
                continue

            if val == prev:
                continue

            base = self._baseline[slot]
            delta_int: int | None = None
            if (
                fc in (FunctionCode.HOLDING_REGISTERS, FunctionCode.INPUT_REGISTERS)
                and isinstance(val, int)
                and isinstance(base, int)
            ):
                delta_int = decode_int16(val) - decode_int16(base)
                if abs(decode_int16(val) - decode_int16(prev)) < self._min_delta:
                    continue

            self._previous[slot] = prev
            self._current[slot] = val
            existing = self._deltas.get(slot)
            change_count = (existing.change_count + 1) if existing else 1
            key, name, signed, scaled_tenth, decoded_str = self._enrich(fc, addr, val)
            self._deltas[slot] = AddressDelta(
                fc=fc,
                address=addr,
                key=key,
                name=name,
                baseline_raw=base,
                previous_raw=prev,
                current_raw=val,
                signed_int16=signed,
                scaled_tenth=scaled_tenth,
                decoded_str=decoded_str,
                delta=delta_int,
                change_count=change_count,
                last_changed_at=now,
            )

        return sorted(
            self._deltas.values(),
            key=lambda d: (d.last_changed_at, d.change_count, int(d.fc), d.address),
            reverse=True,
        )
