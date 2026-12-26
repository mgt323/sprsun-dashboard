"""Append-only JSONL frame recorder and crash-tolerant reader."""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Self, TextIO

from pydantic import ValidationError

from sprsun_monitor.modbus.types import FunctionCode, ReadResult
from sprsun_monitor.recording.format import (
    FrameRecord,
    SessionFooter,
    SessionHeader,
    TargetInfo,
)


class JsonlRecorder:
    """Crash-safe NDJSON recorder that flushes every line immediately."""

    def __init__(
        self,
        path: Path,
        target: TargetInfo,
        *,
        note: str | None = None,
        panel_readings: dict[str, str] | None = None,
        registers_map: str | None = None,
    ) -> None:
        self.path = path
        self.target = target
        self.note = note
        self.panel_readings = dict(panel_readings or {})
        self.registers_map = registers_map
        self.cycle = 0
        self._seq = 0
        self._error_frames = 0
        self._start_mono = time.monotonic()
        self._fh: TextIO | None = None

    def __enter__(self) -> Self:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.path.open("w", encoding="utf-8", newline="\n")
        header = SessionHeader(
            session_id=uuid.uuid4().hex[:12],
            started_at=datetime.now(UTC),
            target=self.target,
            note=self.note,
            panel_readings=self.panel_readings,
            registers_map=self.registers_map,
        )
        self._write_line(header.model_dump_json())
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._fh is not None:
            footer = SessionFooter(
                ended_at=datetime.now(UTC),
                total_frames=self._seq,
                error_frames=self._error_frames,
                cycles_completed=self.cycle + (1 if self._seq > 0 else 0),
            )
            self._write_line(footer.model_dump_json())
            self._fh.close()
            self._fh = None

    def _write_line(self, line: str) -> None:
        if self._fh is None:
            raise RuntimeError("JsonlRecorder must be opened as a context manager")
        self._fh.write(line + "\n")
        self._fh.flush()

    def record(self, result: ReadResult, *, cycle: int | None = None) -> FrameRecord:
        """Append a single `ReadResult` to the JSONL stream and flush."""
        if cycle is not None:
            self.cycle = cycle
        frame = FrameRecord(
            seq=self._seq,
            cycle=self.cycle,
            ts=datetime.now(UTC),
            monotonic_ms=max(0.0, (time.monotonic() - self._start_mono) * 1000.0),
            fc=result.fc,
            address=result.address,
            count=result.count,
            values=result.values,
            latency_ms=result.latency_ms,
            error_code=result.error_code,
            error=result.error,
        )
        self._seq += 1
        if not result.ok:
            self._error_frames += 1
        self._write_line(frame.model_dump_json())
        return frame


class RecordingTransport:
    """Transparent read-only wrapper that records every read frame to a `JsonlRecorder`."""

    def __init__(self, inner: object, recorder: JsonlRecorder) -> None:
        self._inner = inner
        self._recorder = recorder

    def connect(self) -> bool:
        return bool(self._inner.connect())  # type: ignore[attr-defined]

    def close(self) -> None:
        self._inner.close()  # type: ignore[attr-defined]

    def __enter__(self) -> Self:
        self._inner.__enter__()  # type: ignore[attr-defined]
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._inner.__exit__(exc_type, exc, tb)  # type: ignore[attr-defined]

    def advance_cycle(self) -> None:
        self._recorder.cycle += 1
        if hasattr(self._inner, "advance_cycle"):
            self._inner.advance_cycle()

    def read_fc(self, fc: FunctionCode, address: int, count: int) -> ReadResult:
        result: ReadResult = self._inner.read_fc(fc, address, count)  # type: ignore[attr-defined]
        self._recorder.record(result)
        return result

    def read_coils(self, address: int, count: int) -> ReadResult:
        return self.read_fc(FunctionCode.COILS, address, count)

    def read_discrete_inputs(self, address: int, count: int) -> ReadResult:
        return self.read_fc(FunctionCode.DISCRETE_INPUTS, address, count)

    def read_holding_registers(self, address: int, count: int) -> ReadResult:
        return self.read_fc(FunctionCode.HOLDING_REGISTERS, address, count)

    def read_input_registers(self, address: int, count: int) -> ReadResult:
        return self.read_fc(FunctionCode.INPUT_REGISTERS, address, count)


class JsonlReader:
    """Reads a JSONL frame dump, tolerating missing footers or a truncated final line."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.header: SessionHeader | None = None
        self.footer: SessionFooter | None = None
        self.frames: list[FrameRecord] = []
        self.warnings: list[str] = []
        self._load()

    def _load(self) -> None:
        raw_lines = self.path.read_text(encoding="utf-8").splitlines()
        for idx, line in enumerate(raw_lines, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                payload = json.loads(stripped)
            except json.JSONDecodeError as exc:
                self.warnings.append(f"Skipped corrupt JSON on line {idx}: {exc}")
                continue
            if not isinstance(payload, dict):
                self.warnings.append(f"Skipped non-object record on line {idx}")
                continue

            rec_type = payload.get("type")
            try:
                if rec_type == "header":
                    self.header = SessionHeader.model_validate(payload)
                elif rec_type == "frame":
                    self.frames.append(FrameRecord.model_validate(payload))
                elif rec_type == "footer":
                    self.footer = SessionFooter.model_validate(payload)
                else:
                    self.warnings.append(f"Skipped unknown record type {rec_type!r} on line {idx}")
            except ValidationError as exc:
                self.warnings.append(f"Skipped invalid {rec_type!r} record on line {idx}: {exc}")

        if self.footer is None and self.frames:
            self.warnings.append("Missing session footer (recording may have been interrupted)")
