"""Application configuration loaded from environment variables and `.env`."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from sprsun_monitor.modbus.types import FramerMode, FunctionCode


def parse_range_spec(spec: str) -> tuple[int, int]:
    """Parse a range specification like ``"0:400"`` or ``"42"`` into ``(start, end)`` inclusive."""
    raw = spec.strip()
    if ":" in raw:
        parts = raw.split(":", maxsplit=1)
        start_str, end_str = parts[0].strip(), parts[1].strip()
    elif "-" in raw:
        parts = raw.split("-", maxsplit=1)
        start_str, end_str = parts[0].strip(), parts[1].strip()
    else:
        addr = int(raw)
        if not (0 <= addr <= 65535):
            raise ValueError(f"Address out of range 0..65535: {addr}")
        return (addr, addr)

    start, end = int(start_str), int(end_str)
    if not (0 <= start <= 65535) or not (0 <= end <= 65535):
        raise ValueError(f"Range bounds must be within 0..65535: {spec!r}")
    if start > end:
        raise ValueError(f"Range start ({start}) must be <= end ({end}): {spec!r}")
    return (start, end)


class ConnectionConfig(BaseSettings):
    """Connection and bus timing settings for the Elfin-EW11 gateway."""

    model_config = SettingsConfigDict(
        env_prefix="SPRSUN_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    host: str = "192.168.0.207"
    port: int = Field(default=502, ge=1, le=65535)
    unit_id: int = Field(default=1, ge=1, le=247)
    framer: FramerMode = FramerMode.TCP
    timeout_ms: int = Field(default=2500, ge=100, le=30000)
    delay_ms: int = Field(default=200, ge=0, le=10000)
    retries: int = Field(default=1, ge=0, le=5)
    registers_path: Path = Path("config/registers.yaml")

    @field_validator("framer", mode="before")
    @classmethod
    def _normalize_framer(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value


class ScanRange(BaseModel):
    """Inclusive address range for a single read-only Modbus function code."""

    fc: FunctionCode
    start: int = Field(ge=0, le=65535)
    end: int = Field(ge=0, le=65535)

    @field_validator("end")
    @classmethod
    def _validate_order(cls, value: int, info: object) -> int:
        data = getattr(info, "data", {})
        start = data.get("start")
        if start is not None and value < start:
            raise ValueError(f"Scan range end ({value}) must be >= start ({start})")
        return value
