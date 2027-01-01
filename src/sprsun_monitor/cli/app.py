"""Strictly read-only Typer + Rich CLI for Sprsun Select CGK-025V3L discovery."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

import httpx
import typer
from rich.console import Console
from rich.live import Live
from rich.table import Table

from sprsun_monitor.config import (
    DEFAULT_COMMAND_TTL_S,
    MAX_COMMAND_TTL_S,
    MIN_COMMAND_TTL_S,
    ApiConfig,
    AuxConfig,
    CliConfig,
    ConnectionConfig,
    ControlConfig,
    DatabaseConfig,
    PollerConfig,
    ScanRange,
    WeatherConfig,
    load_aux_devices,
    parse_range_spec,
    resolve_aux_device_key,
    validate_iana_timezone,
)
from sprsun_monitor.discovery.compare import (
    CompareEntry,
    compare_jsonl_files,
    parse_cycle_selector,
)
from sprsun_monitor.discovery.diff import AddressDelta, LiveDiffEngine
from sprsun_monitor.discovery.reader import RegisterReader
from sprsun_monitor.discovery.scanner import AdaptiveSafeScanner, ScanOptions
from sprsun_monitor.energy.integrator import integrate_jsonl_replay
from sprsun_monitor.energy.models import EnergySummary, PowerCalibration
from sprsun_monitor.modbus.client import ReadOnlyModbusClient, ReadOnlyTransport
from sprsun_monitor.modbus.control_protocol import MockWritableFW2325Transport
from sprsun_monitor.modbus.replay import (
    MockCarelTransport,
    ReplayTransport,
)
from sprsun_monitor.modbus.types import FramerMode, FunctionCode
from sprsun_monitor.poller.service import TwoTierPoller
from sprsun_monitor.recording.recorder import JsonlReader, JsonlRecorder, RecordingTransport
from sprsun_monitor.registers.codec import decode_register, encode_register_value, parse_cli_value
from sprsun_monitor.registers.importer import import_csv_to_register_map
from sprsun_monitor.registers.loader import load_register_map, save_register_map
from sprsun_monitor.registers.schema import DataType, RegisterMap
from sprsun_monitor.storage.repository import StorageRepository

app = typer.Typer(
    name="sprsun",
    help="Modbus TCP discovery, monitoring, and gated control toolkit for Sprsun CGK-025V3L.",
    no_args_is_help=True,
)
db_app = typer.Typer(
    name="db",
    help="TimescaleDB schema migration and status commands.",
    no_args_is_help=True,
)
control_app = typer.Typer(
    name="control",
    help="Inspect and manage the Phase 4b control command queue and audit log.",
    no_args_is_help=True,
)
calibration_app = typer.Typer(
    name="calibration",
    help="Inspect and edit DB-backed power and COP calibration constants.",
    no_args_is_help=True,
)
aux_app = typer.Typer(
    name="aux",
    help="Auxiliary local LAN Tuya telemetry commands (read-only).",
    no_args_is_help=True,
)
app.add_typer(db_app, name="db")
app.add_typer(control_app, name="control")
app.add_typer(calibration_app, name="calibration")
app.add_typer(aux_app, name="aux")
console = Console()

_SINCE_RE = re.compile(r"^(\d+)([mhd])$")
_TERMINAL_COMMAND_STATUSES = frozenset(
    {
        "succeeded",
        "dry_run_ok",
        "skipped_noop",
        "cancelled",
        "expired",
        "rejected_disabled",
        "rejected_rate_limit",
        "failed_stale_state",
        "failed_validation",
        "failed_modbus",
        "failed_verify_mismatch",
        "failed_ambiguous",
        "failed_interrupted",
    }
)
_OK_TERMINAL_STATUSES = frozenset({"succeeded", "dry_run_ok", "skipped_noop"})
_CALIBRATION_FLOAT_FIELDS = frozenset(
    {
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
        "estimated_flow_lpm",
        "glycol_heat_cap_wh_per_l_k",
    }
)
_CALIBRATION_EDITABLE_FIELDS = _CALIBRATION_FLOAT_FIELDS | {"default_comp_model"}


def _parse_kv_pairs(items: list[str] | None, option_name: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in items or []:
        if "=" not in item:
            raise typer.BadParameter(f"Expected {option_name} key=value, got {item!r}")
        key, val = item.split("=", maxsplit=1)
        parsed[key.strip()] = val.strip()
    return parsed


def _parse_panel_readings(panel_items: list[str] | None) -> dict[str, str]:
    return _parse_kv_pairs(panel_items, "--panel")


def _resolve_api_url(api_url: str | None) -> str:
    base = api_url.strip() if api_url is not None else CliConfig().api_url.strip()
    return base.rstrip("/")


def _make_api_client(base_url: str, *, timeout_s: float = 10.0) -> httpx.Client:
    return httpx.Client(base_url=base_url, timeout=timeout_s)


def _extract_api_error(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict) and "detail" in data:
            return str(data["detail"])
    except Exception:
        pass
    return resp.text or f"HTTP {resp.status_code}"


def _fail_for_http_response(resp: httpx.Response) -> None:
    if resp.is_success:
        return
    detail = _extract_api_error(resp)
    console.print(f"[red]API error (HTTP {resp.status_code}):[/red] {detail}")
    code = 2 if 400 <= resp.status_code < 500 else 1
    raise typer.Exit(code=code)


def _parse_ignore_specs(ignore_items: list[str] | None) -> set[tuple[FunctionCode, int]]:
    ignored: set[tuple[FunctionCode, int]] = set()
    for item in ignore_items or []:
        if ":" not in item:
            raise typer.BadParameter(f"Expected --ignore fc:addr (e.g. 3:20), got {item!r}")
        fc_s, addr_s = item.split(":", maxsplit=1)
        ignored.add((FunctionCode(int(fc_s.strip())), int(addr_s.strip())))
    return ignored


def _resolve_ranges(
    fcs: list[int] | None,
    range_spec: str,
    *,
    from_map: bool,
    register_map: RegisterMap | None,
) -> list[ScanRange]:
    if from_map and register_map is not None:
        by_fc: dict[FunctionCode, list[int]] = {}
        for reg in register_map.registers:
            for off in range(reg.register_count):
                by_fc.setdefault(reg.fc, []).append(reg.address + off)
        return [
            ScanRange(fc=fc, start=min(addrs), end=max(addrs))
            for fc, addrs in sorted(by_fc.items(), key=lambda kv: int(kv[0]))
        ]

    start, end = parse_range_spec(range_spec)
    selected_fcs = fcs if fcs else [1, 2, 3, 4]
    return [ScanRange(fc=FunctionCode(fc_num), start=start, end=end) for fc_num in selected_fcs]


def _build_config(
    host: str | None,
    port: int | None,
    unit_id: int | None,
    framer: FramerMode | None,
    timeout_ms: int | None,
    delay_ms: int | None,
    retries: int | None,
    registers_path: Path | None,
) -> ConnectionConfig:
    defaults = ConnectionConfig()
    return ConnectionConfig(
        host=host if host is not None else defaults.host,
        port=port if port is not None else defaults.port,
        unit_id=unit_id if unit_id is not None else defaults.unit_id,
        framer=framer if framer is not None else defaults.framer,
        timeout_ms=timeout_ms if timeout_ms is not None else defaults.timeout_ms,
        delay_ms=delay_ms if delay_ms is not None else defaults.delay_ms,
        retries=retries if retries is not None else defaults.retries,
        registers_path=registers_path if registers_path is not None else defaults.registers_path,
    )


@contextmanager
def _open_transport(
    cfg: ConnectionConfig,
    *,
    mock: bool,
    replay: Path | None,
    record_path: Path | None,
    note: str | None,
    panel_items: list[str] | None,
) -> Iterator[ReadOnlyTransport]:
    if mock and replay is not None:
        raise typer.BadParameter("Choose either --mock or --replay, not both.")

    if mock:
        base: ReadOnlyTransport = MockCarelTransport()
        kind = "mock"
    elif replay is not None:
        base = ReplayTransport(replay)
        kind = "replay"
    else:
        base = ReadOnlyModbusClient(
            host=cfg.host,
            port=cfg.port,
            unit_id=cfg.unit_id,
            framer=cfg.framer,
            timeout_ms=cfg.timeout_ms,
            delay_ms=cfg.delay_ms,
        )
        kind = "live"

    if record_path is None:
        with base as connected:
            yield connected
        return

    from sprsun_monitor.recording.format import TargetInfo

    target = TargetInfo(
        host=cfg.host if kind == "live" else kind,
        port=cfg.port if kind == "live" else 0,
        unit_id=cfg.unit_id,
        framer=cfg.framer.value,
        transport_kind=kind,
    )
    recorder = JsonlRecorder(
        record_path,
        target,
        note=note,
        panel_readings=_parse_panel_readings(panel_items),
        registers_map=str(cfg.registers_path),
    )
    with recorder, base as connected:
        yield RecordingTransport(connected, recorder)


def _render_diff_table(deltas: list[AddressDelta], cycle: int) -> Table:
    table = Table(title=f"Live Diff — Cycle {cycle} ({len(deltas)} changed address(es))")
    table.add_column("FC", style="cyan", no_wrap=True)
    table.add_column("Addr", justify="right")
    table.add_column("Signal", style="bold")
    table.add_column("Base", justify="right")
    table.add_column("Curr (u16)", justify="right")
    table.add_column("i16 / ÷10", justify="right", style="yellow")
    table.add_column("Delta", justify="right", style="green")
    table.add_column("Decoded", style="magenta")
    table.add_column("Hits", justify="right")

    for d in deltas[:40]:
        hint = (
            f"{d.signed_int16} / {d.scaled_tenth:.1f}"
            if d.signed_int16 is not None and d.scaled_tenth is not None
            else "-"
        )
        delta_txt = (
            f"{d.delta:+d}"
            if d.delta is not None
            else ("flip" if d.current_raw != d.baseline_raw else "0")
        )
        table.add_row(
            f"FC{int(d.fc):02d}",
            str(d.address),
            d.key or "-",
            str(d.baseline_raw),
            str(d.current_raw),
            hint,
            delta_txt,
            d.decoded_str or "-",
            str(d.change_count),
        )
    return table


def _render_readings_table(readings: list[object], errors: dict[str, str]) -> Table:
    table = Table(title="Sprsun Select CGK-025V3L — Decoded Readings")
    table.add_column("Group", style="cyan")
    table.add_column("Key", style="bold")
    table.add_column("FC@Addr", no_wrap=True)
    table.add_column("Value", justify="right", style="green")
    table.add_column("Raw", justify="right")
    table.add_column("Status", no_wrap=True)

    for item in readings:
        status = "[green]✓ verified[/green]" if item.verified else "[yellow]? unverified[/yellow]"  # type: ignore[attr-defined]
        table.add_row(
            item.group,  # type: ignore[attr-defined]
            item.key,  # type: ignore[attr-defined]
            f"FC{int(item.fc):02d}@{item.address}",  # type: ignore[attr-defined]
            item.formatted,  # type: ignore[attr-defined]
            str(item.raw),  # type: ignore[attr-defined]
            status,
        )
    for key, msg in errors.items():
        table.add_row("-", key, "-", f"[red]ERROR: {msg}[/red]", "-", "[red]error[/red]")
    return table


@app.command()
def scan(
    fc: Annotated[list[int] | None, typer.Option("--fc", help="Function code(s) 1-4.")] = None,
    range_spec: Annotated[
        str, typer.Option("--range", help="Inclusive range, e.g. 0:400.")
    ] = "0:400",
    block_size: Annotated[int, typer.Option("--block-size", help="Max registers per read.")] = 10,
    fallback_mode: Annotated[
        str, typer.Option("--fallback-mode", help="bisect or single.")
    ] = "bisect",
    host: Annotated[str | None, typer.Option("--host")] = None,
    port: Annotated[int | None, typer.Option("--port")] = None,
    unit_id: Annotated[int | None, typer.Option("--unit-id")] = None,
    framer: Annotated[FramerMode | None, typer.Option("--framer")] = None,
    timeout_ms: Annotated[int | None, typer.Option("--timeout-ms")] = None,
    delay_ms: Annotated[int | None, typer.Option("--delay-ms")] = None,
    retries: Annotated[int | None, typer.Option("--retries")] = None,
    mock: Annotated[bool, typer.Option("--mock", help="Use offline Carel simulator.")] = False,
    replay: Annotated[
        Path | None, typer.Option("--replay", help="Replay a JSONL recording.")
    ] = None,
    record: Annotated[
        Path | None, typer.Option("--record", help="Record raw frames to JSONL.")
    ] = None,
    note: Annotated[
        str | None, typer.Option("--note", help="Session note stored in JSONL header.")
    ] = None,
    panel: Annotated[
        list[str] | None, typer.Option("--panel", help="Panel snapshot key=val.")
    ] = None,
) -> None:
    """Safely scan FC01-FC04 address ranges with adaptive IllegalDataAddress fallback."""
    cfg = _build_config(host, port, unit_id, framer, timeout_ms, delay_ms, retries, None)
    ranges = _resolve_ranges(fc, range_spec, from_map=False, register_map=None)
    opts = ScanOptions(
        block_size=block_size,
        fallback_mode="single" if fallback_mode == "single" else "bisect",
        retries=cfg.retries,
    )

    with _open_transport(
        cfg, mock=mock, replay=replay, record_path=record, note=note, panel_items=panel
    ) as tx:
        scanner = AdaptiveSafeScanner(tx, options=opts)
        summary = scanner.scan(ranges)

    title = f"Scan Summary ({summary.total_requests} reqs, {summary.duration_s:.2f}s"
    if summary.total_transient_errors > 0:
        title += f", {summary.total_recovered_retries} recovered via retry"
    title += ")"
    table = Table(title=title)
    table.add_column("FC", style="cyan")
    table.add_column("Valid", justify="right", style="green")
    table.add_column("Non-Zero", justify="right", style="yellow")
    table.add_column("Errors", justify="right", style="red")
    table.add_column("Recovered", justify="right", style="yellow")
    table.add_column("Notes")

    non_zero = summary.non_zero_by_fc()
    for scan_range in ranges:
        code = scan_range.fc
        recovered = summary.recovered_by_fc.get(code, 0)
        transient = summary.transient_errors_by_fc.get(code, 0)
        notes_parts: list[str] = []
        if code in summary.skipped_fcs:
            notes_parts.append(summary.skipped_fcs[code])
        if transient > 0:
            notes_parts.append(f"{transient} transient failure(s), {recovered} recovered on retry")
        table.add_row(
            f"FC{int(code):02d}",
            str(len(summary.results_by_fc.get(code, {}))),
            str(len(non_zero.get(code, {}))),
            str(len(summary.errors_by_fc.get(code, {}))),
            str(recovered),
            "; ".join(notes_parts),
        )
    console.print(table)
    if record is not None:
        console.print(f"[green]Recorded raw frames to {record}[/green]")


@app.command()
def diff(
    fc: Annotated[list[int] | None, typer.Option("--fc", help="Function code(s) 1-4.")] = None,
    range_spec: Annotated[
        str, typer.Option("--range", help="Inclusive range, e.g. 0:120.")
    ] = "0:120",
    from_map: Annotated[
        bool, typer.Option("--from-map", help="Scan bounds from registers.yaml.")
    ] = False,
    interval: Annotated[
        float, typer.Option("--interval", help="Seconds between poll cycles.")
    ] = 1.0,
    cycles: Annotated[
        int, typer.Option("--cycles", help="Number of diff cycles (0 = until Ctrl+C).")
    ] = 0,
    ignore: Annotated[list[str] | None, typer.Option("--ignore", help="Ignore fc:addr.")] = None,
    min_delta: Annotated[int, typer.Option("--min-delta", help="Minimum step change.")] = 0,
    block_size: Annotated[int, typer.Option("--block-size")] = 10,
    registers: Annotated[Path | None, typer.Option("--registers")] = None,
    host: Annotated[str | None, typer.Option("--host")] = None,
    port: Annotated[int | None, typer.Option("--port")] = None,
    unit_id: Annotated[int | None, typer.Option("--unit-id")] = None,
    framer: Annotated[FramerMode | None, typer.Option("--framer")] = None,
    timeout_ms: Annotated[int | None, typer.Option("--timeout-ms")] = None,
    delay_ms: Annotated[int | None, typer.Option("--delay-ms")] = None,
    retries: Annotated[int | None, typer.Option("--retries")] = None,
    mock: Annotated[bool, typer.Option("--mock")] = False,
    replay: Annotated[Path | None, typer.Option("--replay")] = None,
    record: Annotated[Path | None, typer.Option("--record")] = None,
    note: Annotated[str | None, typer.Option("--note")] = None,
    panel: Annotated[list[str] | None, typer.Option("--panel")] = None,
) -> None:
    """Run live-diff mode to spot changing registers against the physical panel."""
    cfg = _build_config(host, port, unit_id, framer, timeout_ms, delay_ms, retries, registers)
    reg_map = load_register_map(cfg.registers_path) if cfg.registers_path.exists() else None
    ranges = _resolve_ranges(fc, range_spec, from_map=from_map, register_map=reg_map)
    opts = ScanOptions(block_size=block_size, retries=cfg.retries)

    with _open_transport(
        cfg, mock=mock, replay=replay, record_path=record, note=note, panel_items=panel
    ) as tx:
        engine = LiveDiffEngine(
            tx,
            ranges,
            scan_options=opts,
            register_map=reg_map,
            ignore_addresses=_parse_ignore_specs(ignore),
            min_delta=min_delta,
        )
        baseline = engine.capture_baseline()
        valid_count = sum(len(v) for v in baseline.results_by_fc.values())
        console.print(
            f"Baseline captured: [green]{valid_count}[/green] "
            f"valid address(es) in {len(engine.valid_blocks)} contiguous block(s)."
        )
        deltas: list[AddressDelta] = []
        cycle = 0
        try:
            with Live(
                _render_diff_table(deltas, cycle), console=console, refresh_per_second=4
            ) as live:
                while cycles == 0 or cycle < cycles:
                    if hasattr(tx, "advance_cycle"):
                        tx.advance_cycle()  # type: ignore[attr-defined]
                    cycle += 1
                    deltas = engine.poll_once()
                    live.update(_render_diff_table(deltas, cycle))
                    if cycles == 0 or cycle < cycles:
                        time.sleep(max(0.0, interval))
        except KeyboardInterrupt:
            console.print("[yellow]Stopped by user.[/yellow]")

    if record is not None:
        console.print(f"[green]Recorded diff session to {record}[/green]")


@app.command()
def read(
    group: Annotated[list[str] | None, typer.Option("--group", help="Filter by group.")] = None,
    key: Annotated[list[str] | None, typer.Option("--key", help="Filter by register key.")] = None,
    tier: Annotated[
        list[str] | None, typer.Option("--tier", help="Filter by poll_tier (fast|medium|slow).")
    ] = None,
    fc: Annotated[
        list[int] | None, typer.Option("--fc", help="Filter by function code 1-4.")
    ] = None,
    verified_only: Annotated[
        bool, typer.Option("--verified-only", help="Only verified entries.")
    ] = False,
    hide_missing: Annotated[
        bool, typer.Option("--hide-missing", help="Omit registers absent from a partial replay.")
    ] = False,
    block_size: Annotated[int, typer.Option("--block-size", help="Max registers per batch.")] = 36,
    max_gap: Annotated[int, typer.Option("--max-gap", help="Max gap bridged inside a batch.")] = 6,
    json_out: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
    registers: Annotated[Path | None, typer.Option("--registers")] = None,
    host: Annotated[str | None, typer.Option("--host")] = None,
    port: Annotated[int | None, typer.Option("--port")] = None,
    unit_id: Annotated[int | None, typer.Option("--unit-id")] = None,
    framer: Annotated[FramerMode | None, typer.Option("--framer")] = None,
    timeout_ms: Annotated[int | None, typer.Option("--timeout-ms")] = None,
    delay_ms: Annotated[int | None, typer.Option("--delay-ms")] = None,
    retries: Annotated[int | None, typer.Option("--retries")] = None,
    mock: Annotated[bool, typer.Option("--mock")] = False,
    replay: Annotated[Path | None, typer.Option("--replay")] = None,
    record: Annotated[Path | None, typer.Option("--record")] = None,
    note: Annotated[str | None, typer.Option("--note")] = None,
    panel: Annotated[list[str] | None, typer.Option("--panel")] = None,
) -> None:
    """Read and decode registers defined in `config/registers.yaml`."""
    cfg = _build_config(host, port, unit_id, framer, timeout_ms, delay_ms, retries, registers)
    reg_map = load_register_map(cfg.registers_path)
    selected = reg_map.filter(
        groups=set(group) if group else None,
        keys=set(key) if key else None,
        verified_only=verified_only,
    )
    if tier:
        allowed_tiers = {t.strip().lower() for t in tier}
        selected = [r for r in selected if r.poll_tier.value in allowed_tiers]
    if fc:
        allowed_fcs = {FunctionCode(code) for code in fc}
        selected = [r for r in selected if r.fc in allowed_fcs]

    if not selected:
        console.print("[yellow]No registers matched the requested filters.[/yellow]")
        raise typer.Exit(code=0)

    with _open_transport(
        cfg, mock=mock, replay=replay, record_path=record, note=note, panel_items=panel
    ) as tx:
        report = RegisterReader(
            tx,
            max_block_size=block_size,
            max_gap=max_gap,
            retries=cfg.retries,
        ).read(selected)

    if json_out:
        typer.echo(json.dumps(report.model_dump(mode="json"), indent=2))
        return

    batch_desc = ", ".join(
        f"FC{int(b_fc):02d} {b_start}..{b_start + b_count - 1}"
        if b_count > 1
        else f"FC{int(b_fc):02d} {b_start}"
        for b_fc, b_start, b_count in report.batches_planned
    )
    console.print(
        f"[dim]Batches ({len(report.batches_planned)}): {batch_desc}"
        + (f" | recovered retries: {report.recovered_retries}" if report.recovered_retries else "")
        + "[/dim]"
    )
    displayed_errors = {} if hide_missing else report.errors
    console.print(_render_readings_table(report.readings, displayed_errors))
    if hide_missing and report.errors:
        console.print(
            f"[dim](Omitted {len(report.errors)} register(s) "
            "not present in this replay/target.)[/dim]"
        )


@app.command()
def record(
    out: Annotated[Path | None, typer.Option("--out", help="Output JSONL path.")] = None,
    cycles: Annotated[int, typer.Option("--cycles", help="Number of poll cycles.")] = 1,
    interval: Annotated[float, typer.Option("--interval", help="Seconds between cycles.")] = 1.0,
    registers: Annotated[Path | None, typer.Option("--registers")] = None,
    host: Annotated[str | None, typer.Option("--host")] = None,
    port: Annotated[int | None, typer.Option("--port")] = None,
    unit_id: Annotated[int | None, typer.Option("--unit-id")] = None,
    framer: Annotated[FramerMode | None, typer.Option("--framer")] = None,
    timeout_ms: Annotated[int | None, typer.Option("--timeout-ms")] = None,
    delay_ms: Annotated[int | None, typer.Option("--delay-ms")] = None,
    retries: Annotated[int | None, typer.Option("--retries")] = None,
    mock: Annotated[bool, typer.Option("--mock")] = False,
    note: Annotated[str | None, typer.Option("--note")] = None,
    panel: Annotated[list[str] | None, typer.Option("--panel")] = None,
) -> None:
    """Record raw register-map frames + panel snapshot metadata into a JSONL fixture."""
    cfg = _build_config(host, port, unit_id, framer, timeout_ms, delay_ms, retries, registers)
    reg_map = load_register_map(cfg.registers_path)
    out_path = (
        out or Path("dumps") / f"session_{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.jsonl"
    )

    with _open_transport(
        cfg, mock=mock, replay=None, record_path=out_path, note=note, panel_items=panel
    ) as tx:
        reader = RegisterReader(tx)
        for idx in range(cycles):
            if idx > 0:
                if hasattr(tx, "advance_cycle"):
                    tx.advance_cycle()  # type: ignore[attr-defined]
                if interval > 0:
                    time.sleep(interval)
            reader.read(reg_map.registers)

    console.print(f"[green]Saved {cycles} cycle(s) to {out_path}[/green]")


@app.command()
def replay(
    path: Annotated[Path, typer.Argument(help="Path to recorded JSONL file.")],
    registers: Annotated[Path | None, typer.Option("--registers")] = None,
    decode: Annotated[
        bool, typer.Option("--decode/--no-decode", help="Decode against registers.yaml.")
    ] = True,
) -> None:
    """Inspect a recorded JSONL session and optionally decode its latest values."""
    jr = JsonlReader(path)
    if jr.header is not None:
        console.print(
            f"[bold]Session:[/bold] {jr.header.session_id}  "
            f"[bold]Started:[/bold] {jr.header.started_at.isoformat()}  "
            f"[bold]Target:[/bold] {jr.header.target.transport_kind} "
            f"{jr.header.target.host}:{jr.header.target.port} (unit {jr.header.target.unit_id}, "
            f"{jr.header.target.framer})"
        )
        if jr.header.note:
            console.print(f"[bold]Note:[/bold] {jr.header.note}")
        if jr.header.panel_readings:
            console.print(f"[bold]Panel snapshot:[/bold] {jr.header.panel_readings}")
    console.print(
        f"[bold]Frames:[/bold] {len(jr.frames)}  "
        f"[bold]Errors:[/bold] {sum(1 for f in jr.frames if f.error_code is not None or f.error)}"
    )
    for warn in jr.warnings:
        console.print(f"[yellow]Warning: {warn}[/yellow]")

    if decode:
        cfg = _build_config(None, None, None, None, None, None, None, registers)
        if cfg.registers_path.exists():
            reg_map = load_register_map(cfg.registers_path)
            with ReplayTransport(path) as rtx:
                report = RegisterReader(rtx).read(reg_map.registers)
            console.print(_render_readings_table(report.readings, report.errors))


@app.command()
def validate(
    registers: Annotated[Path | None, typer.Option("--registers")] = None,
) -> None:
    """Validate `config/registers.yaml` against the canonical Pydantic schema."""
    cfg = _build_config(None, None, None, None, None, None, None, registers)
    reg_map = load_register_map(cfg.registers_path)
    verified = sum(1 for r in reg_map.registers if r.verified)
    console.print(
        f"[green]Valid register map:[/green] {cfg.registers_path} "
        f"({len(reg_map.registers)} entries, {verified} verified, "
        f"{len(reg_map.registers) - verified} unverified)."
    )


@app.command(name="import-csv")
def import_csv_cmd(
    csv_path: Annotated[
        Path, typer.Argument(help="Community reference CSV (e.g. from reference/).")
    ],
    out: Annotated[Path, typer.Option("--out", help="Output YAML path.")] = Path(
        "config/registers.yaml"
    ),
    source: Annotated[str, typer.Option("--source")] = "remcovn/ha-sprsun-modbus",
    address_offset: Annotated[
        int, typer.Option("--address-offset", help="e.g. -1 for 1-based docs.")
    ] = 0,
    merge: Annotated[
        bool, typer.Option("--merge/--replace", help="Preserve verified entries from --out.")
    ] = True,
) -> None:
    """Import candidate registers from a CSV into `registers.yaml` (always `verified: false`)."""
    existing = load_register_map(out) if (merge and out.exists()) else None
    report = import_csv_to_register_map(
        csv_path,
        source=source,
        address_offset=address_offset,
        existing=existing,
    )
    save_register_map(report.register_map, out)
    console.print(
        f"[green]Imported {report.imported_count} candidate register(s) to {out}[/green] "
        f"(preserved {report.preserved_verified_count} verified, "
        f"skipped {len(report.skipped_rows)})."
    )
    for msg in report.skipped_rows[:10]:
        console.print(f"[yellow]  skipped: {msg}[/yellow]")


def _render_compare_bits_table(
    entries: list[CompareEntry],
    label_a: str,
    label_b: str,
) -> Table:
    table = Table(title=f"Bit Comparison (FC01/FC02) — {len(entries)} address(es)")
    table.add_column("FC", style="cyan", no_wrap=True)
    table.add_column("Addr", justify="right")
    table.add_column("Signal", style="bold")
    table.add_column(f"A ({label_a})", justify="center")
    table.add_column(f"B ({label_b})", justify="center")
    table.add_column("Transition", justify="center")

    for e in entries:
        a_bool = bool(e.value_a)
        b_bool = bool(e.value_b)
        a_str = "[green]ON (1)[/green]" if a_bool else "[dim]OFF (0)[/dim]"
        b_str = "[green]ON (1)[/green]" if b_bool else "[dim]OFF (0)[/dim]"
        if a_bool and not b_bool:
            trans = "[red]1 → 0[/red]"
        elif not a_bool and b_bool:
            trans = "[green]0 → 1[/green]"
        else:
            trans = "[dim]=[/dim]"
        table.add_row(f"FC{int(e.fc):02d}", str(e.address), e.key or "-", a_str, b_str, trans)
    return table


def _render_compare_regs_table(
    entries: list[CompareEntry],
    label_a: str,
    label_b: str,
) -> Table:
    table = Table(title=f"Register Comparison (FC03/FC04) — {len(entries)} address(es)")
    table.add_column("FC", style="cyan", no_wrap=True)
    table.add_column("Addr", justify="right")
    table.add_column("Signal", style="bold")
    table.add_column(f"A u16 ({label_a})", justify="right")
    table.add_column(f"B u16 ({label_b})", justify="right")
    table.add_column("A i16", justify="right", style="yellow")
    table.add_column("B i16", justify="right", style="yellow")
    table.add_column("Delta", justify="right", style="green")
    table.add_column("Decoded A → B", style="magenta")

    for e in entries:
        delta_txt = f"{e.delta:+d}" if e.delta is not None else "-"
        dec_txt = (
            f"{e.decoded_a} → {e.decoded_b}"
            if e.decoded_a is not None or e.decoded_b is not None
            else "-"
        )
        table.add_row(
            f"FC{int(e.fc):02d}",
            str(e.address),
            e.key or "-",
            str(e.value_a),
            str(e.value_b),
            str(e.signed_a) if e.signed_a is not None else "-",
            str(e.signed_b) if e.signed_b is not None else "-",
            delta_txt,
            dec_txt,
        )
    return table


@app.command()
def compare(
    file_a: Annotated[Path, typer.Argument(help="Baseline / first JSONL dump.")],
    file_b: Annotated[Path, typer.Argument(help="Comparison / second JSONL dump.")],
    fc: Annotated[
        list[int] | None, typer.Option("--fc", help="Filter to specific function code(s) 1-4.")
    ] = None,
    cycle: Annotated[
        str | None,
        typer.Option("--cycle", help="Select 'first', 'last', or cycle index for both files."),
    ] = None,
    cycle_a: Annotated[
        str | None,
        typer.Option("--cycle-a", help="Cycle selector for file A ('first', 'last', or int)."),
    ] = None,
    cycle_b: Annotated[
        str | None,
        typer.Option("--cycle-b", help="Cycle selector for file B ('first', 'last', or int)."),
    ] = None,
    show_all: Annotated[
        bool, typer.Option("--all", help="Include unchanged shared addresses.")
    ] = False,
    json_out: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
    registers: Annotated[Path | None, typer.Option("--registers")] = None,
) -> None:
    """Compare two recorded JSONL dumps offline at shared addresses for the same FC."""
    sel_a_raw = cycle_a if cycle_a is not None else (cycle if cycle is not None else "last")
    sel_b_raw = cycle_b if cycle_b is not None else (cycle if cycle is not None else "last")
    try:
        sel_a = parse_cycle_selector(sel_a_raw)
        sel_b = parse_cycle_selector(sel_b_raw)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc

    cfg = _build_config(None, None, None, None, None, None, None, registers)
    reg_map = load_register_map(cfg.registers_path) if cfg.registers_path.exists() else None
    fc_filter = {FunctionCode(code) for code in fc} if fc else None

    report = compare_jsonl_files(
        file_a,
        file_b,
        fc_filter=fc_filter,
        cycle_a=sel_a,
        cycle_b=sel_b,
        register_map=reg_map,
        only_changed=not show_all,
    )

    if json_out:
        typer.echo(json.dumps(report.model_dump(mode="json"), indent=2))
        return

    console.print(
        f"[bold]File A:[/bold] {file_a.name} ({report.cycle_a})"
        + (f" — {report.note_a}" if report.note_a else "")
    )
    console.print(
        f"[bold]File B:[/bold] {file_b.name} ({report.cycle_b})"
        + (f" — {report.note_b}" if report.note_b else "")
    )
    fcs_txt = ", ".join(f"FC{int(c):02d}" for c in report.fcs_compared) or "none"
    console.print(
        f"[bold]Shared:[/bold] {report.shared_count} ({fcs_txt})  "
        f"[bold]Changed:[/bold] [green]{report.changed_count}[/green]  "
        f"[dim](only in A: {report.only_in_a_count}, only in B: {report.only_in_b_count})[/dim]"
    )

    if not report.entries:
        console.print("[yellow]No changed addresses found across shared slots.[/yellow]")
        return

    bit_entries = [
        e for e in report.entries if e.fc in (FunctionCode.COILS, FunctionCode.DISCRETE_INPUTS)
    ]
    reg_entries = [
        e
        for e in report.entries
        if e.fc in (FunctionCode.HOLDING_REGISTERS, FunctionCode.INPUT_REGISTERS)
    ]
    if bit_entries:
        console.print(_render_compare_bits_table(bit_entries, file_a.name, file_b.name))
    if reg_entries:
        console.print(_render_compare_regs_table(reg_entries, file_a.name, file_b.name))


def _parse_since(spec: str) -> timedelta:
    match = _SINCE_RE.match(spec.strip().lower())
    if not match:
        raise typer.BadParameter(
            f"Invalid --since duration {spec!r}; expected <N>m, <N>h, or <N>d (e.g. 24h)."
        )
    value = int(match.group(1))
    if value <= 0:
        raise typer.BadParameter(f"--since duration must be > 0, got {spec!r}.")
    unit = match.group(2)
    if unit == "m":
        return timedelta(minutes=value)
    if unit == "h":
        return timedelta(hours=value)
    return timedelta(days=value)


def _parse_iso_to_utc(value: str, option_name: str, *, tz: str | None = None) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise typer.BadParameter(f"Invalid ISO timestamp for {option_name}: {value!r}") from exc
    if parsed.tzinfo is None:
        if tz is not None:
            parsed = parsed.replace(tzinfo=ZoneInfo(tz))
        else:
            local_tz = datetime.now().astimezone().tzinfo
            parsed = parsed.replace(tzinfo=local_tz)
    return parsed.astimezone(UTC)


def _build_db_config(db_url: str | None) -> DatabaseConfig:
    defaults = DatabaseConfig()
    if db_url is not None:
        return defaults.model_copy(update={"url": db_url})
    return defaults


def _render_energy_tables(summary: EnergySummary, *, tz: str | None = None) -> None:
    totals = summary.totals
    comp_val = totals.comp_kwh_vi if summary.model == "vi" else totals.comp_kwh_direct
    total_val = totals.total_kwh_vi if summary.model == "vi" else totals.total_kwh_direct

    table = Table(
        title=(
            f"Energy Summary ({summary.start.isoformat()} → {summary.end.isoformat()}, "
            f"model={summary.model}, bucket={summary.bucket}"
            + (f", tz={tz}" if tz is not None else "")
            + ")"
        )
    )
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right", style="green")

    table.add_row(f"Compressor ({summary.model})", f"{comp_val:.3f} kWh")
    table.add_row("DC Fan", f"{totals.fan_kwh:.3f} kWh")
    table.add_row("Circulation Pump", f"{totals.pump_kwh:.3f} kWh")
    table.add_row("Chassis Heater", f"{totals.chassis_heater_kwh:.3f} kWh")
    table.add_row("Crankcase Heater", f"{totals.crank_heater_kwh:.3f} kWh")
    table.add_row("Backup Heater", f"{totals.backup_heater_kwh:.3f} kWh")
    table.add_row("Standby Electronics", f"{totals.standby_kwh:.3f} kWh")
    table.add_row("[bold]Total[/bold]", f"[bold]{total_val:.3f} kWh[/bold]")
    table.add_row("Coverage", f"{summary.coverage_pct:.1f}% ({summary.valid_hours:.2f} h)")
    table.add_row("Samples / Gap-Capped", f"{summary.sample_count} / {summary.gap_capped_count}")
    table.add_row("Compressor Run Hours", f"{summary.compressor_run_hours:.2f} h")
    if summary.avg_inlet_temp_c is not None:
        table.add_row("Avg Inlet Temp", f"{summary.avg_inlet_temp_c:.1f} °C")
    if summary.avg_outlet_temp_c is not None:
        table.add_row("Avg Outlet Temp", f"{summary.avg_outlet_temp_c:.1f} °C")
    if summary.avg_outdoor_temp_c is not None:
        table.add_row("Avg Outdoor Temp", f"{summary.avg_outdoor_temp_c:.1f} °C")
    console.print(table)

    if summary.buckets:
        display_zone = ZoneInfo(tz) if tz is not None else UTC
        tz_label = tz if tz is not None else "UTC"
        btable = Table(title=f"Bucket Breakdown ({summary.bucket})")
        btable.add_column(f"Bucket Start ({tz_label})", style="cyan", no_wrap=True)
        btable.add_column("Total kWh", justify="right", style="green")
        btable.add_column("Comp kWh", justify="right")
        btable.add_column("Cov %", justify="right")
        btable.add_column("Gaps", justify="right")
        btable.add_column("Inlet °C", justify="right")
        btable.add_column("Outlet °C", justify="right")
        btable.add_column("Outdoor °C", justify="right")

        for b in summary.buckets:
            b_comp = b.energy.comp_kwh_vi if summary.model == "vi" else b.energy.comp_kwh_direct
            b_total = b.energy.total_kwh_vi if summary.model == "vi" else b.energy.total_kwh_direct
            btable.add_row(
                b.bucket_start.astimezone(display_zone).strftime("%Y-%m-%d %H:%M"),
                f"{b_total:.3f}",
                f"{b_comp:.3f}",
                f"{b.coverage_pct:.1f}%",
                str(b.gap_capped_count),
                f"{b.avg_inlet_temp_c:.1f}" if b.avg_inlet_temp_c is not None else "-",
                f"{b.avg_outlet_temp_c:.1f}" if b.avg_outlet_temp_c is not None else "-",
                f"{b.avg_outdoor_temp_c:.1f}" if b.avg_outdoor_temp_c is not None else "-",
            )
        console.print(btable)


@app.command()
def poll(
    mock: Annotated[
        bool, typer.Option("--mock", help="Use offline FW 2325 simulator.")
    ] = False,
    once: Annotated[
        bool, typer.Option("--once", help="Run startup + one fast cycle and exit.")
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Do not connect to DB or write heartbeat.")
    ] = False,
    fast_interval: Annotated[
        float | None, typer.Option("--fast-interval", help="Fast poll interval (seconds).")
    ] = None,
    slow_interval: Annotated[
        float | None, typer.Option("--slow-interval", help="Slow poll interval (seconds).")
    ] = None,
    max_gap: Annotated[
        float | None, typer.Option("--max-gap", help="Integration gap cap (seconds).")
    ] = None,
    db_url: Annotated[
        str | None, typer.Option("--db-url", help="Override TimescaleDB DSN.")
    ] = None,
    registers: Annotated[Path | None, typer.Option("--registers")] = None,
    host: Annotated[str | None, typer.Option("--host")] = None,
    port: Annotated[int | None, typer.Option("--port")] = None,
    unit_id: Annotated[int | None, typer.Option("--unit-id")] = None,
    framer: Annotated[FramerMode | None, typer.Option("--framer")] = None,
    timeout_ms: Annotated[int | None, typer.Option("--timeout-ms")] = None,
    delay_ms: Annotated[int | None, typer.Option("--delay-ms")] = None,
    retries: Annotated[int | None, typer.Option("--retries")] = None,
) -> None:
    """Run the strictly read-only two-tier Modbus poller."""
    cfg = _build_config(host, port, unit_id, framer, timeout_ms, delay_ms, retries, registers)
    reg_map = load_register_map(cfg.registers_path)

    poll_defaults = PollerConfig()
    poll_cfg = poll_defaults.model_copy(
        update={
            "fast_interval_s": (
                fast_interval if fast_interval is not None else poll_defaults.fast_interval_s
            ),
            "slow_interval_s": (
                slow_interval if slow_interval is not None else poll_defaults.slow_interval_s
            ),
            "max_gap_s": max_gap if max_gap is not None else poll_defaults.max_gap_s,
            "heartbeat_path": None if dry_run else poll_defaults.heartbeat_path,
        }
    )

    control_cfg = ControlConfig()
    transport: ReadOnlyTransport
    if mock:
        transport = MockWritableFW2325Transport()
    else:
        from sprsun_monitor.modbus.write_gate import ControlledModbusClient

        transport = ControlledModbusClient(
            host=cfg.host,
            port=cfg.port,
            unit_id=cfg.unit_id,
            framer=cfg.framer,
            timeout_ms=cfg.timeout_ms,
            delay_ms=cfg.delay_ms,
        )

    repo: StorageRepository | None = None
    if not dry_run:
        db_cfg = _build_db_config(db_url)
        repo = StorageRepository(
            db_cfg.build_dsn(),
            connect_timeout_s=db_cfg.connect_timeout_s,
            statement_timeout_ms=db_cfg.statement_timeout_ms,
        )

    try:
        with transport as connected:
            poller = TwoTierPoller(
                connected,
                reg_map,
                repo,
                poll_cfg,
                control_cfg=control_cfg,
                retries=cfg.retries,
            )
            if once:
                row = poller.run_once()
                if row is None:
                    console.print("[red]Fast cycle failed; no telemetry row emitted.[/red]")
                    raise typer.Exit(code=1)
                console.print(
                    f"[green]Poll cycle OK[/green] ts={row.ts.isoformat()} "
                    f"inlet={row.inlet_temp_c} outlet={row.outlet_temp_c} "
                    f"comp={row.comp_act_speed_rps} rps "
                    f"latency={row.poll_latency_ms:.1f} ms "
                    f"({'dry-run' if dry_run else 'persisted'})"
                )
            else:
                console.print(
                    f"[green]Starting two-tier poller[/green] "
                    f"(fast={poll_cfg.fast_interval_s}s, slow={poll_cfg.slow_interval_s}s, "
                    f"mode={'mock' if mock else 'live'}, "
                    f"storage={'dry-run' if dry_run else 'timescaledb'})."
                )
                poller.run_forever()
    finally:
        if repo is not None:
            repo.close()


@db_app.command(name="migrate")
def db_migrate(
    db_url: Annotated[
        str | None, typer.Option("--db-url", help="Override TimescaleDB DSN.")
    ] = None,
) -> None:
    """Apply pending transactional SQL migrations to TimescaleDB."""
    db_cfg = _build_db_config(db_url)
    with StorageRepository(
        db_cfg.build_dsn(),
        connect_timeout_s=db_cfg.connect_timeout_s,
        statement_timeout_ms=db_cfg.statement_timeout_ms,
    ) as repo:
        applied = repo.migrate()
    if applied:
        console.print(f"[green]Applied migration(s):[/green] {', '.join(applied)}")
    else:
        console.print("[green]Database schema is already up to date.[/green]")


@db_app.command(name="status")
def db_status(
    db_url: Annotated[
        str | None, typer.Option("--db-url", help="Override TimescaleDB DSN.")
    ] = None,
) -> None:
    """Show applied and pending SQL migrations and their checksums."""
    db_cfg = _build_db_config(db_url)
    with StorageRepository(
        db_cfg.build_dsn(),
        connect_timeout_s=db_cfg.connect_timeout_s,
        statement_timeout_ms=db_cfg.statement_timeout_ms,
    ) as repo:
        records = repo.migration_status()

    table = Table(title="Database Migrations")
    table.add_column("Version", style="bold")
    table.add_column("Status")
    table.add_column("Checksum", style="dim")
    table.add_column("Applied At (UTC)")
    for rec in records:
        status_txt = "[green]applied[/green]" if rec.applied else "[yellow]pending[/yellow]"
        applied_txt = rec.applied_at.isoformat() if rec.applied_at is not None else "-"
        table.add_row(rec.version, status_txt, rec.checksum[:12], applied_txt)
    console.print(table)


@app.command()
def serve(
    host: Annotated[
        str | None, typer.Option("--host", help="Bind host (default from SPRSUN_API_HOST).")
    ] = None,
    port: Annotated[
        int | None, typer.Option("--port", help="Bind port (default from SPRSUN_API_PORT).")
    ] = None,
    db_url: Annotated[
        str | None, typer.Option("--db-url", help="Override TimescaleDB DSN.")
    ] = None,
    registers: Annotated[
        Path | None, typer.Option("--registers", help="Override registers.yaml path.")
    ] = None,
    display_tz: Annotated[
        str | None,
        typer.Option("--display-tz", help="Override display IANA timezone (e.g. Europe/Warsaw)."),
    ] = None,
) -> None:
    """Serve the read-only Phase 3 FastAPI query API and static ECharts dashboard."""
    import uvicorn

    from sprsun_monitor.api import create_app

    validated_tz: str | None = None
    if display_tz is not None:
        try:
            validated_tz = validate_iana_timezone(display_tz)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc

    api_defaults = ApiConfig()
    updates: dict[str, object] = {}
    if host is not None:
        updates["host"] = host
    if port is not None:
        updates["port"] = port
    if registers is not None:
        updates["registers_path"] = registers
    if validated_tz is not None:
        updates["display_timezone"] = validated_tz
    api_cfg = api_defaults.model_copy(update=updates) if updates else api_defaults
    db_cfg = _build_db_config(db_url)

    web_app = create_app(api_cfg=api_cfg, db_cfg=db_cfg)
    uvicorn.run(web_app, host=api_cfg.host, port=api_cfg.port)


@app.command()
def weather(
    once: Annotated[
        bool, typer.Option("--once", help="Run migration + single Open-Meteo sync and exit.")
    ] = False,
    db_url: Annotated[
        str | None, typer.Option("--db-url", help="Override TimescaleDB DSN.")
    ] = None,
    poll_interval: Annotated[
        int | None, typer.Option("--poll-interval", help="Sync interval in seconds.")
    ] = None,
    past_days: Annotated[
        int | None, typer.Option("--past-days", help="Past days to fetch on each sync.")
    ] = None,
    forecast_days: Annotated[
        int | None, typer.Option("--forecast-days", help="Forecast days to fetch (1..7).")
    ] = None,
    model: Annotated[
        str | None, typer.Option("--model", help="Open-Meteo model (e.g. icon_seamless).")
    ] = None,
) -> None:
    """Sync hourly Open-Meteo weather history and forecasts into TimescaleDB."""
    from pydantic import ValidationError

    from sprsun_monitor.storage.models import StorageUnavailableError
    from sprsun_monitor.weather import OpenMeteoClient, WeatherClientError, WeatherSyncService

    defaults = WeatherConfig()
    updates: dict[str, object] = {}
    if poll_interval is not None:
        updates["poll_interval_s"] = poll_interval
    if past_days is not None:
        updates["past_days"] = past_days
    if forecast_days is not None:
        updates["forecast_days"] = forecast_days
    if model is not None:
        updates["model"] = model
    try:
        weather_cfg = WeatherConfig(**{**defaults.model_dump(), **updates})
    except ValidationError as exc:
        raise typer.BadParameter(str(exc)) from exc

    db_cfg = _build_db_config(db_url)
    with (
        StorageRepository(
            db_cfg.build_dsn(),
            connect_timeout_s=db_cfg.connect_timeout_s,
            statement_timeout_ms=db_cfg.statement_timeout_ms,
        ) as repo,
        OpenMeteoClient(weather_cfg) as client,
    ):
        service = WeatherSyncService(client, repo, weather_cfg)
        if once:
            try:
                count = service.sync_once(migrate=True)
            except (WeatherClientError, StorageUnavailableError) as exc:
                console.print(f"[red]Weather sync failed:[/red] {exc}")
                raise typer.Exit(code=1) from exc
            console.print(
                f"[green]Weather sync OK[/green] upserted={count} model={weather_cfg.model}"
            )
            return

        console.print(
            f"[green]Starting Open-Meteo weather sync[/green] "
            f"(model={weather_cfg.model}, interval={weather_cfg.poll_interval_s}s, "
            f"past={weather_cfg.past_days}d, forecast={weather_cfg.forecast_days}d)."
        )
        service.run_forever()


@app.command()
def energy(
    since: Annotated[
        str | None, typer.Option("--since", help="Relative window: <N>m, <N>h, or <N>d.")
    ] = None,
    from_ts: Annotated[
        str | None, typer.Option("--from", help="Start ISO timestamp (inclusive).")
    ] = None,
    to_ts: Annotated[
        str | None, typer.Option("--to", help="End ISO timestamp (exclusive).")
    ] = None,
    bucket: Annotated[
        str, typer.Option("--bucket", help="Aggregation bucket: raw|15m|1h|1d.")
    ] = "raw",
    model: Annotated[
        str | None, typer.Option("--model", help="Compressor model: vi|direct.")
    ] = None,
    tz: Annotated[
        str | None,
        typer.Option("--tz", help="IANA timezone for local 1d buckets and display (DB mode)."),
    ] = None,
    db_url: Annotated[
        str | None, typer.Option("--db-url", help="Override TimescaleDB DSN.")
    ] = None,
    replay_path: Annotated[
        Path | None, typer.Option("--replay", help="Offline JSONL frame log.")
    ] = None,
    registers: Annotated[Path | None, typer.Option("--registers")] = None,
    json_out: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Query virtual electrical energy and operating summary from TimescaleDB or JSONL replay."""
    bucket_norm = bucket.strip().lower()
    if bucket_norm not in ("raw", "15m", "1h", "1d"):
        raise typer.BadParameter(f"Invalid --bucket {bucket!r}; expected raw|15m|1h|1d.")
    typed_bucket: Literal["raw", "15m", "1h", "1d"] = bucket_norm  # type: ignore[assignment]

    typed_model: Literal["vi", "direct"] | None = None
    if model is not None:
        model_norm = model.strip().lower()
        if model_norm not in ("vi", "direct"):
            raise typer.BadParameter(f"Invalid --model {model!r}; expected vi|direct.")
        typed_model = model_norm  # type: ignore[assignment]

    validated_tz: str | None = None
    if tz is not None:
        try:
            validated_tz = validate_iana_timezone(tz)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc

    if since is not None and (from_ts is not None or to_ts is not None):
        raise typer.BadParameter("Cannot combine --since with --from or --to.")
    if to_ts is not None and from_ts is None:
        raise typer.BadParameter("--to requires --from.")

    if replay_path is not None:
        if validated_tz is not None:
            raise typer.BadParameter("--tz is not supported with --replay.")
        if typed_bucket != "raw":
            raise typer.BadParameter("--bucket other than 'raw' is not supported with --replay.")
        start_opt: datetime | None = None
        end_opt: datetime | None = None
        if since is not None:
            delta = _parse_since(since)
            end_opt = datetime.now(UTC)
            start_opt = end_opt - delta
        elif from_ts is not None:
            start_opt = _parse_iso_to_utc(from_ts, "--from")
            end_opt = _parse_iso_to_utc(to_ts, "--to") if to_ts is not None else datetime.now(UTC)
            if start_opt >= end_opt:
                raise typer.BadParameter("--from must be earlier than --to.")

        cfg = _build_config(None, None, None, None, None, None, None, registers)
        reg_map = load_register_map(cfg.registers_path)
        summary = integrate_jsonl_replay(
            replay_path,
            reg_map,
            PowerCalibration(),
            start=start_opt,
            end=end_opt,
            model=typed_model,
        )
    else:
        if since is not None:
            delta = _parse_since(since)
            end_dt = datetime.now(UTC)
            start_dt = end_dt - delta
        elif from_ts is not None:
            start_dt = _parse_iso_to_utc(from_ts, "--from", tz=validated_tz)
            end_dt = (
                _parse_iso_to_utc(to_ts, "--to", tz=validated_tz)
                if to_ts is not None
                else datetime.now(UTC)
            )
            if start_dt >= end_dt:
                raise typer.BadParameter("--from must be earlier than --to.")
        else:
            end_dt = datetime.now(UTC)
            start_dt = end_dt - timedelta(hours=24)

        db_cfg = _build_db_config(db_url)
        with StorageRepository(
            db_cfg.build_dsn(),
            connect_timeout_s=db_cfg.connect_timeout_s,
            statement_timeout_ms=db_cfg.statement_timeout_ms,
        ) as repo:
            summary = repo.query_energy(
                start_dt,
                end_dt,
                bucket=typed_bucket,
                model=typed_model,
                tz=validated_tz,
            )

    if json_out:
        typer.echo(json.dumps(summary.model_dump(mode="json"), indent=2))
        return

    _render_energy_tables(summary, tz=validated_tz)


