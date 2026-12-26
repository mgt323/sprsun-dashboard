"""End-to-end CLI smoke tests via Typer CliRunner."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from sprsun_monitor.cli.app import app

runner = CliRunner()


def test_cli_validate() -> None:
    result = runner.invoke(app, ["validate"])
    assert result.exit_code == 0, result.output
    assert "Valid register map" in result.output


def test_cli_read_mock_json(mock_registers_yaml: Path) -> None:
    result = runner.invoke(
        app,
        [
            "read",
            "--mock",
            "--registers",
            str(mock_registers_yaml),
            "--group",
            "temperatures",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    keys = {r["key"] for r in payload["readings"]}
    assert "supply_water_temp" in keys
    assert "outdoor_temp" in keys


def test_cli_scan_record_replay_and_diff(tmp_path: Path) -> None:
    dump_path = tmp_path / "scan.jsonl"
    scan_res = runner.invoke(
        app,
        [
            "scan",
            "--mock",
            "--fc",
            "3",
            "--range",
            "0:60",
            "--record",
            str(dump_path),
            "--note",
            "CLI smoke test",
            "--panel",
            "supply_c=38.5",
        ],
    )
    assert scan_res.exit_code == 0, scan_res.output
    assert dump_path.exists()

    replay_res = runner.invoke(app, ["replay", str(dump_path), "--no-decode"])
    assert replay_res.exit_code == 0, replay_res.output
    assert "CLI smoke test" in replay_res.output

    diff_res = runner.invoke(
        app,
        ["diff", "--mock", "--fc", "3", "--range", "0:60", "--cycles", "2", "--interval", "0"],
    )
    assert diff_res.exit_code == 0, diff_res.output
    assert "Baseline captured" in diff_res.output


def test_cli_import_csv(tmp_path: Path) -> None:
    csv_path = tmp_path / "ref.csv"
    out_yaml = tmp_path / "out.yaml"
    csv_path.write_text(
        "address,fc,name,data_type,scale,unit\n0,3,Supply Temp,int16,0.1,°C\n",
        encoding="utf-8",
    )
    res = runner.invoke(app, ["import-csv", str(csv_path), "--out", str(out_yaml), "--replace"])
    assert res.exit_code == 0, res.output
    assert out_yaml.exists()
    assert "Imported 1 candidate register" in res.output


def test_cli_compare_json(tmp_path: Path) -> None:
    from sprsun_monitor.modbus.types import FunctionCode, ReadResult
    from sprsun_monitor.recording.format import TargetInfo
    from sprsun_monitor.recording.recorder import JsonlRecorder

    file_a = tmp_path / "a.jsonl"
    file_b = tmp_path / "b.jsonl"
    target = TargetInfo(host="mock", port=0, unit_id=1, framer="tcp", transport_kind="mock")
    with JsonlRecorder(file_a, target, note="run") as rec:
        rec.record(
            ReadResult(fc=FunctionCode.DISCRETE_INPUTS, address=0, count=2, values=[True, False])
        )
    with JsonlRecorder(file_b, target, note="stop") as rec:
        rec.record(
            ReadResult(fc=FunctionCode.DISCRETE_INPUTS, address=0, count=2, values=[False, False])
        )

    res = runner.invoke(app, ["compare", str(file_a), str(file_b), "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["changed_count"] == 1
    assert payload["entries"][0]["address"] == 0
    assert payload["entries"][0]["value_a"] is True
    assert payload["entries"][0]["value_b"] is False


def test_cli_poll_mock_once_dry_run() -> None:
    res = runner.invoke(app, ["poll", "--mock", "--once", "--dry-run"])
    assert res.exit_code == 0, res.output
    assert "Poll cycle OK" in res.output
    assert "dry-run" in res.output


def test_cli_energy_replay_and_validation(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    from sprsun_monitor.modbus.types import FunctionCode
    from sprsun_monitor.recording.format import FrameRecord, SessionHeader, TargetInfo

    t0 = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
    dump = tmp_path / "energy_replay.jsonl"
    header = SessionHeader(
        session_id="cli1",
        started_at=t0,
        target=TargetInfo(host="mock", port=0, unit_id=1, framer="tcp", transport_kind="mock"),
    )
    lines = [header.model_dump_json()]
    seq = 0
    for cycle, offset_s in [(0, 0), (1, 60)]:
        lines.append(
            FrameRecord(
                seq=seq,
                cycle=cycle,
                ts=t0 + timedelta(seconds=offset_s),
                monotonic_ms=offset_s * 1000.0,
                fc=FunctionCode.HOLDING_REGISTERS,
                address=188,
                count=18,
                values=[360, 410] + [0] * 15 + [500],
                latency_ms=30.0,
            ).model_dump_json()
        )
        seq += 1
        lines.append(
            FrameRecord(
                seq=seq,
                cycle=cycle,
                ts=t0 + timedelta(seconds=offset_s + 1),
                monotonic_ms=(offset_s + 1) * 1000.0,
                fc=FunctionCode.HOLDING_REGISTERS,
                address=333,
                count=3,
                values=[14, 136, 59],
                latency_ms=25.0,
            ).model_dump_json()
        )
        seq += 1
    dump.write_text("\n".join(lines) + "\n", encoding="utf-8")

    res_table = runner.invoke(app, ["energy", "--replay", str(dump)])
    assert res_table.exit_code == 0, res_table.output
    assert "Energy Summary" in res_table.output

    res_json = runner.invoke(app, ["energy", "--replay", str(dump), "--json", "--model", "direct"])
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(res_json.output)
    assert payload["model"] == "direct"
    assert payload["sample_count"] == 2
    assert payload["totals"]["total_kwh_direct"] > 0.0

    # Validation error checks
    bad_combo = runner.invoke(
        app, ["energy", "--since", "1h", "--from", "2026-12-26T00:00:00Z"]
    )
    assert bad_combo.exit_code != 0

    bad_since = runner.invoke(app, ["energy", "--since", "abc"])
    assert bad_since.exit_code != 0

    bad_bucket = runner.invoke(app, ["energy", "--replay", str(dump), "--bucket", "1h"])
    assert bad_bucket.exit_code != 0
