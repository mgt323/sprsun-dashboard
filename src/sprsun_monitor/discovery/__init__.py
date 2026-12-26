"""Read-only Carel discovery engines: safe scanner, live diff, and register reader."""

from sprsun_monitor.discovery.compare import (
    CompareEntry,
    CompareReport,
    compare_jsonl_files,
    extract_snapshot,
    parse_cycle_selector,
)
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
    "CompareEntry",
    "CompareReport",
    "LiveDiffEngine",
    "ReadReport",
    "RegisterBatch",
    "RegisterReader",
    "ScanOptions",
    "ScanSummary",
    "compare_jsonl_files",
    "extract_snapshot",
    "parse_cycle_selector",
    "plan_contiguous_batches",
]
