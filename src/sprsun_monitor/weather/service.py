"""Continuous hourly Open-Meteo sync worker with migration startup and heartbeat."""

from __future__ import annotations

import contextlib
import logging
import signal
import threading
import time
from collections.abc import Callable, Sequence
from typing import Protocol

from sprsun_monitor.config import WeatherConfig
from sprsun_monitor.storage.models import StorageUnavailableError, WeatherHourlyRow
from sprsun_monitor.weather.client import WeatherClientError

logger = logging.getLogger(__name__)


class WeatherStorageSink(Protocol):
    """Minimal storage interface required by `WeatherSyncService`."""

    def migrate(self) -> list[str]: ...

    def upsert_weather_hourly(self, rows: Sequence[WeatherHourlyRow]) -> int: ...


class WeatherHourlyFetcher(Protocol):
    """Minimal client interface required by `WeatherSyncService`."""

    def fetch_hourly(
        self,
        *,
        past_days: int | None = None,
        forecast_days: int | None = None,
    ) -> list[WeatherHourlyRow]: ...


class WeatherSyncService:
    """Hourly Open-Meteo ingestion daemon isolated from Modbus polling."""

    def __init__(
        self,
        client: WeatherHourlyFetcher,
        repository: WeatherStorageSink,
        cfg: WeatherConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client
        self._repo = repository
        self._cfg = cfg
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
            logger.warning("Failed to update weather heartbeat file %s: %s", path, exc)

    def _install_signal_handlers(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return

        def _handle(signum: int, frame: object) -> None:
            logger.info("Received signal %d; stopping weather sync worker.", signum)
            self._stop_requested = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(OSError, ValueError):
                signal.signal(sig, _handle)

    def startup(self, *, retry_on_db_error: bool = True) -> None:
        """Apply pending migrations idempotently with optional retry backoff."""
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
                    "Database unavailable during weather startup migration (%s); retrying in %.1fs",
                    exc,
                    backoff,
                )
                self._sleep_fn(backoff)
                backoff = min(30.0, backoff * 2.0)

    def sync_once(self, *, migrate: bool = True) -> int:
        """Fetch past+forecast hourly rows, upsert them, and touch heartbeat on success."""
        if migrate:
            self.startup(retry_on_db_error=False)
        rows = self._client.fetch_hourly(
            past_days=self._cfg.past_days,
            forecast_days=self._cfg.forecast_days,
        )
        upserted = self._repo.upsert_weather_hourly(rows)
        self._touch_heartbeat()
        logger.info(
            "Weather sync OK: upserted %d hourly row(s) (model=%s, past=%dd, forecast=%dd)",
            upserted,
            self._cfg.model,
            self._cfg.past_days,
            self._cfg.forecast_days,
        )
        return upserted

    def _sleep_interruptible(self, duration_s: float) -> None:
        deadline = self._clock() + max(0.0, duration_s)
        while not self._stop_requested:
            remaining = deadline - self._clock()
            if remaining <= 0.0:
                return
            self._sleep_fn(min(0.5, remaining))

    def run_forever(self) -> None:
        """Run hourly weather sync cycles until SIGINT/SIGTERM."""
        self._install_signal_handlers()
        self.startup(retry_on_db_error=True)

        retry_delay_s = min(300, self._cfg.poll_interval_s)
        while not self._stop_requested:
            try:
                self.sync_once(migrate=False)
                sleep_s = float(self._cfg.poll_interval_s)
            except (WeatherClientError, StorageUnavailableError) as exc:
                logger.warning(
                    "Weather sync failed (%s); retrying in %ds",
                    exc,
                    retry_delay_s,
                )
                sleep_s = float(retry_delay_s)

            self._sleep_interruptible(sleep_s)
