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

import typer
from rich.console import Console
from rich.live import Live
from rich.table import Table

from sprsun_monitor.config import (
    ApiConfig,
    ConnectionConfig,
    DatabaseConfig,
    PollerConfig,
    ScanRange,
    WeatherConfig,
    parse_range_spec,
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
from sprsun_monitor.modbus.replay import (
    MockCarelTransport,
    MockFW2325Transport,
    ReplayTransport,
)
from sprsun_monitor.modbus.types import FramerMode, FunctionCode
from sprsun_monitor.poller.service import TwoTierPoller
from sprsun_monitor.recording.recorder import JsonlReader, JsonlRecorder, RecordingTransport
from sprsun_monitor.registers.importer import import_csv_to_register_map
from sprsun_monitor.registers.loader import load_register_map, save_register_map
from sprsun_monitor.registers.schema import RegisterMap
from sprsun_monitor.storage.repository import StorageRepository

app = typer.Typer(
    name="sprsun",
    help="Strictly read-only Modbus TCP discovery toolkit for Sprsun Select CGK-025V3L (Carel).",
    no_args_is_help=True,
)
db_app = typer.Typer(
    name="db",
    help="TimescaleDB schema migration and status commands.",
    no_args_is_help=True,
)
app.add_typer(db_app, name="db")
console = Console()

_SINCE_RE = re.compile(r"^(\d+)([mhd])$")


def _parse_panel_readings(panel_items: list[str] | None) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in panel_items or []:
        if "=" not in item:
            raise typer.BadParameter(f"Expected --panel key=value, got {item!r}")
        key, val = item.split("=", maxsplit=1)
        parsed[key.strip()] = val.strip()
    return parsed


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

    transport: ReadOnlyTransport = (
        MockFW2325Transport()
        if mock
        else ReadOnlyModbusClient(
            host=cfg.host,
            port=cfg.port,
            unit_id=cfg.unit_id,
            framer=cfg.framer,
            timeout_ms=cfg.timeout_ms,
            delay_ms=cfg.delay_ms,
        )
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
