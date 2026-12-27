"""Read-only Open-Meteo HTTP client with bounded retry and strict payload validation."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Self

import httpx

from sprsun_monitor.config import WeatherConfig
from sprsun_monitor.storage.models import WeatherHourlyRow

OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

HOURLY_VARIABLES: tuple[str, ...] = (
    "temperature_2m",
    "relative_humidity_2m",
    "dew_point_2m",
    "cloud_cover",
    "wind_speed_10m",
    "precipitation",
    "weather_code",
    "shortwave_radiation",
    "direct_radiation",
    "diffuse_radiation",
    "surface_pressure",
)

_RETRY_BACKOFF_S: tuple[float, ...] = (1.0, 3.0)
_MAX_ATTEMPTS = len(_RETRY_BACKOFF_S) + 1


class WeatherClientError(RuntimeError):
    """Normalized error raised on Open-Meteo HTTP, transport, or schema failures."""


def _parse_utc_hour(raw: object) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise WeatherClientError(f"Invalid hourly timestamp: {raw!r}")
    text = raw.strip()
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise WeatherClientError(f"Failed to parse hourly timestamp {raw!r}: {exc}") from exc
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _opt_float(value: object, field_name: str, idx: int) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WeatherClientError(
            f"Invalid numeric value for {field_name}[{idx}]: {value!r}"
        )
    return float(value)


def _opt_int(value: object, field_name: str, idx: int) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WeatherClientError(
            f"Invalid integer value for {field_name}[{idx}]: {value!r}"
        )
    return int(value)


def _is_retryable_status(status_code: int) -> bool:
    return status_code == 429 or 500 <= status_code <= 599


class OpenMeteoClient:
    """Synchronous Open-Meteo `/v1/forecast` client returning `WeatherHourlyRow` records."""

    def __init__(
        self,
        cfg: WeatherConfig,
        *,
        client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._cfg = cfg
        self._sleep_fn = sleep_fn
        self._now_fn = now_fn
        if client is not None:
            self._client = client
            self._owns_client = False
        else:
            self._client = httpx.Client(
                timeout=cfg.request_timeout_s,
                transport=transport,
            )
            self._owns_client = True

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def fetch_hourly(
        self,
        *,
        past_days: int | None = None,
        forecast_days: int | None = None,
    ) -> list[WeatherHourlyRow]:
        """Fetch hourly past + forecast series from Open-Meteo in UTC."""
        resolved_past = self._cfg.past_days if past_days is None else past_days
        resolved_forecast = self._cfg.forecast_days if forecast_days is None else forecast_days
        params: dict[str, str | int | float] = {
            "latitude": self._cfg.latitude,
            "longitude": self._cfg.longitude,
            "timezone": "UTC",
            "models": self._cfg.model,
            "past_days": resolved_past,
            "forecast_days": resolved_forecast,
            "hourly": ",".join(HOURLY_VARIABLES),
        }

        response = self._request_with_retry(params)
        try:
            payload = response.json()
        except ValueError as exc:
            raise WeatherClientError(f"Malformed JSON from Open-Meteo: {exc}") from exc

        if not isinstance(payload, dict):
            raise WeatherClientError(
                f"Expected JSON object from Open-Meteo, got {type(payload).__name__}"
            )
        if payload.get("error") is True:
            reason = payload.get("reason", "unknown upstream error")
            raise WeatherClientError(f"Open-Meteo returned error: {reason}")

        hourly = payload.get("hourly")
        if not isinstance(hourly, dict):
            raise WeatherClientError("Open-Meteo response missing 'hourly' object")

        times = hourly.get("time")
        if not isinstance(times, list):
            raise WeatherClientError("Open-Meteo response missing 'hourly.time' list")
        expected_len = len(times)

        columns: dict[str, list[Any]] = {}
        for var in HOURLY_VARIABLES:
            if var not in hourly or not isinstance(hourly[var], list):
                raise WeatherClientError(f"Open-Meteo response missing 'hourly.{var}' list")
            col = hourly[var]
            if len(col) != expected_len:
                raise WeatherClientError(
                    f"Open-Meteo array length mismatch for {var!r}: "
                    f"expected {expected_len}, got {len(col)}"
                )
            columns[var] = col

        fetched_at = self._now_fn()
        fetched_at = (
            fetched_at.replace(tzinfo=UTC)
            if fetched_at.tzinfo is None
            else fetched_at.astimezone(UTC)
        )

        rows: list[WeatherHourlyRow] = []
        for idx, raw_ts in enumerate(times):
            ts = _parse_utc_hour(raw_ts)
            values: dict[str, float | int | None] = {}
            for var in HOURLY_VARIABLES:
                if var == "weather_code":
                    values[var] = _opt_int(columns[var][idx], var, idx)
                else:
                    values[var] = _opt_float(columns[var][idx], var, idx)

            if all(v is None for v in values.values()):
                continue

            rows.append(
                WeatherHourlyRow(
                    ts=ts,
                    temperature_2m=values["temperature_2m"],  # type: ignore[arg-type]
                    relative_humidity_2m=values["relative_humidity_2m"],  # type: ignore[arg-type]
                    dew_point_2m=values["dew_point_2m"],  # type: ignore[arg-type]
                    cloud_cover=values["cloud_cover"],  # type: ignore[arg-type]
                    wind_speed_10m=values["wind_speed_10m"],  # type: ignore[arg-type]
                    precipitation=values["precipitation"],  # type: ignore[arg-type]
                    weather_code=values["weather_code"],  # type: ignore[arg-type]
                    shortwave_radiation=values["shortwave_radiation"],  # type: ignore[arg-type]
                    direct_radiation=values["direct_radiation"],  # type: ignore[arg-type]
                    diffuse_radiation=values["diffuse_radiation"],  # type: ignore[arg-type]
                    surface_pressure=values["surface_pressure"],  # type: ignore[arg-type]
                    model=self._cfg.model,
                    fetched_at=fetched_at,
                )
            )
        return rows

    def _request_with_retry(self, params: dict[str, str | int | float]) -> httpx.Response:
        last_error: str | None = None
        for attempt in range(_MAX_ATTEMPTS):
            try:
                response = self._client.get(OPEN_METEO_FORECAST_URL, params=params)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt < len(_RETRY_BACKOFF_S):
                    self._sleep_fn(_RETRY_BACKOFF_S[attempt])
                    continue
                raise WeatherClientError(
                    f"Open-Meteo request failed after {_MAX_ATTEMPTS} attempts: {last_error}"
                ) from exc

            if response.status_code == 200:
                return response

            if _is_retryable_status(response.status_code):
                last_error = f"HTTP {response.status_code}"
                if attempt < len(_RETRY_BACKOFF_S):
                    self._sleep_fn(_RETRY_BACKOFF_S[attempt])
                    continue
                raise WeatherClientError(
                    f"Open-Meteo request failed after {_MAX_ATTEMPTS} attempts: {last_error}"
                )

            raise WeatherClientError(
                f"Open-Meteo returned non-retryable HTTP {response.status_code}"
            )

        raise WeatherClientError(f"Open-Meteo request failed: {last_error}")
