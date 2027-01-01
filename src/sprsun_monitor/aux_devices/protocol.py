"""Transport protocol, DPS decoder, and offline simulator for auxiliary LAN devices."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from sprsun_monitor.config import AuxDeviceConfig
from sprsun_monitor.storage.models import AuxDeviceReadingRow

_NUMERIC_FIELDS: frozenset[str] = frozenset(
    {"temp_c", "setpoint_c", "humidity_pct", "power_w", "voltage_v", "current_ma"}
)
_BOOL_FIELDS: frozenset[str] = frozenset({"switch_on", "is_heating"})


class AuxTransportError(RuntimeError):
    """Normalized read error raised by an auxiliary device transport."""


@dataclass(frozen=True)
class AuxPollResult:
    """Raw DPS payload and measured latency from one read-only device poll."""

    dps: dict[str, Any]
    latency_ms: float


class AuxTransport(Protocol):
    """Minimal read-only transport interface for auxiliary LAN devices."""

    def poll_device(self, device: AuxDeviceConfig, local_key: str) -> AuxPollResult: ...


def _decode_float(raw: object, scale_divisor: float) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return round(float(raw) / scale_divisor, 3)
    return None


def _decode_bool(raw: object) -> bool | None:
    if isinstance(raw, bool):
        return raw
    return None


def decode_aux_reading(
    device: AuxDeviceConfig,
    dps: Mapping[str, Any],
    ts: datetime,
) -> AuxDeviceReadingRow:
    """Decode raw Tuya DPS into a generic `AuxDeviceReadingRow`.

    Preserves the full raw DPS mapping (including `DPS 17` `add_ele` and extra flags).
    When `device.heating_threshold_w` is configured, `is_heating` is determined strictly
    from `power_w >= device.heating_threshold_w`, never from `switch_on`.
    """
    fields: dict[str, Any] = {}
    for field_name, spec in device.dps_map.items():
        raw_val = dps.get(spec.dps)
        if field_name in _NUMERIC_FIELDS and spec.value_type == "float":
            fields[field_name] = _decode_float(raw_val, spec.scale_divisor)
        elif field_name in _BOOL_FIELDS and spec.value_type == "bool":
            fields[field_name] = _decode_bool(raw_val)

    if device.heating_threshold_w is not None:
        power_w = fields.get("power_w")
        fields["is_heating"] = (
            (power_w >= device.heating_threshold_w) if power_w is not None else None
        )

    return AuxDeviceReadingRow(
        ts=ts,
        device_key=device.device_key,
        role=device.role,
        temp_c=fields.get("temp_c"),
        setpoint_c=fields.get("setpoint_c"),
        humidity_pct=fields.get("humidity_pct"),
        power_w=fields.get("power_w"),
        voltage_v=fields.get("voltage_v"),
        current_ma=fields.get("current_ma"),
        switch_on=fields.get("switch_on"),
        is_heating=fields.get("is_heating"),
        raw_dps=dict(dps),
    )


class MockAuxTransport:
    """Deterministic offline simulator for Moes BHT-002 and LSP-16DL telemetry."""

    def __init__(self, *, plug_heating: bool = True) -> None:
        self._plug_heating = plug_heating
        self._calls = 0

    def poll_device(self, device: AuxDeviceConfig, local_key: str) -> AuxPollResult:
        del local_key
        self._calls += 1
        if device.role == "indoor_thermostat":
            return AuxPollResult(
                dps={
                    "1": True,
                    "2": 44,
                    "3": 45,
                    "4": "0",
                    "5": False,
                    "6": False,
                    "104": True,
                },
                latency_ms=18.5,
            )
        if device.role == "dhw_heater_plug":
            if self._plug_heating:
                return AuxPollResult(
                    dps={"1": True, "17": 120, "18": 8700, "19": 19850, "20": 2315},
                    latency_ms=22.0,
                )
            return AuxPollResult(
                dps={"1": True, "17": 0, "18": 75, "19": 152, "20": 2320},
                latency_ms=21.0,
            )
        return AuxPollResult(dps={}, latency_ms=5.0)
