"""Pydantic models for the crash-safe JSONL frame dump format."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from sprsun_monitor.modbus.types import FunctionCode


class TargetInfo(BaseModel):
    """Metadata describing the polled endpoint."""

    host: str
    port: int
    unit_id: int
    framer: str
    transport_kind: str = "live"


class SessionHeader(BaseModel):
    """First line of a JSONL recording."""

    type: Literal["header"] = "header"
    schema_version: Literal[1] = 1
    session_id: str
    started_at: datetime
    target: TargetInfo
    note: str | None = None
    panel_readings: dict[str, str] = Field(default_factory=dict)
    registers_map: str | None = None


class FrameRecord(BaseModel):
    """Single read-only Modbus request/response frame."""

    type: Literal["frame"] = "frame"
    seq: int
    cycle: int = 0
    ts: datetime
    monotonic_ms: float
    fc: FunctionCode
    address: int
    count: int
    values: list[int] | list[bool] | None = None
    latency_ms: float = 0.0
    error_code: int | None = None
    error: str | None = None


class SessionFooter(BaseModel):
    """Optional closing summary line of a JSONL recording."""

    type: Literal["footer"] = "footer"
    ended_at: datetime
    total_frames: int
    error_frames: int
    cycles_completed: int
