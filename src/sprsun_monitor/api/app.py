"""Read-only FastAPI application factory with pooled TimescaleDB lifespan."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg_pool
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response

from sprsun_monitor.api.control_routes import control_router
from sprsun_monitor.api.routes import router as api_router
from sprsun_monitor.config import (
    RW_POOL_MAX_SIZE,
    RW_POOL_MIN_SIZE,
    ApiConfig,
    AuxConfig,
    AuxDevicesConfig,
    ControlConfig,
    DatabaseConfig,
    PollerConfig,
    WeatherConfig,
    load_aux_devices,
)
from sprsun_monitor.registers.loader import load_register_map
from sprsun_monitor.registers.schema import RegisterMap
from sprsun_monitor.storage.control_repository import ControlWriteRepository
from sprsun_monitor.storage.models import (
    CalibrationNotFoundError,
    ControlQueueConflictError,
    ControlRateLimitError,
    ControlSchemaNotReadyError,
    ControlStaleStateError,
    StorageTimeoutError,
    StorageUnavailableError,
)
from sprsun_monitor.storage.read_repository import ReadOnlyStorageRepository

_STATIC_DIR = Path(__file__).resolve().parent / "static"


class CacheControlStaticFiles(StaticFiles):
    """StaticFiles mount applying long-lived immutable caching for vendored assets."""

    async def get_response(self, path: str, scope: Any) -> Response:
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            normalized = path.replace("\\", "/").lstrip("/")
            if normalized.startswith("vendor/"):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "no-cache"
        return response


def create_app(
    *,
    repo: Any | None = None,
    write_repo: Any | None = None,
    reg_map: RegisterMap | None = None,
    api_cfg: ApiConfig | None = None,
    db_cfg: DatabaseConfig | None = None,
    weather_cfg: WeatherConfig | None = None,
    control_cfg: ControlConfig | None = None,
    aux_cfg: AuxConfig | None = None,
    aux_devices: AuxDevicesConfig | None = None,
    fast_interval_s: float | None = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    static_dir: Path | None = None,
) -> FastAPI:
    """Create the FastAPI dashboard, query, and Phase 4b control/calibration service."""
    resolved_api_cfg = api_cfg or ApiConfig()
    resolved_db_cfg = db_cfg or DatabaseConfig()
    resolved_weather_cfg = weather_cfg or WeatherConfig()
    resolved_control_cfg = control_cfg if control_cfg is not None else ControlConfig()
    resolved_aux_cfg = aux_cfg if aux_cfg is not None else AuxConfig()
    if aux_devices is not None:
        resolved_aux_devices = aux_devices
    elif resolved_aux_cfg.devices_path.is_file():
        resolved_aux_devices = load_aux_devices(resolved_aux_cfg.devices_path)
    else:
        resolved_aux_devices = AuxDevicesConfig()
    resolved_reg_map = reg_map or load_register_map(resolved_api_cfg.registers_path)
    resolved_fast_interval = (
        fast_interval_s if fast_interval_s is not None else PollerConfig().fast_interval_s
    )
    resolved_static_dir = static_dir or _STATIC_DIR

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        ro_pool: psycopg_pool.ConnectionPool[Any] | None = None
        rw_pool: psycopg_pool.ConnectionPool[Any] | None = None

        if repo is None and write_repo is None:
            ro_options = (
                f"-c statement_timeout={resolved_api_cfg.statement_timeout_ms} "
                "-c default_transaction_read_only=on"
            )
            ro_pool = psycopg_pool.ConnectionPool(
                conninfo=resolved_db_cfg.build_dsn(),
                min_size=resolved_api_cfg.pool_min_size,
                max_size=resolved_api_cfg.pool_max_size,
                timeout=resolved_api_cfg.pool_timeout_s,
                open=True,
                kwargs={
                    "autocommit": True,
                    "connect_timeout": resolved_db_cfg.connect_timeout_s,
                    "options": ro_options,
                },
            )
            app.state.repo = ReadOnlyStorageRepository(ro_pool)

            rw_options = f"-c statement_timeout={resolved_db_cfg.statement_timeout_ms}"
            rw_pool = psycopg_pool.ConnectionPool(
                conninfo=resolved_db_cfg.build_dsn(),
                min_size=RW_POOL_MIN_SIZE,
                max_size=RW_POOL_MAX_SIZE,
                timeout=resolved_api_cfg.pool_timeout_s,
                open=True,
                kwargs={
                    "autocommit": True,
                    "connect_timeout": resolved_db_cfg.connect_timeout_s,
                    "options": rw_options,
                },
            )
            app.state.write_repo = ControlWriteRepository(rw_pool)
        else:
            app.state.repo = repo
            app.state.write_repo = write_repo

        try:
            yield
        finally:
            if rw_pool is not None:
                rw_pool.close()
            if ro_pool is not None:
                ro_pool.close()

    app = FastAPI(
        title="Sprsun Select CGK-025V3L Monitor",
        description="Telemetry, virtual energy, diagnostics, and gated control API.",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.repo = repo
    app.state.write_repo = write_repo
    app.state.reg_map = resolved_reg_map
    app.state.api_cfg = resolved_api_cfg
    app.state.weather_cfg = resolved_weather_cfg
    app.state.control_cfg = resolved_control_cfg
    app.state.aux_cfg = resolved_aux_cfg
    app.state.aux_devices = resolved_aux_devices
    app.state.fast_interval_s = resolved_fast_interval
    app.state.now_fn = now_fn

    app.add_middleware(GZipMiddleware, minimum_size=1000)

    @app.exception_handler(StorageTimeoutError)
    def _handle_storage_timeout(_request: Request, exc: StorageTimeoutError) -> JSONResponse:
        return JSONResponse(status_code=504, content={"detail": str(exc)})

    @app.exception_handler(ControlSchemaNotReadyError)
    def _handle_control_schema_not_ready(
        _request: Request, exc: ControlSchemaNotReadyError
    ) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.exception_handler(StorageUnavailableError)
    def _handle_storage_unavailable(
        _request: Request, exc: StorageUnavailableError
    ) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.exception_handler(ControlQueueConflictError)
    def _handle_control_conflict(
        _request: Request, exc: ControlQueueConflictError
    ) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(ControlStaleStateError)
    def _handle_control_stale(
        _request: Request, exc: ControlStaleStateError
    ) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(ControlRateLimitError)
    def _handle_control_rate_limit(
        _request: Request, exc: ControlRateLimitError
    ) -> JSONResponse:
        return JSONResponse(status_code=429, content={"detail": str(exc)})

    @app.exception_handler(CalibrationNotFoundError)
    def _handle_calibration_not_found(
        _request: Request, exc: CalibrationNotFoundError
    ) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(ValueError)
    def _handle_value_error(_request: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    app.include_router(api_router)
    app.include_router(control_router)

    @app.get("/", include_in_schema=False)
    def serve_index() -> FileResponse:
        index_path = resolved_static_dir / "index.html"
        if not index_path.is_file():
            raise HTTPException(status_code=404, detail="Dashboard UI not installed")
        return FileResponse(index_path, headers={"Cache-Control": "no-cache"})

    app.mount(
        "/static",
        CacheControlStaticFiles(directory=resolved_static_dir, check_dir=False),
        name="static",
    )

    return app
