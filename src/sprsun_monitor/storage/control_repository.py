"""Narrow read-write pooled repository for API control queue and calibration mutations."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import psycopg
import psycopg_pool
from psycopg.types.json import Jsonb

from sprsun_monitor.config import CONTROL_ENQUEUE_LOCK_KEY, MAX_DRY_RUNS_PER_HOUR
from sprsun_monitor.energy.models import PowerCalibration
from sprsun_monitor.poller.snapshot import build_address_lookup
from sprsun_monitor.registers.codec import raw_values_equal
from sprsun_monitor.registers.schema import RegisterDef, RegisterMap
from sprsun_monitor.storage.models import (
    CalibrationNotFoundError,
    CalibrationPatch,
    ControlCommandRow,
    ControlQueueConflictError,
    ControlRateLimitError,
    ControlSchemaNotReadyError,
    ControlStaleStateError,
    StorageTimeoutError,
    StorageUnavailableError,
)
from sprsun_monitor.storage.repository import (
    _CONTROL_COMMAND_SELECT_COLUMNS,
    _LIVE_RATE_STATUSES,
    _control_command_row_from_db,
    _ensure_utc,
    _expire_queued_commands_on_cur,
    _insert_audit_event_on_cur,
)

_EDITABLE_CALIBRATION_COLUMNS: tuple[str, ...] = (
    "inverter_efficiency",
    "motor_pf",
    "inverter_active_overhead_w",
    "fan_idle_w",
    "fan_max_w",
    "fan_ref_rpm",
    "pump_min_w",
    "pump_var_w",
    "chassis_heater_w",
    "crank_heater_w",
    "backup_heater_w",
    "standby_w",
    "default_comp_model",
    "estimated_flow_lpm",
    "glycol_heat_cap_wh_per_l_k",
    "notes",
)


def _calibration_from_db_row(row: Any) -> tuple[int, PowerCalibration]:
    cal_id = int(row[0])
    cal = PowerCalibration(
        name=str(row[1]),
        inverter_efficiency=float(row[2]),
        motor_pf=float(row[3]),
        inverter_active_overhead_w=float(row[4]),
        fan_idle_w=float(row[5]),
        fan_max_w=float(row[6]),
        fan_ref_rpm=float(row[7]),
        pump_min_w=float(row[8]),
        pump_var_w=float(row[9]),
        chassis_heater_w=float(row[10]),
        crank_heater_w=float(row[11]),
        backup_heater_w=float(row[12]),
        standby_w=float(row[13]),
        default_comp_model=row[14],
        updated_at=_ensure_utc(row[15]) if row[15] is not None else None,
        notes=str(row[16]) if row[16] is not None else None,
        estimated_flow_lpm=float(row[17]),
        glycol_heat_cap_wh_per_l_k=float(row[18]),
    )
    return cal_id, cal


class ControlWriteRepository:
    """Strictly scoped RW repository exposing only enqueue, cancel, and calibration updates."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    def _run_db(self, fn: Callable[[Any], Any]) -> Any:
        try:
            with self._pool.connection() as conn:
                return fn(conn)
        except psycopg.errors.QueryCanceled as exc:
            raise StorageTimeoutError(f"Database query timed out: {exc}") from exc
        except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn) as exc:
            raise ControlSchemaNotReadyError("Migration 003 not applied yet") from exc
        except (
            psycopg.OperationalError,
            psycopg.InterfaceError,
            psycopg_pool.PoolTimeout,
        ) as exc:
            raise StorageUnavailableError(f"Database operation failed: {exc}") from exc

    def enqueue_command(
        self,
        reg: RegisterDef,
        reg_map: RegisterMap,
        *,
        target_value: bool | int | float,
        target_raw: bool | int,
        expected_current_raw: bool | int,
        dry_run: bool,
        ttl_s: int,
        source: str,
        reason: str | None,
        client_host: str | None,
        now_utc: datetime,
        max_writes_per_hour: int,
    ) -> ControlCommandRow:
        """Validate snapshot CAS and hourly budget, then enqueue a command atomically."""
        now_u = _ensure_utc(now_utc)
        expires_at = now_u + timedelta(seconds=ttl_s)
        since_u = now_u - timedelta(hours=1)
        write_fc = 5 if int(reg.fc) == 1 else 6

        def _op(conn: Any) -> ControlCommandRow:
            with conn.transaction(), conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (CONTROL_ENQUEUE_LOCK_KEY,))

                # Eagerly expire overdue queued rows in the same lane before checking uniqueness.
                _expire_queued_commands_on_cur(
                    cur,
                    now_u,
                    register_key=reg.key,
                    dry_run=dry_run,
                )

                # Snapshot CAS check.
                cur.execute(
                    """
                    SELECT blocks
                    FROM config_snapshots
                    ORDER BY ts DESC, id DESC
                    LIMIT 1
                    """
                )
                snap_row = cur.fetchone()
                if snap_row is None:
                    raise ControlStaleStateError("No config snapshot baseline available")
                lookup, _missing = build_address_lookup(dict(snap_row[0] or {}), reg_map)
                slot = (reg.fc, reg.address)
                if slot not in lookup:
                    raise ControlStaleStateError(
                        f"Register {reg.key!r} (FC{int(reg.fc):02d}@{reg.address}) "
                        "is missing from latest config snapshot"
                    )
                current_raw = lookup[slot]
                if not raw_values_equal(current_raw, expected_current_raw):
                    raise ControlStaleStateError(
                        f"Snapshot value changed: current {current_raw!r} != "
                        f"expected {expected_current_raw!r}"
                    )

                # Rolling 1-hour budget check (live vs dry-run lanes isolated).
                if dry_run:
                    cur.execute(
                        """
                        SELECT COUNT(*)
                        FROM control_commands
                        WHERE dry_run AND created_at >= %s
                        """,
                        (since_u,),
                    )
                    used = int((cur.fetchone() or (0,))[0] or 0)
                    if used >= MAX_DRY_RUNS_PER_HOUR:
                        raise ControlRateLimitError(
                            f"Dry-run hourly limit exceeded ({used}/{MAX_DRY_RUNS_PER_HOUR})"
                        )
                else:
                    cur.execute(
                        f"""
                        SELECT COUNT(*)
                        FROM control_commands
                        WHERE NOT dry_run
                          AND COALESCE(completed_at, created_at) >= %s
                          AND status IN ({_LIVE_RATE_STATUSES})
                          AND (status <> 'queued' OR expires_at > %s)
                        """,
                        (since_u, now_u),
                    )
                    used = int((cur.fetchone() or (0,))[0] or 0)
                    if used >= max_writes_per_hour:
                        raise ControlRateLimitError(
                            f"Live write hourly limit exceeded ({used}/{max_writes_per_hour})"
                        )

                try:
                    cur.execute(
                        f"""
                        INSERT INTO control_commands (
                            created_at, expires_at,
                            register_key, fc, address, write_fc,
                            target_value, target_raw, expected_current_raw,
                            dry_run, source, reason, status
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'queued')
                        RETURNING {_CONTROL_COMMAND_SELECT_COLUMNS}
                        """,
                        (
                            now_u,
                            expires_at,
                            reg.key,
                            int(reg.fc),
                            reg.address,
                            write_fc,
                            Jsonb(target_value),
                            Jsonb(target_raw),
                            Jsonb(expected_current_raw),
                            dry_run,
                            source,
                            reason,
                        ),
                    )
                    row = cur.fetchone()
                except psycopg.errors.UniqueViolation as exc:
                    lane = "dry-run" if dry_run else "live"
                    raise ControlQueueConflictError(
                        f"An active {lane} command for {reg.key!r} is already queued or executing"
                    ) from exc

                cmd = _control_command_row_from_db(row)
                _insert_audit_event_on_cur(
                    cur,
                    ts=now_u,
                    command_id=cmd.id,
                    event_type="enqueued",
                    register_key=cmd.register_key,
                    fc=cmd.fc,
                    address=cmd.address,
                    dry_run=cmd.dry_run,
                    source=cmd.source,
                    before_raw=cmd.expected_current_raw,
                    target_raw=cmd.target_raw,
                    after_raw=None,
                    details={"client_host": client_host, "reason": reason},
                )
                return cmd

        return self._run_db(_op)

    def cancel_command(
        self,
        command_id: int,
        *,
        now_utc: datetime,
        client_host: str | None = None,
    ) -> ControlCommandRow | None:
        """Cancel a `queued` command; return None if unknown, raise Conflict if non-queued."""
        now_u = _ensure_utc(now_utc)

        def _op(conn: Any) -> ControlCommandRow | None:
            with conn.transaction(), conn.cursor() as cur:
                cur.execute(
                    f"""
                    UPDATE control_commands
                    SET status = 'cancelled', completed_at = %s
                    WHERE id = %s AND status = 'queued'
                    RETURNING {_CONTROL_COMMAND_SELECT_COLUMNS}
                    """,
                    (now_u, command_id),
                )
                row = cur.fetchone()
                if row is not None:
                    cmd = _control_command_row_from_db(row)
                    _insert_audit_event_on_cur(
                        cur,
                        ts=now_u,
                        command_id=cmd.id,
                        event_type="cancelled",
                        register_key=cmd.register_key,
                        fc=cmd.fc,
                        address=cmd.address,
                        dry_run=cmd.dry_run,
                        source=cmd.source,
                        before_raw=cmd.expected_current_raw,
                        target_raw=cmd.target_raw,
                        after_raw=None,
                        details={"client_host": client_host},
                    )
                    return cmd

                cur.execute(
                    "SELECT status FROM control_commands WHERE id = %s",
                    (command_id,),
                )
                existing = cur.fetchone()
                if existing is None:
                    return None
                raise ControlQueueConflictError(
                    f"Command {command_id} cannot be cancelled in status {existing[0]!r}"
                )

        return self._run_db(_op)

    def update_active_calibration(
        self,
        patch: CalibrationPatch,
        expected_updated_at: datetime,
        *,
        now_utc: datetime,
    ) -> PowerCalibration:
        """Atomically update the active `power_calibration` row with CAS-before-noop."""
        now_u = _ensure_utc(now_utc)
        expected_u = _ensure_utc(expected_updated_at)

        def _op(conn: Any) -> PowerCalibration:
            with conn.transaction(), conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        id, name,
                        inverter_efficiency, motor_pf, inverter_active_overhead_w,
                        fan_idle_w, fan_max_w, fan_ref_rpm,
                        pump_min_w, pump_var_w,
                        chassis_heater_w, crank_heater_w, backup_heater_w, standby_w,
                        default_comp_model, updated_at, notes,
                        estimated_flow_lpm, glycol_heat_cap_wh_per_l_k
                    FROM power_calibration
                    WHERE is_active = TRUE
                    FOR UPDATE
                    """
                )
                row = cur.fetchone()
                if row is None:
                    raise CalibrationNotFoundError("No active power_calibration row found")

                cal_id, current = _calibration_from_db_row(row)
                if current.updated_at is None or _ensure_utc(current.updated_at) != expected_u:
                    raise ControlStaleStateError(
                        "Active calibration was modified by another request; reload and retry"
                    )

                updates: dict[str, Any] = {}
                for col in _EDITABLE_CALIBRATION_COLUMNS:
                    if col in patch.model_fields_set:
                        new_val = getattr(patch, col)
                        if getattr(current, col) != new_val:
                            updates[col] = new_val

                if not updates:
                    return current

                set_clauses = [f"{col} = %s" for col in updates]
                params: list[Any] = list(updates.values())
                set_clauses.append("updated_at = %s")
                params.append(now_u)
                params.append(cal_id)

                cur.execute(
                    f"""
                    UPDATE power_calibration
                    SET {', '.join(set_clauses)}
                    WHERE id = %s
                    RETURNING
                        id, name,
                        inverter_efficiency, motor_pf, inverter_active_overhead_w,
                        fan_idle_w, fan_max_w, fan_ref_rpm,
                        pump_min_w, pump_var_w,
                        chassis_heater_w, crank_heater_w, backup_heater_w, standby_w,
                        default_comp_model, updated_at, notes,
                        estimated_flow_lpm, glycol_heat_cap_wh_per_l_k
                    """,
                    params,
                )
                updated_row = cur.fetchone()
                assert updated_row is not None
                return _calibration_from_db_row(updated_row)[1]

        return self._run_db(_op)
