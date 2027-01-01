"""Strictly read-only local LAN Tuya Protocol 3.3 client."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from typing import Any

from sprsun_monitor.aux_devices.protocol import AuxPollResult, AuxTransportError
from sprsun_monitor.config import AuxDeviceConfig, redact_secrets

_RETRY_BACKOFF_S: tuple[float, ...] = (0.5, 1.5)


def _default_device_factory(device: AuxDeviceConfig, local_key: str) -> Any:
    import tinytuya

    return tinytuya.Device(
        dev_id=device.tuya_device_id,
        address=device.ip,
        local_key=local_key,
        version=device.version,
    )


class ReadOnlyTuyaClient:
    """Short-lived TCP read-only Tuya client calling strictly `status()`.

    Opens a fresh socket per poll cycle and closes it immediately in `finally`
    so opening the vendor mobile app never permanently stalls telemetry.
    """

    def __init__(
        self,
        *,
        socket_timeout_s: float = 4.0,
        max_retries: int = 2,
        device_factory: Callable[[AuxDeviceConfig, str], Any] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._socket_timeout_s = socket_timeout_s
        self._max_retries = max_retries
        self._device_factory = device_factory or _default_device_factory
        self._sleep_fn = sleep_fn
        self._clock = clock

    def poll_device(self, device: AuxDeviceConfig, local_key: str) -> AuxPollResult:
        """Read current DPS snapshot from one device using `status()` only."""
        attempts = self._max_retries + 1
        last_error = "unknown error"

        for attempt in range(attempts):
            dev: Any | None = None
            started = self._clock()
            try:
                dev = self._device_factory(device, local_key)
                if hasattr(dev, "set_socketTimeout"):
                    dev.set_socketTimeout(self._socket_timeout_s)
                if hasattr(dev, "set_socketPersistent"):
                    dev.set_socketPersistent(False)
                if hasattr(dev, "set_socketRetryLimit"):
                    dev.set_socketRetryLimit(1)

                payload = dev.status()
                latency_ms = max(0.0, round((self._clock() - started) * 1000.0, 2))
            except Exception as exc:
                last_error = redact_secrets(f"{type(exc).__name__}: {exc}", [local_key])
            else:
                if isinstance(payload, dict):
                    if "Error" in payload or "Err" in payload:
                        raw_err = payload.get("Error") or f"Err {payload.get('Err')}"
                        last_error = redact_secrets(str(raw_err), [local_key])
                    else:
                        dps = payload.get("dps")
                        if isinstance(dps, dict):
                            return AuxPollResult(dps=dict(dps), latency_ms=latency_ms)
                        last_error = "Response missing 'dps' dictionary"
                else:
                    last_error = f"Unexpected response type: {type(payload).__name__}"
            finally:
                if dev is not None and hasattr(dev, "close"):
                    with contextlib.suppress(Exception):
                        dev.close()

            if attempt < attempts - 1:
                delay = _RETRY_BACKOFF_S[min(attempt, len(_RETRY_BACKOFF_S) - 1)]
                self._sleep_fn(delay)

        raise AuxTransportError(
            redact_secrets(
                f"Read failed for {device.device_key} after {attempts} attempt(s): {last_error}",
                [local_key],
            )
        )
