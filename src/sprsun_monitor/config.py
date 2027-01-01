"""Application configuration loaded from environment variables and `.env`."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from dotenv import dotenv_values
from pydantic import AliasChoices, BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from sprsun_monitor.modbus.types import FramerMode, FunctionCode


def validate_iana_timezone(tz: str) -> str:
    """Validate an IANA timezone name, converting ZoneInfoNotFoundError to ValueError."""
    cleaned = tz.strip()
    if not cleaned:
        raise ValueError("Timezone must be a non-empty IANA timezone name")
    try:
        ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Invalid IANA timezone: {tz!r}") from exc
    return cleaned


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


class DatabaseConfig(BaseSettings):
    """TimescaleDB connection settings."""

    model_config = SettingsConfigDict(
        env_prefix="SPRSUN_DB_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    url: str | None = None
    host: str = "127.0.0.1"
    port: int = Field(default=5432, ge=1, le=65535)
    name: str = "sprsun"
    user: str = "sprsun"
    password: str = ""
    connect_timeout_s: int = Field(default=5, ge=1, le=120)
    statement_timeout_ms: int = Field(default=5000, ge=100, le=300000)

    def build_dsn(self) -> str:
        """Build a PostgreSQL DSN, falling back to components when URL is blank."""
        if self.url and self.url.strip():
            return self.url.strip()
        user_q = quote_plus(self.user)
        auth = f"{user_q}:{quote_plus(self.password)}" if self.password else user_q
        return f"postgresql://{auth}@{self.host}:{self.port}/{quote_plus(self.name)}"


def _empty_path_to_none(value: object) -> object:
    if isinstance(value, str) and not value.strip():
        return None
    return value


class PollerConfig(BaseSettings):
    """Two-tier read-only poller cadence and resilience settings."""

    model_config = SettingsConfigDict(
        env_prefix="SPRSUN_POLL_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    fast_interval_s: float = Field(default=25.0, gt=0.0)
    slow_interval_s: float = Field(default=900.0, gt=0.0)
    slow_audit_interval_s: float = Field(default=86400.0, gt=0.0)
    max_gap_s: float = Field(default=300.0, gt=0.0)
    backoff_ms: int = Field(default=300, ge=0, le=30000)
    require_all_fast_batches: bool = True
    buffer_max_cycles: int = Field(default=120, ge=1, le=100000)
    heartbeat_path: Path | None = None

    @field_validator("heartbeat_path", mode="before")
    @classmethod
    def _normalize_heartbeat_path(cls, value: object) -> object:
        return _empty_path_to_none(value)


class WeatherConfig(BaseSettings):
    """Open-Meteo hourly ingestion and staleness settings."""

    model_config = SettingsConfigDict(
        env_prefix="SPRSUN_WEATHER_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    latitude: float = Field(default=51.27, ge=-90.0, le=90.0)
    longitude: float = Field(default=16.72, ge=-180.0, le=180.0)
    model: str = "icon_seamless"
    poll_interval_s: int = Field(default=3600, ge=300, le=86400)
    past_days: int = Field(default=7, ge=0, le=92)
    forecast_days: int = Field(default=3, ge=1, le=7)
    request_timeout_s: float = Field(default=15.0, gt=0.0, le=120.0)
    stale_threshold_s: float = Field(default=10800.0, gt=0.0)
    heartbeat_path: Path | None = None

    @field_validator("heartbeat_path", mode="before")
    @classmethod
    def _normalize_heartbeat_path(cls, value: object) -> object:
        return _empty_path_to_none(value)

    @model_validator(mode="after")
    def _validate_stale_threshold(self) -> WeatherConfig:
        if self.stale_threshold_s < self.poll_interval_s:
            raise ValueError(
                f"stale_threshold_s ({self.stale_threshold_s}) must be >= "
                f"poll_interval_s ({self.poll_interval_s})"
            )
        return self


class FoulingBand(BaseModel):
    """Calibrated AC compressor kW load band for seasonal ΔT fouling tracking."""

    id: str
    label: str
    low_kw: float = Field(ge=0.0)
    high_kw: float = Field(gt=0.0)

    @model_validator(mode="after")
    def _validate_bounds(self) -> FoulingBand:
        if self.low_kw >= self.high_kw:
            raise ValueError(
                f"Fouling band {self.id!r} requires low_kw ({self.low_kw}) < "
                f"high_kw ({self.high_kw})"
            )
        return self


DEFAULT_FOULING_BANDS_KW: tuple[FoulingBand, ...] = (
    FoulingBand(id="low", label="0.8–1.2 kW", low_kw=0.8, high_kw=1.2),
    FoulingBand(id="mid", label="1.2–1.8 kW", low_kw=1.2, high_kw=1.8),
    FoulingBand(id="high", label="1.8–2.6 kW", low_kw=1.8, high_kw=2.6),
)


class ApiConfig(BaseSettings):
    """Read-only Phase 3 FastAPI dashboard service settings."""

    model_config = SettingsConfigDict(
        env_prefix="SPRSUN_API_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    host: str = "0.0.0.0"
    port: int = Field(default=8080, ge=1, le=65535)
    display_timezone: str = "Europe/Warsaw"
    statement_timeout_ms: int = Field(default=15000, ge=100, le=300000)
    registers_path: Path = Field(
        default=Path("config/registers.yaml"),
        validation_alias=AliasChoices(
            "SPRSUN_API_REGISTERS_PATH",
            "SPRSUN_REGISTERS_PATH",
            "registers_path",
        ),
    )
    pool_min_size: int = Field(default=1, ge=1, le=50)
    pool_max_size: int = Field(default=6, ge=1, le=100)
    pool_timeout_s: float = Field(default=2.5, gt=0.0, le=60.0)
    stale_threshold_s: float = Field(default=90.0, gt=0.0)
    fouling_min_samples: int = Field(default=10, ge=1, le=500)
    fouling_bands_kw: list[FoulingBand] = Field(
        default_factory=lambda: list(DEFAULT_FOULING_BANDS_KW)
    )
    estimated_flow_lpm: float = Field(default=16.5, gt=0.0, le=200.0)
    glycol_heat_cap_wh_per_l_k: float = Field(default=1.07, gt=0.5, le=1.5)

    @field_validator("display_timezone")
    @classmethod
    def _validate_display_timezone(cls, value: str) -> str:
        return validate_iana_timezone(value)

    @model_validator(mode="after")
    def _validate_pool_sizes(self) -> ApiConfig:
        if self.pool_max_size < self.pool_min_size:
            raise ValueError(
                f"pool_max_size ({self.pool_max_size}) must be >= "
                f"pool_min_size ({self.pool_min_size})"
            )
        return self


MIN_COMMAND_TTL_S = 10
DEFAULT_COMMAND_TTL_S = 60
MAX_COMMAND_TTL_S = 300
QUEUE_POLL_INTERVAL_S = 1.0
MAX_DRY_RUNS_PER_HOUR = 60
RW_POOL_MIN_SIZE = 1
RW_POOL_MAX_SIZE = 2
POLLER_LEADER_LOCK_KEY = 0x53505253_00040001
CONTROL_ENQUEUE_LOCK_KEY = 0x53505253_00040002


class ControlConfig(BaseSettings):
    """Phase 4b Modbus write-gate kill-switch, rate budget, and settle timing."""

    model_config = SettingsConfigDict(
        env_prefix="SPRSUN_CONTROL_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    enabled: bool = False
    max_writes_per_hour: int = Field(default=30, ge=1, le=500)
    post_write_settle_ms: int = Field(default=250, ge=0, le=5000)


class CliConfig(BaseSettings):
    """Remote HTTP API defaults for Phase 4b CLI control and calibration commands."""

    model_config = SettingsConfigDict(
        env_prefix="SPRSUN_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    api_url: str = "http://127.0.0.1:8080"


class AuxDpsFieldSpec(BaseModel):
    """Single Tuya DPS-to-column mapping specification."""

    dps: str
    scale_divisor: float = Field(default=1.0, gt=0.0)
    value_type: Literal["float", "bool"] = "float"


class AuxDeviceConfig(BaseModel):
    """Declarative configuration for a single local LAN auxiliary device (zero secrets)."""

    device_key: str = Field(min_length=1)
    name: str = Field(min_length=1)
    role: str = Field(min_length=1)
    driver: Literal["tuya_local"] = "tuya_local"
    ip: str = Field(min_length=1)
    tuya_device_id: str = Field(min_length=1)
    version: float = Field(default=3.3, gt=0.0)
    key_env: str = Field(min_length=1)
    stale_threshold_s: float = Field(default=300.0, gt=0.0)
    heating_threshold_w: float | None = Field(default=None, ge=0.0)
    active_power_min_w: float = Field(default=50.0, ge=0.0)
    dps_map: dict[str, AuxDpsFieldSpec] = Field(default_factory=dict)
    extra_dps: dict[str, str] = Field(default_factory=dict)


class AuxDevicesConfig(BaseModel):
    """Root schema for `config/aux_devices.yaml`."""

    version: int = 1
    devices: list[AuxDeviceConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_unique_keys(self) -> AuxDevicesConfig:
        seen: set[str] = set()
        for dev in self.devices:
            if dev.device_key in seen:
                raise ValueError(f"Duplicate aux device_key: {dev.device_key!r}")
            seen.add(dev.device_key)
        return self

    def get_by_key(self, device_key: str) -> AuxDeviceConfig | None:
        for dev in self.devices:
            if dev.device_key == device_key:
                return dev
        return None

    def get_by_role(self, role: str) -> list[AuxDeviceConfig]:
        return [dev for dev in self.devices if dev.role == role]


def load_aux_devices(path: Path) -> AuxDevicesConfig:
    """Load and validate `config/aux_devices.yaml`."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw is None:
        return AuxDevicesConfig()
    if not isinstance(raw, dict):
        raise ValueError(f"Expected mapping in aux devices config {path}")
    return AuxDevicesConfig.model_validate(raw)


