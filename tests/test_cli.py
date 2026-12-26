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


def test_cli_read_mock_json() -> None:
    result = runner.invoke(app, ["read", "--mock", "--group", "temperatures", "--json"])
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
