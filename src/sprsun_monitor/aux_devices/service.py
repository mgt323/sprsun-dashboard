"""Continuous read-only auxiliary LAN telemetry polling worker."""

from __future__ import annotations

import contextlib
import logging
import signal
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from sprsun_monitor.aux_devices.protocol import (
    AuxTransport,
    AuxTransportError,
    decode_aux_reading,
)
from sprsun_monitor.config import (
    AuxConfig,
    AuxDeviceConfig,
    AuxDevicesConfig,
    redact_secrets,
    resolve_aux_device_key,
)
from sprsun_monitor.storage.models import (
    AuxDeviceReadingRow,
    AuxPollDiagnosticRow,
    StorageUnavailableError,
)

logger = logging.getLogger(__name__)


class AuxStorageSink(Protocol):
    """Minimal storage interface required by `AuxPollerService`."""

    def migrate(self) -> list[str]: ...

    def persist_aux_cycle(
        self,
        readings: Sequence[AuxDeviceReadingRow],
        diagnostics: Sequence[AuxPollDiagnosticRow],
    ) -> None: ...


@dataclass(frozen=True)
class AuxCycleResult:
    """Outcome of one polling cycle across all configured auxiliary devices."""

    readings: list[AuxDeviceReadingRow]
    diagnostics: list[AuxPollDiagnosticRow]

    @property
    def ok_count(self) -> int:
        return sum(1 for d in self.diagnostics if d.ok)


class AuxPollerService:
    """Daemon polling configured local LAN Tuya devices into PostgreSQL."""

    def __init__(
        self,
        transport: AuxTransport,
        devices_cfg: AuxDevicesConfig,
        repository: AuxStorageSink | None,
        cfg: AuxConfig,
        *,
        environ: Mapping[str, str] | None = None,
        env_file: Path | None = Path(".env"),
        now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._transport = transport
        self._devices_cfg = devices_cfg
        self._repo = repository
        self._cfg = cfg
        self._environ = environ
        self._env_file = env_file
        self._now_fn = now_fn
        self._clock = clock
        self._sleep_fn = sleep_fn
        self._stop_requested = False

    def request_stop(self) -> None:
        self._stop_requested = True

    def _touch_heartbeat(self) -> None:
        path = self._cfg.heartbeat_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        except OSError as exc:
            logger.warning("Failed to update aux heartbeat file %s: %s", path, exc)

    def _install_signal_handlers(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return

        def _handle(signum: int, frame: object) -> None:
            logger.info("Received signal %d; stopping aux polling worker.", signum)
            self._stop_requested = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(OSError, ValueError):
                signal.signal(sig, _handle)

    def startup(self, *, retry_on_db_error: bool = True) -> None:
        """Apply pending migrations idempotently with optional retry backoff."""
        if self._repo is None:
            return
        backoff = 2.0
        while True:
            try:
                applied = self._repo.migrate()
                if applied:
                    logger.info("Applied database migration(s): %s", ", ".join(applied))
                return
            except StorageUnavailableError as exc:
                if not retry_on_db_error or self._stop_requested:
                    raise
                logger.warning(
                    "Database unavailable during aux startup migration (%s); retrying in %.1fs",
                    exc,
                    backoff,
                )
                self._sleep_fn(backoff)
                backoff = min(30.0, backoff * 2.0)

    def _resolve_key(self, device: AuxDeviceConfig) -> str | None:
        key, warnings = resolve_aux_device_key(
            device, environ=self._environ, env_file=self._env_file
        )
        for warning in warnings:
            logger.warning("%s", warning)
        return key

    def poll_once(self, *, migrate: bool = False, persist: bool = True) -> AuxCycleResult:
        """Poll every configured auxiliary device once, isolating per-device failures."""
        if migrate and persist and self._repo is not None:
            self.startup(retry_on_db_error=False)

        readings: list[AuxDeviceReadingRow] = []
        diagnostics: list[AuxPollDiagnosticRow] = []
        secrets: list[str | None] = []

        for device in self._devices_cfg.devices:
            ts = self._now_fn()
            ts = ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)

            local_key = self._resolve_key(device)
            secrets.append(local_key)
            if not local_key:
                diagnostics.append(
                    AuxPollDiagnosticRow(
                        ts=ts,
                        device_key=device.device_key,
                        ok=False,
                        latency_ms=None,
                        error_message=f"Missing env var {device.key_env}",
                    )
                )
                continue

            try:
                result = self._transport.poll_device(device, local_key)
            except AuxTransportError as exc:
                safe_msg = redact_secrets(str(exc), secrets)
                logger.warning("Aux poll failed for %s: %s", device.device_key, safe_msg)
                diagnostics.append(
                    AuxPollDiagnosticRow(
                        ts=ts,
                        device_key=device.device_key,
                        ok=False,
                        latency_ms=None,
                        error_message=safe_msg,
                    )
                )
                continue

            reading = decode_aux_reading(device, result.dps, ts)
            readings.append(reading)
            diagnostics.append(
                AuxPollDiagnosticRow(
                    ts=ts,
                    device_key=device.device_key,
                    ok=True,
                    latency_ms=result.latency_ms,
                    error_message=None,
                )
            )

        if persist and self._repo is not None:
            self._repo.persist_aux_cycle(readings, diagnostics)
            self._touch_heartbeat()

        return AuxCycleResult(readings=readings, diagnostics=diagnostics)

    def _sleep_interruptible(self, duration_s: float) -> None:
        deadline = self._clock() + max(0.0, duration_s)
        while not self._stop_requested:
            remaining = deadline - self._clock()
            if remaining <= 0.0:
                return
            self._sleep_fn(min(0.5, remaining))

    def run_forever(self) -> None:
        """Run auxiliary polling cycles until SIGINT/SIGTERM."""
        self._install_signal_handlers()
        if not self._cfg.enabled:
            logger.info("SPRSUN_AUX_ENABLED=false; aux worker sleeping until stopped.")
            while not self._stop_requested:
                self._touch_heartbeat()
                self._sleep_interruptible(60.0)
            return

        if self._repo is not None:
            self.startup(retry_on_db_error=True)

        while not self._stop_requested:
            started = self._clock()
            try:
                cycle = self.poll_once(migrate=False, persist=True)
                logger.info(
                    "Aux cycle complete: %d/%d device(s) OK",
                    cycle.ok_count,
                    len(cycle.diagnostics),
                )
            except StorageUnavailableError as exc:
                logger.warning("Aux cycle DB write failed (%s); will retry next cycle", exc)
            elapsed = self._clock() - started
            self._sleep_interruptible(max(1.0, self._cfg.poll_interval_s - elapsed))
