"""Phase 4b HTTP routes for gated Modbus control and DB-backed calibration editing."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request

from sprsun_monitor.api.schemas import (
    AllowlistItem,
    CalibrationResponse,
    CalibrationUpdateRequest,
    ControlAuditItem,
    ControlAuditListResponse,
    ControlCommandCreateRequest,
    ControlCommandDetailResponse,
    ControlCommandItem,
    ControlCommandsListResponse,
    ControlPreviewRequest,
    ControlPreviewResponse,
    ControlStatusResponse,
    WritePolicySchema,
)
from sprsun_monitor.config import (
    DEFAULT_COMMAND_TTL_S,
    MAX_DRY_RUNS_PER_HOUR,
    ApiConfig,
    ControlConfig,
)
from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.poller.snapshot import build_address_lookup
from sprsun_monitor.registers.codec import (
    decode_register,
    encode_register_value,
    raw_values_equal,
)
from sprsun_monitor.registers.schema import DataType, RegisterDef, RegisterMap
from sprsun_monitor.storage.models import AuditEventType, CommandStatus, ControlQueueSummary

control_router = APIRouter()


def _get_ro_state(request: Request) -> tuple[Any, RegisterMap, ApiConfig, ControlConfig, Any]:
    state = request.app.state
    return state.repo, state.reg_map, state.api_cfg, state.control_cfg, state.now_fn


def _require_write_repo(request: Request) -> Any:
    write_repo = getattr(request.app.state, "write_repo", None)
    if write_repo is None:
        raise HTTPException(
            status_code=503,
            detail="Control write repository is unavailable",
        )
    return write_repo


def _write_fc_for(reg: RegisterDef) -> Literal[5, 6]:
    return 5 if reg.fc == FunctionCode.COILS else 6


def _build_allowlist(reg_map: RegisterMap) -> list[AllowlistItem]:
    items: list[AllowlistItem] = []
    for reg in reg_map.writable_registers():
        assert reg.write_policy is not None
        items.append(
            AllowlistItem(
                register_key=reg.key,
                name=reg.name,
                fc=int(reg.fc),
                address=reg.address,
                write_fc=_write_fc_for(reg),
                data_type=reg.data_type.value,
                unit=reg.unit,
                scale=reg.scale,
                offset=reg.offset,
                enum_values=dict(reg.enum_values) if reg.enum_values is not None else None,
                write_policy=WritePolicySchema(**reg.write_policy.model_dump()),
            )
        )
    return items


def _resolve_writable_register(reg_map: RegisterMap, register_key: str) -> RegisterDef:
    reg = reg_map.by_key(register_key)
    if reg is None:
        raise HTTPException(status_code=422, detail=f"Unknown register key: {register_key!r}")
    if not reg.is_writable or reg.write_policy is None:
        raise HTTPException(
            status_code=422,
            detail=f"Register {register_key!r} is not in the writable allowlist",
        )
    return reg


def _encode_checked(reg: RegisterDef, value: bool | int | float) -> bool | int:
    try:
        return encode_register_value(reg, value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _validate_expected_raw_wire_type(reg: RegisterDef, expected_raw: bool | int) -> None:
    if reg.fc == FunctionCode.COILS:
        if not isinstance(expected_raw, bool):
            raise HTTPException(
                status_code=422,
                detail=f"expected_current_raw for coil {reg.key!r} must be a boolean",
            )
        return
    if isinstance(expected_raw, bool) or not isinstance(expected_raw, int):
        raise HTTPException(
            status_code=422,
            detail=f"expected_current_raw for holding register {reg.key!r} must be an integer",
        )
    if not (0 <= expected_raw <= 65535):
        raise HTTPException(
            status_code=422,
            detail=f"expected_current_raw {expected_raw} out of uint16 range 0..65535",
        )


def _poller_liveness(
    summary: ControlQueueSummary,
    now_utc: datetime,
    api_cfg: ApiConfig,
) -> tuple[bool, float | None]:
    diag = summary.latest_fast_diag
    if diag is None:
        return False, None
    age_s = max(0.0, round((now_utc - diag.ts).total_seconds(), 2))
    return bool(diag.ok and age_s <= api_cfg.stale_threshold_s), age_s


@control_router.get("/api/v1/control/status", response_model=ControlStatusResponse)
def get_control_status(request: Request) -> ControlStatusResponse:
    """Return kill-switch state, poller liveness, rolling budgets, and allowlist."""
    repo, reg_map, api_cfg, control_cfg, now_fn = _get_ro_state(request)
    now_utc = now_fn()
    summary = repo.get_control_queue_summary(now_utc)
    poller_alive, latest_fast_age_s = _poller_liveness(summary, now_utc, api_cfg)
    return ControlStatusResponse(
        control_enabled=control_cfg.enabled,
        poller_alive=poller_alive,
        latest_fast_age_s=latest_fast_age_s,
        pending_count=summary.pending_count,
        writes_last_hour=summary.writes_last_hour,
        max_writes_per_hour=control_cfg.max_writes_per_hour,
        dry_runs_last_hour=summary.dry_runs_last_hour,
        max_dry_runs_per_hour=MAX_DRY_RUNS_PER_HOUR,
        allowlist=_build_allowlist(reg_map),
    )


@control_router.post("/api/v1/control/preview", response_model=ControlPreviewResponse)
def preview_control_command(
    request: Request,
    body: ControlPreviewRequest,
) -> ControlPreviewResponse:
    """Stateless read-only impact preview executed strictly on the RO pool."""
    repo, reg_map, api_cfg, control_cfg, now_fn = _get_ro_state(request)
    reg = _resolve_writable_register(reg_map, body.register_key)
    target_raw = _encode_checked(reg, body.value)

    now_utc = now_fn()
    snap = repo.fetch_latest_config_snapshot()
    if snap is None:
        raise HTTPException(
            status_code=409,
            detail="No configuration snapshot baseline is available yet",
        )
    lookup, _missing = build_address_lookup(snap.blocks, reg_map)
    slot = (reg.fc, reg.address)
    if slot not in lookup:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Register {reg.key!r} (FC{int(reg.fc):02d}@{reg.address}) "
                "is missing from the latest config snapshot"
            ),
        )
    current_raw = lookup[slot]
    decoded = decode_register(reg, [current_raw])
    current_value: bool | int | float | str | None = (
        decoded.value if isinstance(decoded.value, (bool, int, float, str)) else None
    )
    if reg.data_type == DataType.ENUM and isinstance(current_raw, int):
        current_value = current_raw

    is_noop = raw_values_equal(current_raw, target_raw)
    snapshot_age_s = max(0.0, round((now_utc - snap.ts).total_seconds(), 2))

    summary = repo.get_control_queue_summary(now_utc)
    poller_alive, _fast_age = _poller_liveness(summary, now_utc, api_cfg)
    slow_diag = summary.latest_slow_ok_diag
    slow_poll_age_s: float | None = (
        max(0.0, round((now_utc - slow_diag.ts).total_seconds(), 2))
        if slow_diag is not None
        else None
    )
    has_active = (
        reg.key in summary.active_dry_run_registers
        if body.dry_run
        else reg.key in summary.active_live_registers
    )
    budget_ok = (
        summary.dry_runs_last_hour < MAX_DRY_RUNS_PER_HOUR
        if body.dry_run
        else summary.writes_last_hour < control_cfg.max_writes_per_hour
    )

    warnings: list[str] = []
    if not body.dry_run and not is_noop:
        warnings.append(
            "Live write will persist to Carel controller non-volatile memory (EEPROM)."
        )
    if reg.write_policy and reg.write_policy.side_effect_note:
        warnings.append(reg.write_policy.side_effect_note)
    if slow_poll_age_s is not None:
        if slow_poll_age_s > 900.0:
            warnings.append(
                f"Latest successful slow config poll is {slow_poll_age_s:.0f} s old (> 900 s)."
            )
    elif snapshot_age_s > 900.0:
        warnings.append(f"Config snapshot is {snapshot_age_s:.0f} s old (> 900 s).")
    if not poller_alive:
        warnings.append("Poller fast telemetry is stale or unhealthy.")
    if not body.dry_run and not control_cfg.enabled:
        warnings.append("Control writes are currently disabled (SPRSUN_CONTROL_ENABLED=false).")
    if is_noop:
        warnings.append("Target value equals current snapshot value (no-op).")
    if has_active:
        lane = "dry-run" if body.dry_run else "live"
        warnings.append(f"An active {lane} command for {reg.key!r} is already queued/executing.")
    if not budget_ok:
        lane = "dry-run" if body.dry_run else "live write"
        warnings.append(f"Hourly {lane} rate budget is exhausted.")

    can_execute = (
        (body.dry_run or control_cfg.enabled)
        and (body.dry_run or not is_noop)
        and budget_ok
        and not has_active
    )

    return ControlPreviewResponse(
        register_key=reg.key,
        name=reg.name,
        fc=int(reg.fc),
        address=reg.address,
        write_fc=_write_fc_for(reg),
        unit=reg.unit,
        current_raw=current_raw,
        current_value=current_value,
        target_raw=target_raw,
        target_value=body.value,
        is_noop=is_noop,
        dry_run=body.dry_run,
        control_enabled=control_cfg.enabled,
        can_execute=can_execute,
        expected_current_raw=current_raw,
        snapshot_ts=snap.ts,
        snapshot_age_s=snapshot_age_s,
        slow_poll_age_s=slow_poll_age_s,
        warnings=warnings,
    )


@control_router.post(
    "/api/v1/control/commands",
    response_model=ControlCommandItem,
    status_code=201,
)
def enqueue_control_command(
    request: Request,
    body: ControlCommandCreateRequest,
) -> ControlCommandItem:
    """Validate and enqueue a confirmed control command onto PostgreSQL."""
    _repo, reg_map, _api_cfg, control_cfg, now_fn = _get_ro_state(request)

    # Always run 422 validation BEFORE 403 kill-switch rejection.
    reg = _resolve_writable_register(reg_map, body.register_key)
    target_raw = _encode_checked(reg, body.value)
    _validate_expected_raw_wire_type(reg, body.expected_current_raw)

    if not body.dry_run and not control_cfg.enabled:
        raise HTTPException(
            status_code=403,
            detail="Control writes are disabled (SPRSUN_CONTROL_ENABLED=false)",
        )

    write_repo = _require_write_repo(request)
    client_host = request.client.host if request.client is not None else None
    cmd = write_repo.enqueue_command(
        reg,
        reg_map,
        target_value=body.value,
        target_raw=target_raw,
        expected_current_raw=body.expected_current_raw,
        dry_run=body.dry_run,
        ttl_s=body.ttl_s if body.ttl_s is not None else DEFAULT_COMMAND_TTL_S,
        source=body.source,
        reason=body.reason,
        client_host=client_host,
        now_utc=now_fn(),
        max_writes_per_hour=control_cfg.max_writes_per_hour,
    )
    return ControlCommandItem(**cmd.model_dump())


@control_router.get("/api/v1/control/commands", response_model=ControlCommandsListResponse)
def list_control_commands(
    request: Request,
    limit: int = Query(default=30, ge=1, le=200),
    status: CommandStatus | None = None,
    register_key: str | None = None,
) -> ControlCommandsListResponse:
    """List recent control commands from the RO pool."""
    repo, _reg_map, _api_cfg, _control_cfg, _now_fn = _get_ro_state(request)
    rows = repo.list_control_commands(limit=limit, status=status, register_key=register_key)
    return ControlCommandsListResponse(items=[ControlCommandItem(**r.model_dump()) for r in rows])


@control_router.get(
    "/api/v1/control/commands/{command_id}",
    response_model=ControlCommandDetailResponse,
)
def get_control_command(
    request: Request,
    command_id: int,
) -> ControlCommandDetailResponse:
    """Fetch one control command and its ordered audit timeline."""
    repo, _reg_map, _api_cfg, _control_cfg, _now_fn = _get_ro_state(request)
    result = repo.get_control_command_with_events(command_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"Control command {command_id} not found")
    cmd, events = result
    return ControlCommandDetailResponse(
        command=ControlCommandItem(**cmd.model_dump()),
        events=[ControlAuditItem(**ev.model_dump()) for ev in events],
    )


@control_router.post(
    "/api/v1/control/commands/{command_id}/cancel",
    response_model=ControlCommandItem,
)
def cancel_control_command(
    request: Request,
    command_id: int,
) -> ControlCommandItem:
    """Cancel a `queued` control command via the RW pool."""
    _repo, _reg_map, _api_cfg, _control_cfg, now_fn = _get_ro_state(request)
    write_repo = _require_write_repo(request)
    client_host = request.client.host if request.client is not None else None
    cmd = write_repo.cancel_command(command_id, now_utc=now_fn(), client_host=client_host)
    if cmd is None:
        raise HTTPException(status_code=404, detail=f"Control command {command_id} not found")
    return ControlCommandItem(**cmd.model_dump())


@control_router.get("/api/v1/control/audit", response_model=ControlAuditListResponse)
def list_control_audit(
    request: Request,
    limit: int = Query(default=50, ge=1, le=500),
    register_key: str | None = None,
    event_type: AuditEventType | None = None,
) -> ControlAuditListResponse:
    """List immutable control audit log entries from the RO pool."""
    repo, _reg_map, _api_cfg, _control_cfg, _now_fn = _get_ro_state(request)
    rows = repo.list_control_audit(
        limit=limit,
        register_key=register_key,
        event_type=event_type,
    )
    return ControlAuditListResponse(items=[ControlAuditItem(**r.model_dump()) for r in rows])


@control_router.put("/api/v1/calibration", response_model=CalibrationResponse)
def update_calibration(
    request: Request,
    body: CalibrationUpdateRequest,
) -> CalibrationResponse:
    """Update the active `power_calibration` row with CAS (independent of control kill-switch)."""
    _repo, _reg_map, _api_cfg, _control_cfg, now_fn = _get_ro_state(request)
    write_repo = _require_write_repo(request)
    updated = write_repo.update_active_calibration(
        body.patch,
        body.expected_updated_at,
        now_utc=now_fn(),
    )
    return CalibrationResponse(**updated.model_dump())
