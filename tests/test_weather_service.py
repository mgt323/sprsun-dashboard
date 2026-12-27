"""Hermetic unit tests for OpenMeteoClient and WeatherSyncService."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from sprsun_monitor.config import WeatherConfig
from sprsun_monitor.storage.models import StorageUnavailableError, WeatherHourlyRow
from sprsun_monitor.weather import (
    HOURLY_VARIABLES,
    OpenMeteoClient,
    WeatherClientError,
    WeatherSyncService,
)

_NOW = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)


def _valid_payload(*, include_all_null_row: bool = False) -> dict[str, Any]:
    times = ["2026-12-27T11:00", "2026-12-27T12:00"]
    hourly: dict[str, list[Any]] = {
        "time": times,
        "temperature_2m": [1.5, 2.0],
        "relative_humidity_2m": [90.0, 88.0],
        "dew_point_2m": [0.1, 0.3],
        "cloud_cover": [85.0, 70.0],
        "wind_speed_10m": [12.0, 10.5],
        "precipitation": [0.0, 0.1],
        "weather_code": [3, 61],
        "shortwave_radiation": [40.0, 65.0],
        "direct_radiation": [10.0, 20.0],
        "diffuse_radiation": [30.0, 45.0],
        "surface_pressure": [1018.2, 1017.8],
    }
    if include_all_null_row:
        times.append("2026-12-27T13:00")
        for var in HOURLY_VARIABLES:
            hourly[var].append(None)
    return {"hourly": hourly}


def test_open_meteo_client_params_parsing_and_skip_all_null_rows() -> None:
    captured_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(200, json=_valid_payload(include_all_null_row=True))

    cfg = WeatherConfig(_env_file=None)  # type: ignore[call-arg]
    with OpenMeteoClient(
        cfg,
        transport=httpx.MockTransport(handler),
        now_fn=lambda: _NOW,
    ) as client:
        rows = client.fetch_hourly()

    assert len(captured_requests) == 1
    q = captured_requests[0].url.params
    assert q["latitude"] == "51.27"
    assert q["longitude"] == "16.72"
    assert q["timezone"] == "UTC"
    assert q["models"] == "icon_seamless"
    assert q["past_days"] == "7"
    assert q["forecast_days"] == "3"
    assert q["hourly"] == ",".join(HOURLY_VARIABLES)

    # Trailing all-null row skipped
    assert len(rows) == 2
    assert rows[0].ts == datetime(2026, 12, 27, 11, 0, 0, tzinfo=UTC)
    assert rows[0].temperature_2m == pytest.approx(1.5)
    assert rows[0].weather_code == 3
    assert rows[0].model == "icon_seamless"
    assert rows[0].fetched_at == _NOW


def test_open_meteo_client_retries_transient_and_fails_fast_on_errors() -> None:
    sleeps: list[float] = []
    attempts = 0

    def retry_then_ok(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, text="rate limited")
        if attempts == 2:
            return httpx.Response(503, text="unavailable")
        return httpx.Response(200, json=_valid_payload())

    cfg = WeatherConfig(_env_file=None)  # type: ignore[call-arg]
    with OpenMeteoClient(
        cfg,
        transport=httpx.MockTransport(retry_then_ok),
        sleep_fn=sleeps.append,
        now_fn=lambda: _NOW,
    ) as client:
        rows = client.fetch_hourly()

    assert len(rows) == 2
    assert attempts == 3
    assert sleeps == [1.0, 3.0]

    # Timeout retries exhausted -> WeatherClientError
    timeout_sleeps: list[float] = []

    def always_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    with (
        OpenMeteoClient(
            cfg,
            transport=httpx.MockTransport(always_timeout),
            sleep_fn=timeout_sleeps.append,
        ) as client,
        pytest.raises(WeatherClientError, match="3 attempts"),
    ):
        client.fetch_hourly()
    assert timeout_sleeps == [1.0, 3.0]

    # Non-429 4xx fails fast without retry
    bad_sleeps: list[float] = []
    with (
        OpenMeteoClient(
            cfg,
            transport=httpx.MockTransport(lambda _r: httpx.Response(400, text="bad")),
            sleep_fn=bad_sleeps.append,
        ) as client,
        pytest.raises(WeatherClientError, match="non-retryable HTTP 400"),
    ):
        client.fetch_hourly()
    assert bad_sleeps == []

    # HTTP 200 with {"error": true} fails fast
    with (
        OpenMeteoClient(
            cfg,
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(200, json={"error": True, "reason": "bad model"})
            ),
            sleep_fn=bad_sleeps.append,
        ) as client,
        pytest.raises(WeatherClientError, match="bad model"),
    ):
        client.fetch_hourly()

    # Array length mismatch fails fast
    bad_payload = _valid_payload()
    bad_payload["hourly"]["temperature_2m"].pop()
    with (
        OpenMeteoClient(
            cfg,
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=bad_payload)),
        ) as client,
        pytest.raises(WeatherClientError, match="length mismatch"),
    ):
        client.fetch_hourly()


def test_weather_sync_service_heartbeat_and_error_backoff(tmp_path: Path) -> None:
    heartbeat = tmp_path / "weather.healthy"
    cfg = WeatherConfig(_env_file=None, heartbeat_path=heartbeat)  # type: ignore[call-arg]

    class FakeClient:
        def __init__(self) -> None:
            self.fail = False
            self.calls = 0

        def fetch_hourly(
            self, *, past_days: int | None = None, forecast_days: int | None = None
        ) -> list[WeatherHourlyRow]:
            self.calls += 1
            if self.fail:
                raise WeatherClientError("boom")
            return [
                WeatherHourlyRow(ts=_NOW, temperature_2m=2.0, model="icon_seamless")
            ]

    class FakeRepo:
        def __init__(self) -> None:
            self.migrated = 0
            self.upserted: list[WeatherHourlyRow] = []
            self.fail_upsert = False

        def migrate(self) -> list[str]:
            self.migrated += 1
            return ["002_weather_hourly.sql"]

        def upsert_weather_hourly(self, rows: Sequence[WeatherHourlyRow]) -> int:
            if self.fail_upsert:
                raise StorageUnavailableError("db down")
            self.upserted.extend(rows)
            return len(rows)

    fake_client = FakeClient()
    fake_repo = FakeRepo()
    service = WeatherSyncService(fake_client, fake_repo, cfg)

    # Failure does not write heartbeat
    fake_client.fail = True
    with pytest.raises(WeatherClientError):
        service.sync_once(migrate=True)
    assert fake_repo.migrated == 1
    assert not heartbeat.exists()

    # Success writes heartbeat and returns count
    fake_client.fail = False
    count = service.sync_once(migrate=False)
    assert count == 1
    assert heartbeat.exists()
    assert len(fake_repo.upserted) == 1
