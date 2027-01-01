"""Strictly read-only local LAN auxiliary device telemetry package (Phase 4e)."""

from sprsun_monitor.aux_devices.protocol import (
    AuxPollResult,
    AuxTransport,
    AuxTransportError,
    MockAuxTransport,
    decode_aux_reading,
)
from sprsun_monitor.aux_devices.service import AuxCycleResult, AuxPollerService, AuxStorageSink
from sprsun_monitor.aux_devices.tuya_client import ReadOnlyTuyaClient

__all__ = [
    "AuxCycleResult",
    "AuxPollResult",
    "AuxPollerService",
    "AuxStorageSink",
    "AuxTransport",
    "AuxTransportError",
    "MockAuxTransport",
    "ReadOnlyTuyaClient",
    "decode_aux_reading",
]