# =========================================================================
# Phase 4b Control & Calibration Commands (`sprsun set`, `control`, `calibration`)
# =========================================================================


def _render_preview_table(preview: dict[str, object]) -> Table:
    table = Table(title="Control Change Preview")
    table.add_column("Field", style="bold")
    table.add_column("Value")
    table.add_row("Register", f"{preview['register_key']} ({preview['name']})")
    table.add_row(
        "Address",
        f"FC{int(preview['write_fc']):02d} @ {preview['address']} "  # type: ignore[arg-type]
        f"(read FC{int(preview['fc']):02d})",  # type: ignore[arg-type]
    )
    unit = f" {preview['unit']}" if preview.get("unit") else ""
    table.add_row(
        "Value",
        f"{preview['current_value']}{unit} -> {preview['target_value']}{unit}",
    )
    table.add_row(
        "Raw Wire",
        f"{preview['current_raw']} -> {preview['target_raw']}",
    )
    table.add_row("No-Op", str(preview["is_noop"]))
    table.add_row("Dry Run", str(preview["dry_run"]))
    table.add_row("Control Enabled", str(preview["control_enabled"]))
    if preview.get("snapshot_age_s") is not None:
        table.add_row("Snapshot Age", f"{preview['snapshot_age_s']} s")
    warnings = preview.get("warnings")
    if isinstance(warnings, list) and warnings:
        table.add_row("Warnings", "\n".join(str(w) for w in warnings))
    return table


