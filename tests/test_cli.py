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

    bad_tz_replay = runner.invoke(
        app, ["energy", "--replay", str(dump), "--tz", "Europe/Warsaw"]
    )
    assert bad_tz_replay.exit_code != 0

    bad_tz = runner.invoke(app, ["energy", "--tz", "Invalid/Zone"])
    assert bad_tz.exit_code != 0


def test_cli_serve_and_energy_tz(monkeypatch: object) -> None:
    from datetime import UTC, datetime, timedelta
    from typing import Any

    import uvicorn

    from sprsun_monitor.cli import app as cli_mod
    from sprsun_monitor.energy.models import ComponentEnergy, EnergyBucket, EnergySummary

    captured_uvicorn: dict[str, Any] = {}

    def fake_run(web_app: Any, *, host: str, port: int) -> None:
        captured_uvicorn["app"] = web_app
        captured_uvicorn["host"] = host
        captured_uvicorn["port"] = port

    monkeypatch.setattr(uvicorn, "run", fake_run)  # type: ignore[attr-defined]

    res = runner.invoke(
        app,
        ["serve", "--host", "127.0.0.1", "--port", "8181", "--display-tz", "Europe/Warsaw"],
    )
    assert res.exit_code == 0, res.output
    assert captured_uvicorn["host"] == "127.0.0.1"
    assert captured_uvicorn["port"] == 8181
    assert captured_uvicorn["app"].state.api_cfg.display_timezone == "Europe/Warsaw"

    bad_serve = runner.invoke(app, ["serve", "--display-tz", "Bad/Zone"])
    assert bad_serve.exit_code != 0

    # Test sprsun energy --tz passes tz and renders local header
    captured_query: dict[str, Any] = {}
    t0 = datetime(2026, 12, 25, 23, 0, 0, tzinfo=UTC)
    t1 = t0 + timedelta(days=1)

    class DummyRepo:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def __enter__(self) -> DummyRepo:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def query_energy(
            self,
            start: datetime,
            end: datetime,
            *,
            bucket: str = "raw",
            model: str | None = None,
            tz: str | None = None,
        ) -> EnergySummary:
            captured_query["start"] = start
            captured_query["end"] = end
            captured_query["bucket"] = bucket
            captured_query["tz"] = tz
            zero_e = ComponentEnergy(
                comp_kwh_vi=1.0,
                comp_kwh_direct=1.0,
                fan_kwh=0.1,
                pump_kwh=0.2,
                chassis_heater_kwh=0.0,
                crank_heater_kwh=0.0,
                backup_heater_kwh=0.0,
                standby_kwh=0.4,
                total_kwh_vi=1.7,
                total_kwh_direct=1.7,
            )
            return EnergySummary(
                start=start,
                end=end,
                model="vi",
                bucket="1d",
                totals=zero_e,
                valid_hours=24.0,
                coverage_pct=100.0,
                sample_count=100,
                gap_capped_count=0,
                compressor_run_hours=10.0,
                buckets=[
                    EnergyBucket(
                        bucket_start=t0,
                        bucket_end=t1,
                        energy=zero_e,
                        valid_hours=24.0,
                        coverage_pct=100.0,
                        sample_count=100,
                        gap_capped_count=0,
                        compressor_run_hours=10.0,
                    )
                ],
            )

    monkeypatch.setattr(cli_mod, "StorageRepository", DummyRepo)  # type: ignore[attr-defined]
    res_tz = runner.invoke(
        app,
        [
            "energy",
            "--from",
            "2026-12-26T00:00:00",
            "--to",
            "2026-12-27T00:00:00",
            "--bucket",
            "1d",
            "--tz",
            "Europe/Warsaw",
        ],
    )
    assert res_tz.exit_code == 0, res_tz.output
    assert captured_query["tz"] == "Europe/Warsaw"
    # Naive 2026-12-26T00:00:00 in Europe/Warsaw (CET +01:00) -> 2026-12-25T23:00:00Z
    assert captured_query["start"] == datetime(2026, 12, 25, 23, 0, 0, tzinfo=UTC)
    assert "Bucket Start (Europe/Warsaw)" in res_tz.output
    assert "2026-12-26 00:00" in res_tz.output


def test_cli_weather_once_success_and_failure(monkeypatch: object) -> None:
    from typing import Any

    from sprsun_monitor import weather as weather_pkg
    from sprsun_monitor.cli import app as cli_mod
    from sprsun_monitor.weather import client as weather_client_mod

    class DummyRepo:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def __enter__(self) -> DummyRepo:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

    class DummyClient:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def __enter__(self) -> DummyClient:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

    should_fail = False

    class DummyService:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def sync_once(self, *, migrate: bool = True) -> int:
            assert migrate is True
            if should_fail:
                raise weather_client_mod.WeatherClientError("upstream 503")
            return 240

    monkeypatch.setattr(cli_mod, "StorageRepository", DummyRepo)  # type: ignore[attr-defined]
    monkeypatch.setattr(weather_pkg, "OpenMeteoClient", DummyClient)  # type: ignore[attr-defined]
    monkeypatch.setattr(weather_pkg, "WeatherSyncService", DummyService)  # type: ignore[attr-defined]

    ok = runner.invoke(app, ["weather", "--once", "--forecast-days", "3"])
    assert ok.exit_code == 0, ok.output
    assert "upserted=240" in ok.output

    should_fail = True
    fail = runner.invoke(app, ["weather", "--once"])
    assert fail.exit_code == 1
    assert "upstream 503" in fail.output