def resolve_aux_device_key(
    device: AuxDeviceConfig,
    *,
    environ: Mapping[str, str] | None = None,
    env_file: Path | None = Path(".env"),
) -> tuple[str | None, list[str]]:
    """Resolve a Tuya local_key from env without shell interpolation or leaking secrets.

    Returns ``(key_or_none, warnings)``. Any non-16-char key emits a clean warning
    catching accidental quoting issues in `.env`.
    """
    warnings: list[str] = []
    source = os.environ if environ is None else environ
    value = source.get(device.key_env)

    if (
        (value is None or value == "")
        and environ is None
        and env_file is not None
        and env_file.is_file()
    ):
        parsed = dotenv_values(env_file, interpolate=False)
        raw_env = parsed.get(device.key_env)
        if raw_env is not None:
            value = raw_env

    if not value:
        warnings.append(f"Missing environment variable {device.key_env} for {device.device_key}")
        return (None, warnings)

    if len(value) != 16:
        warnings.append(
            f"Key {device.key_env} for {device.device_key} has length {len(value)} "
            "(expected 16 characters; check .env quoting for special characters like `, <, $)"
        )
    return (value, warnings)


def redact_secrets(text: str, secrets: Sequence[str | None]) -> str:
    """Replace any occurrence of non-empty secret values in `text` with `[REDACTED]`."""
    redacted = text
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


class AuxConfig(BaseSettings):
    """Phase 4e auxiliary LAN device polling settings (`SPRSUN_AUX_*`)."""

    model_config = SettingsConfigDict(
        env_prefix="SPRSUN_AUX_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    enabled: bool = True
    devices_path: Path = Path("config/aux_devices.yaml")
    poll_interval_s: float = Field(default=60.0, gt=0.0, le=3600.0)
    socket_timeout_s: float = Field(default=4.0, gt=0.0, le=60.0)
    max_retries: int = Field(default=2, ge=0, le=10)
    stale_threshold_s: float = Field(default=300.0, gt=0.0)
    heartbeat_path: Path | None = None

    @field_validator("heartbeat_path", mode="before")
    @classmethod
    def _normalize_heartbeat_path(cls, value: object) -> object:
        return _empty_path_to_none(value)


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