def _handle_set_mock(
    register_key: str,
    raw_value: str,
    *,
    registers: Path | None,
    dry_run: bool,
    yes: bool,
    locked: bool,
    json_out: bool,
) -> None:
    cfg = _build_config(None, None, None, None, None, None, None, registers)
    reg_map = load_register_map(cfg.registers_path)
    reg = reg_map.by_key(register_key)
    if reg is None or not reg.is_writable:
        console.print(f"[red]Register {register_key!r} is not in the writable allowlist.[/red]")
        raise typer.Exit(code=2)

    try:
        parsed_val = parse_cli_value(reg.data_type, raw_value, enum_values=reg.enum_values)
        target_raw = encode_register_value(reg, parsed_val)
    except ValueError as exc:
        console.print(f"[red]Invalid value:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    tx = MockWritableFW2325Transport(sleep_fn=lambda _s: None)
    cur_res = tx.read_fc(reg.fc, reg.address, 1)
    assert cur_res.ok and cur_res.values
    current_raw = (
        bool(cur_res.values[0]) if reg.fc == FunctionCode.COILS else int(cur_res.values[0])
    )
    current_val = decode_register(reg, [current_raw]).value
    control_enabled = not locked

    preview = {
        "register_key": reg.key,
        "name": reg.name,
        "fc": int(reg.fc),
        "address": reg.address,
        "write_fc": 5 if reg.fc == FunctionCode.COILS else 6,
        "unit": reg.unit,
        "current_value": current_val,
        "target_value": parsed_val,
        "current_raw": current_raw,
        "target_raw": target_raw,
        "is_noop": (type(current_raw) is type(target_raw) and current_raw == target_raw),
        "dry_run": dry_run,
        "control_enabled": control_enabled,
        "warnings": (
            ["Mock mode: no hardware or database touched."]
            + (
                [reg.write_policy.side_effect_note]
                if reg.write_policy and reg.write_policy.side_effect_note
                else []
            )
        ),
    }
    if not json_out:
        console.print(_render_preview_table(preview))

    if not dry_run and not control_enabled:
        console.print("[red]Control writes are disabled (--locked).[/red]")
        raise typer.Exit(code=2)

    if not yes and not typer.confirm("Proceed with mock write?", default=False):
        console.print("[yellow]Cancelled.[/yellow]")
        raise typer.Exit(code=0)

    result = tx.execute_gated_write(
        reg,
        target_raw,
        current_raw,
        dry_run=dry_run,
        control_enabled=control_enabled,
        post_write_settle_ms=0,
    )
    if json_out:
        typer.echo(json.dumps(result.model_dump(mode="json"), indent=2))
    else:
        console.print(
            f"[bold]Result:[/bold] {result.status} "
            f"(pre={result.pre_read_raw}, post={result.post_read_raw})"
        )
    if result.status in _OK_TERMINAL_STATUSES:
        raise typer.Exit(code=0)
    raise typer.Exit(code=1)


def _best_effort_cancel(client: httpx.Client, command_id: int) -> dict[str, object] | None:
    try:
        cancel_resp = client.post(f"/api/v1/control/commands/{command_id}/cancel")
        if cancel_resp.status_code == 409:
            detail_resp = client.get(f"/api/v1/control/commands/{command_id}")
            if detail_resp.is_success:
                return dict(detail_resp.json())
        elif cancel_resp.is_success:
            return {"command": cancel_resp.json(), "events": []}
    except httpx.HTTPError:
        pass
    return None


@app.command(name="set")
def set_register(
    register_key: Annotated[str, typer.Argument(help="Allowlisted register key.")],
    value: Annotated[str, typer.Argument(help="Target logical value.")],
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Queue dry run (pre-read only, zero write PDUs).")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Skip interactive confirmation.")] = False,
    ttl: Annotated[
        int,
        typer.Option(
            "--ttl",
            min=MIN_COMMAND_TTL_S,
            max=MAX_COMMAND_TTL_S,
            help="Command TTL (s).",
        ),
    ] = DEFAULT_COMMAND_TTL_S,
    reason: Annotated[str | None, typer.Option("--reason", help="Optional audit reason.")] = None,
    api_url: Annotated[str | None, typer.Option("--api-url", help="Control API base URL.")] = None,
    wait: Annotated[
        bool, typer.Option("--wait/--no-wait", help="Poll until terminal command status.")
    ] = True,
    wait_timeout: Annotated[
        float, typer.Option("--wait-timeout", help="Wait timeout in seconds.")
    ] = float(DEFAULT_COMMAND_TTL_S),
    json_out: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
    mock: Annotated[
        bool, typer.Option("--mock", help="Run offline against MockWritableFW2325Transport.")
    ] = False,
    locked: Annotated[
        bool, typer.Option("--locked", help="With --mock, simulate SPRSUN_CONTROL_ENABLED=false.")
    ] = False,
    registers: Annotated[Path | None, typer.Option("--registers")] = None,
) -> None:
    """Preview, confirm, and enqueue a gated setpoint/coil change via the control API."""
    if mock:
        _handle_set_mock(
            register_key,
            value,
            registers=registers,
            dry_run=dry_run,
            yes=yes,
            locked=locked,
            json_out=json_out,
        )
        return

    base_url = _resolve_api_url(api_url)
    cfg = _build_config(None, None, None, None, None, None, None, registers)

    try:
        with _make_api_client(base_url) as client:
            # Resolve data_type / enum_values locally if available; else query /control/status.
            data_type: DataType | None = None
            enum_values: dict[int, str] | None = None
            if cfg.registers_path.exists():
                reg_map = load_register_map(cfg.registers_path)
                local_reg = reg_map.by_key(register_key)
                if local_reg is not None:
                    data_type = local_reg.data_type
                    enum_values = local_reg.enum_values
            if data_type is None:
                st_resp = client.get("/api/v1/control/status")
                _fail_for_http_response(st_resp)
                allowlist = st_resp.json().get("allowlist", [])
                match = next(
                    (item for item in allowlist if item.get("register_key") == register_key),
                    None,
                )
                if match is None:
                    console.print(
                        f"[red]Register {register_key!r} is not in the writable allowlist.[/red]"
                    )
                    raise typer.Exit(code=2)
                data_type = DataType(match["data_type"])
                raw_enums = match.get("enum_values")
                enum_values = (
                    {int(k): str(v) for k, v in raw_enums.items()}
                    if isinstance(raw_enums, dict)
                    else None
                )

            try:
                parsed_value = parse_cli_value(data_type, value, enum_values=enum_values)
            except ValueError as exc:
                console.print(f"[red]Invalid value:[/red] {exc}")
                raise typer.Exit(code=2) from exc

            prev_resp = client.post(
                "/api/v1/control/preview",
                json={
                    "register_key": register_key,
                    "value": parsed_value,
                    "dry_run": dry_run,
                },
            )
            _fail_for_http_response(prev_resp)
            preview = prev_resp.json()

            if not json_out:
                console.print(_render_preview_table(preview))

            if not dry_run and not preview["control_enabled"]:
                console.print(
                    "[red]Control writes are disabled (SPRSUN_CONTROL_ENABLED=false).[/red]"
                )
                raise typer.Exit(code=2)

            if not yes and not typer.confirm("Proceed with write?", default=False):
                console.print("[yellow]Cancelled.[/yellow]")
                raise typer.Exit(code=0)

            enqueue_resp = client.post(
                "/api/v1/control/commands",
                json={
                    "register_key": register_key,
                    "value": parsed_value,
                    "expected_current_raw": preview["expected_current_raw"],
                    "confirm": True,
                    "dry_run": dry_run,
                    "ttl_s": ttl,
                    "source": "cli",
                    "reason": reason,
                },
            )
            _fail_for_http_response(enqueue_resp)
            cmd = enqueue_resp.json()
            cmd_id = int(cmd["id"])

            if not wait:
                if json_out:
                    typer.echo(json.dumps(cmd, indent=2))
                else:
                    console.print(f"[green]Queued command #{cmd_id}[/green] status={cmd['status']}")
                raise typer.Exit(code=0)

            deadline = time.monotonic() + max(0.0, wait_timeout)
            try:
                while True:
                    detail_resp = client.get(f"/api/v1/control/commands/{cmd_id}")
                    _fail_for_http_response(detail_resp)
                    detail = detail_resp.json()
                    status = detail["command"]["status"]
                    if status in _TERMINAL_COMMAND_STATUSES:
                        if json_out:
                            typer.echo(json.dumps(detail, indent=2))
                        else:
                            c = detail["command"]
                            console.print(
                                f"[bold]Command #{cmd_id}:[/bold] {status} "
                                f"(pre={c.get('pre_read_raw')}, post={c.get('post_read_raw')})"
                            )
                        raise typer.Exit(code=0 if status in _OK_TERMINAL_STATUSES else 1)

                    if time.monotonic() >= deadline:
                        final = _best_effort_cancel(client, cmd_id)
                        if json_out and final is not None:
                            typer.echo(json.dumps(final, indent=2))
                        else:
                            final_status = (
                                final["command"]["status"]
                                if final and "command" in final
                                else "timeout"
                            )
                            console.print(
                                f"[red]Timed out waiting for command #{cmd_id}; "
                                f"status={final_status}[/red]"
                            )
                        raise typer.Exit(code=1)
                    time.sleep(0.5)
            except KeyboardInterrupt:
                final = _best_effort_cancel(client, cmd_id)
                final_status = (
                    final["command"]["status"] if final and "command" in final else "interrupted"
                )
                console.print(
                    f"[yellow]Interrupted waiting for command #{cmd_id}; "
                    f"status={final_status}[/yellow]"
                )
                raise typer.Exit(code=1) from None
    except httpx.HTTPError as exc:
        console.print(f"[red]Connection error:[/red] {exc}")
        raise typer.Exit(code=1) from exc


