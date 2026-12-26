"""Read-only Carel discovery engines: safe scanner, live diff, and register reader."""

from sprsun_monitor.discovery.diff import AddressDelta, LiveDiffEngine
from sprsun_monitor.discovery.reader import (
    ReadReport,
    RegisterBatch,
    RegisterReader,
    plan_contiguous_batches,
)
from sprsun_monitor.discovery.scanner import AdaptiveSafeScanner, ScanOptions, ScanSummary

__all__ = [
    "AdaptiveSafeScanner",
    "AddressDelta",
    "LiveDiffEngine",
    "ReadReport",
    "RegisterBatch",
    "RegisterReader",
    "ScanOptions",
    "ScanSummary",
    "plan_contiguous_batches",
]