@control_app.command(name="status")
def control_status(
    api_url: Annotated[str | None, typer.Option("--api-url")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Show control kill-switch, poller health, budgets, and allowlisted registers."""
    base_url = _resolve_api_url(api_url)
    try:
        with _make_api_client(base_url) as client:
            resp = client.get("/api/v1/control/status")
            _fail_for_http_response(resp)
            data = resp.json()
    except httpx.HTTPError as exc:
        console.print(f"[red]Connection error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if json_out:
        typer.echo(json.dumps(data, indent=2))
        return

    console.print(
        f"[bold]Control Enabled:[/bold] {data['control_enabled']}  "
        f"[bold]Poller Alive:[/bold] {data['poller_alive']}  "
        f"[bold]Pending:[/bold] {data['pending_count']}  "
        f"[bold]Live Budget:[/bold] {data['writes_last_hour']}/{data['max_writes_per_hour']}  "
        f"[bold]Dry-Run Budget:[/bold] {data['dry_runs_last_hour']}/{data['max_dry_runs_per_hour']}"
    )
    table = Table(title=f"Writable Allowlist ({len(data['allowlist'])} registers)")
    table.add_column("Key", style="bold")
    table.add_column("Write FC@Addr", no_wrap=True)
    table.add_column("Type")
    table.add_column("Bounds / Notes")
    for item in data["allowlist"]:
        wp = item["write_policy"]
        bounds = (
            f"{wp['min_value']}..{wp['max_value']} (step {wp['step']})"
            if wp.get("min_value") is not None
            else (f"enum {wp['allowed_values']}" if wp.get("allowed_values") else "bool")
        )
        table.add_row(
            item["register_key"],
            f"FC{item['write_fc']:02d}@{item['address']}",
            item["data_type"],
            bounds,
        )
    console.print(table)


@control_app.command(name="list")
def control_list(
    status: Annotated[str | None, typer.Option("--status")] = None,
    key: Annotated[str | None, typer.Option("--key")] = None,
    limit: Annotated[int, typer.Option("--limit", min=1, max=200)] = 20,
    api_url: Annotated[str | None, typer.Option("--api-url")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List recent control commands."""
    base_url = _resolve_api_url(api_url)
    params: dict[str, object] = {"limit": limit}
    if status is not None:
        params["status"] = status
    if key is not None:
        params["register_key"] = key
    try:
        with _make_api_client(base_url) as client:
            resp = client.get("/api/v1/control/commands", params=params)
            _fail_for_http_response(resp)
            data = resp.json()
    except httpx.HTTPError as exc:
        console.print(f"[red]Connection error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if json_out:
        typer.echo(json.dumps(data, indent=2))
        return

    table = Table(title=f"Control Commands ({len(data['items'])})")
    table.add_column("ID", justify="right")
    table.add_column("Register", style="bold")
    table.add_column("Status")
    table.add_column("Dry", justify="center")
    table.add_column("Target Raw", justify="right")
    table.add_column("Created")
    for item in data["items"]:
        table.add_row(
            str(item["id"]),
            item["register_key"],
            item["status"],
            "yes" if item["dry_run"] else "no",
            str(item["target_raw"]),
            str(item["created_at"]),
        )
    console.print(table)


@control_app.command(name="show")
def control_show(
    command_id: Annotated[int, typer.Argument(help="Command ID.")],
    api_url: Annotated[str | None, typer.Option("--api-url")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Show details and audit timeline for one command."""
    base_url = _resolve_api_url(api_url)
    try:
        with _make_api_client(base_url) as client:
            resp = client.get(f"/api/v1/control/commands/{command_id}")
            _fail_for_http_response(resp)
            data = resp.json()
    except httpx.HTTPError as exc:
        console.print(f"[red]Connection error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if json_out:
        typer.echo(json.dumps(data, indent=2))
        return

    cmd = data["command"]
    console.print(
        f"[bold]Command #{cmd['id']}:[/bold] {cmd['register_key']} "
        f"status={cmd['status']} dry_run={cmd['dry_run']} "
        f"expected={cmd['expected_current_raw']} target={cmd['target_raw']} "
        f"pre={cmd['pre_read_raw']} post={cmd['post_read_raw']}"
    )
    table = Table(title="Audit Events")
    table.add_column("TS")
    table.add_column("Event", style="bold")
    table.add_column("Before")
    table.add_column("Target")
    table.add_column("After")
    for ev in data["events"]:
        table.add_row(
            str(ev["ts"]),
            ev["event_type"],
            str(ev["before_raw"]),
            str(ev["target_raw"]),
            str(ev["after_raw"]),
        )
    console.print(table)


@control_app.command(name="cancel")
def control_cancel(
    command_id: Annotated[int, typer.Argument(help="Command ID to cancel.")],
    api_url: Annotated[str | None, typer.Option("--api-url")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Cancel a queued control command."""
    base_url = _resolve_api_url(api_url)
    try:
        with _make_api_client(base_url) as client:
            resp = client.post(f"/api/v1/control/commands/{command_id}/cancel")
            _fail_for_http_response(resp)
            data = resp.json()
    except httpx.HTTPError as exc:
        console.print(f"[red]Connection error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if json_out:
        typer.echo(json.dumps(data, indent=2))
        return
    console.print(f"[green]Cancelled command #{data['id']}[/green] status={data['status']}")


@control_app.command(name="audit")
def control_audit(
    limit: Annotated[int, typer.Option("--limit", min=1, max=500)] = 30,
    key: Annotated[str | None, typer.Option("--key")] = None,
    event_type: Annotated[str | None, typer.Option("--event-type")] = None,
    api_url: Annotated[str | None, typer.Option("--api-url")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Show immutable control audit log entries."""
    base_url = _resolve_api_url(api_url)
    params: dict[str, object] = {"limit": limit}
    if key is not None:
        params["register_key"] = key
    if event_type is not None:
        params["event_type"] = event_type
    try:
        with _make_api_client(base_url) as client:
            resp = client.get("/api/v1/control/audit", params=params)
            _fail_for_http_response(resp)
            data = resp.json()
    except httpx.HTTPError as exc:
        console.print(f"[red]Connection error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if json_out:
        typer.echo(json.dumps(data, indent=2))
        return

    table = Table(title=f"Control Audit Log ({len(data['items'])})")
    table.add_column("TS")
    table.add_column("Cmd ID", justify="right")
    table.add_column("Event", style="bold")
    table.add_column("Register")
    table.add_column("Before -> After")
    for ev in data["items"]:
        table.add_row(
            str(ev["ts"]),
            str(ev["command_id"]),
            ev["event_type"],
            ev["register_key"],
            f"{ev['before_raw']} -> {ev['after_raw']}",
        )
    console.print(table)


@calibration_app.command(name="show")
def calibration_show(
    api_url: Annotated[str | None, typer.Option("--api-url")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Show active DB-backed power and COP thermal calibration constants."""
    base_url = _resolve_api_url(api_url)
    try:
        with _make_api_client(base_url) as client:
            resp = client.get("/api/v1/calibration")
            _fail_for_http_response(resp)
            data = resp.json()
    except httpx.HTTPError as exc:
        console.print(f"[red]Connection error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if json_out:
        typer.echo(json.dumps(data, indent=2))
        return

    table = Table(title=f"Active Calibration ({data.get('name')})")
    table.add_column("Key", style="bold")
    table.add_column("Value", justify="right")
    for key, val in data.items():
        table.add_row(str(key), str(val))
    console.print(table)


@calibration_app.command(name="set")
def calibration_set(
    set_items: Annotated[
        list[str] | None, typer.Option("--set", help="Repeatable key=value calibration update.")
    ] = None,
    notes: Annotated[str | None, typer.Option("--notes", help="Set calibration notes.")] = None,
    clear_notes: Annotated[
        bool, typer.Option("--clear-notes", help="Clear calibration notes (set to null).")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Skip interactive confirmation.")] = False,
    api_url: Annotated[str | None, typer.Option("--api-url")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Diff, confirm, and update active DB-backed power/COP calibration constants."""
    if notes is not None and clear_notes:
        console.print("[red]Cannot combine --notes and --clear-notes.[/red]")
        raise typer.Exit(code=2)

    try:
        kv = _parse_kv_pairs(set_items, "--set")
    except typer.BadParameter as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc

    patch: dict[str, object] = {}
    for key, raw_val in kv.items():
        if key not in _CALIBRATION_EDITABLE_FIELDS:
            console.print(f"[red]Unknown calibration key:[/red] {key!r}")
            raise typer.Exit(code=2)
        if key == "default_comp_model":
            norm = raw_val.lower()
            if norm not in ("vi", "direct"):
                console.print(f"[red]Invalid default_comp_model {raw_val!r} (vi|direct).[/red]")
                raise typer.Exit(code=2)
            patch[key] = norm
        else:
            try:
                patch[key] = float(raw_val)
            except ValueError as exc:
                console.print(f"[red]Invalid float for {key!r}:[/red] {raw_val!r}")
                raise typer.Exit(code=2) from exc

    if clear_notes:
        patch["notes"] = None
    elif notes is not None:
        patch["notes"] = notes

    if not patch:
        console.print(
            "[red]No calibration fields provided (--set / --notes / --clear-notes).[/red]"
        )
        raise typer.Exit(code=2)

    base_url = _resolve_api_url(api_url)
    try:
        with _make_api_client(base_url) as client:
            cur_resp = client.get("/api/v1/calibration")
            _fail_for_http_response(cur_resp)
            current = cur_resp.json()
            expected_updated_at = current.get("updated_at")
            if expected_updated_at is None:
                console.print("[red]Active calibration has no updated_at timestamp.[/red]")
                raise typer.Exit(code=1)

            if not json_out:
                table = Table(title="Calibration Update Diff")
                table.add_column("Field", style="bold")
                table.add_column("Current", justify="right")
                table.add_column("Proposed", justify="right", style="green")
                for k, new_v in patch.items():
                    table.add_row(k, str(current.get(k)), str(new_v))
                console.print(table)

            if not yes and not typer.confirm("Apply calibration update?", default=False):
                console.print("[yellow]Cancelled.[/yellow]")
                raise typer.Exit(code=0)

            put_resp = client.put(
                "/api/v1/calibration",
                json={
                    "patch": patch,
                    "expected_updated_at": expected_updated_at,
                    "confirm": True,
                },
            )
            _fail_for_http_response(put_resp)
            updated = put_resp.json()
    except httpx.HTTPError as exc:
        console.print(f"[red]Connection error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if json_out:
        typer.echo(json.dumps(updated, indent=2))
    else:
        console.print(f"[green]Calibration updated[/green] updated_at={updated.get('updated_at')}")


@aux_app.command(name="validate")
def aux_validate(
    config: Annotated[
        Path | None, typer.Option("--config", help="Override aux_devices.yaml path.")
    ] = None,
    require_keys: Annotated[
        bool,
        typer.Option("--require-keys", help="Exit non-zero if any key_env is missing or != 16."),
    ] = False,
) -> None:
    """Validate `config/aux_devices.yaml` and check `key_env` presence/length (redacted)."""
    aux_cfg = AuxConfig()
    cfg_path = config if config is not None else aux_cfg.devices_path
    if not cfg_path.is_file():
        console.print(f"[red]Aux devices config not found:[/red] {cfg_path}")
        raise typer.Exit(code=1)

    try:
        devices_cfg = load_aux_devices(cfg_path)
    except Exception as exc:
        console.print(f"[red]Invalid aux devices config {cfg_path}:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    table = Table(title=f"Auxiliary Devices Config ({cfg_path})")
    table.add_column("Device Key", style="bold")
    table.add_column("Role", style="cyan")
    table.add_column("IP")
    table.add_column("Key Env")
    table.add_column("Key Status")

    has_key_issue = False
    for device in devices_cfg.devices:
        key_val, warnings = resolve_aux_device_key(device)
        if key_val is None:
            has_key_issue = True
            key_status = "[yellow]missing[/yellow]"
        elif len(key_val) != 16:
            has_key_issue = True
            key_status = f"[yellow]len={len(key_val)} (expected 16)[/yellow]"
        else:
            key_status = "[green]OK (16 chars, redacted)[/green]"
        table.add_row(device.device_key, device.role, device.ip, device.key_env, key_status)
        for warning in warnings:
            console.print(f"[yellow]Warning:[/yellow] {warning}")

    console.print(table)
    console.print(
        f"[green]Valid aux devices config:[/green] {len(devices_cfg.devices)} device(s)."
    )
    if require_keys and has_key_issue:
        raise typer.Exit(code=1)


@aux_app.command(name="poll")
def aux_poll(
    mock: Annotated[
        bool, typer.Option("--mock", help="Use offline mock auxiliary LAN devices.")
    ] = False,
    once: Annotated[
        bool, typer.Option("--once", help="Run one polling cycle and exit.")
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Do not connect to DB or write heartbeat.")
    ] = False,
    config: Annotated[
        Path | None, typer.Option("--config", help="Override aux_devices.yaml path.")
    ] = None,
    db_url: Annotated[
        str | None, typer.Option("--db-url", help="Override TimescaleDB DSN.")
    ] = None,
    interval: Annotated[
        float | None, typer.Option("--interval", help="Override poll interval (seconds).")
    ] = None,
) -> None:
    """Run the strictly read-only auxiliary LAN telemetry polling worker."""
    from sprsun_monitor.aux_devices import (
        AuxPollerService,
        MockAuxTransport,
        ReadOnlyTuyaClient,
    )

    aux_defaults = AuxConfig()
    updates: dict[str, object] = {}
    if config is not None:
        updates["devices_path"] = config
    if interval is not None:
        updates["poll_interval_s"] = interval
    if dry_run:
        updates["heartbeat_path"] = None
    aux_cfg = aux_defaults.model_copy(update=updates) if updates else aux_defaults

    if not aux_cfg.devices_path.is_file():
        console.print(f"[red]Aux devices config not found:[/red] {aux_cfg.devices_path}")
        raise typer.Exit(code=1)
    devices_cfg = load_aux_devices(aux_cfg.devices_path)

    transport = (
        MockAuxTransport()
        if mock
        else ReadOnlyTuyaClient(
            socket_timeout_s=aux_cfg.socket_timeout_s,
            max_retries=aux_cfg.max_retries,
        )
    )
    mock_env = (
        {dev.key_env: "0123456789abcdef" for dev in devices_cfg.devices} if mock else None
    )

    repo: StorageRepository | None = None
    if not dry_run:
        db_cfg = _build_db_config(db_url)
        repo = StorageRepository(
            db_cfg.build_dsn(),
            connect_timeout_s=db_cfg.connect_timeout_s,
            statement_timeout_ms=db_cfg.statement_timeout_ms,
        )

    try:
        service = AuxPollerService(
            transport,
            devices_cfg,
            repo,
            aux_cfg,
            environ=mock_env,
            env_file=None if mock else Path(".env"),
        )
        if once:
            cycle = service.poll_once(migrate=not dry_run, persist=not dry_run)
            table = Table(
                title=(
                    f"Aux Poll Cycle ({cycle.ok_count}/{len(cycle.diagnostics)} OK, "
                    f"{'dry-run' if dry_run else 'persisted'})"
                )
            )
            table.add_column("Device", style="bold")
            table.add_column("Role", style="cyan")
            table.add_column("Temp °C", justify="right")
            table.add_column("Setp °C", justify="right")
            table.add_column("Power W", justify="right")
            table.add_column("Heating")
            table.add_column("Status")

            by_key = {r.device_key: r for r in cycle.readings}
            for diag in cycle.diagnostics:
                r = by_key.get(diag.device_key)
                if r is None:
                    table.add_row(
                        diag.device_key,
                        "-",
                        "-",
                        "-",
                        "-",
                        "-",
                        f"[red]ERR: {diag.error_message or 'failed'}[/red]",
                    )
                else:
                    table.add_row(
                        r.device_key,
                        r.role,
                        f"{r.temp_c:.1f}" if r.temp_c is not None else "-",
                        f"{r.setpoint_c:.1f}" if r.setpoint_c is not None else "-",
                        f"{r.power_w:.1f}" if r.power_w is not None else "-",
                        str(r.is_heating) if r.is_heating is not None else "-",
                        f"[green]OK ({diag.latency_ms:.0f} ms)[/green]"
                        if diag.latency_ms is not None
                        else "[green]OK[/green]",
                    )
            console.print(table)
            if cycle.ok_count == 0 and len(cycle.diagnostics) > 0:
                raise typer.Exit(code=1)
            return

        console.print(
            f"[green]Starting aux telemetry worker[/green] "
            f"(interval={aux_cfg.poll_interval_s}s, mode={'mock' if mock else 'live'}, "
            f"storage={'dry-run' if dry_run else 'timescaledb'})."
        )
        service.run_forever()
    finally:
        if repo is not None:
            repo.close()
