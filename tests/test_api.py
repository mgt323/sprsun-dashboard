"""Offline unit tests for the read-only Phase 3 FastAPI service."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from sprsun_monitor.api import create_app
from sprsun_monitor.config import ApiConfig, AuxConfig, WeatherConfig, load_aux_devices
from sprsun_monitor.energy.integrator import evaluate_basis_energy
from sprsun_monitor.energy.models import (
    BasisIntegrals,
    EnergyBucket,
    EnergySummary,
    PowerCalibration,
)
from sprsun_monitor.energy.state import (
    FC02_D03_DEFROST_BIT,
    classify_operating_state,
    compute_dhw_trend_c_per_h,
)
from sprsun_monitor.registers.loader import load_register_map
from sprsun_monitor.registers.schema import RegisterMap
from sprsun_monitor.storage.models import (
    ActivePowerBucketPoint,
    AuditEventType,
    AuxDeviceLiveState,
    AuxHistoryBucketRow,
    CommandStatus,
    ConfigSnapshotRow,
    ControlAuditRow,
    ControlCommandRow,
    ControlQueueSummary,
    DailySignaturePoint,
    DhwHeaterEnergyStats,
    DiagnosticsReport,
    DiagnosticsSummary,
    DiagnosticsTierSummary,
    EnergyCalendarBucket,
    EnergyCalendarReport,
    EnergyTemperatureProfile,
    FoulingBandStat,
    FoulingDayRow,
    LiveSnapshotData,
    PollDiagnosticRow,
    RelayBitStats,
    SettingsSnapshotData,
    StorageTimeoutError,
    StorageUnavailableError,
    TelemetryBucketRow,
    TelemetryFastRow,
    WeatherHourlyRow,
    WeatherQueryResult,
)

NOW_UTC = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)


class FakeReadRepository:
    """In-memory fake implementing `ReadOnlyStorageRepository` for offline API tests."""

    def __init__(self) -> None:
        self.db_ok = True
        self.schema_ok = True
        self.raise_error: Exception | None = None
        self.calibration = PowerCalibration(
            name="default",
            pump_min_w=93.0,
            pump_var_w=0.0,
            updated_at=NOW_UTC - timedelta(hours=1),
            notes="Speed 3 fixed pump",
        )
        self.latest_telemetry: TelemetryFastRow | None = None
        self.latest_diagnostic: PollDiagnosticRow | None = None
        self.dhw_trend_samples: list[tuple[datetime, float | None, bool]] = []
        self.raw_rows: list[TelemetryFastRow] = []
        self.bucket_rows: list[TelemetryBucketRow] = []
        self.fouling_rows: list[FoulingDayRow] = []
        self.snapshots: list[ConfigSnapshotRow] = []
        self.diagnostics_report: DiagnosticsReport | None = None
        self.energy_profile: EnergyTemperatureProfile | None = None
        self.energy_calendar: EnergyCalendarReport | None = None
        self.current_weather: WeatherHourlyRow | None = None
        self.weather_result: WeatherQueryResult | None = None
        self.settings_data: SettingsSnapshotData | None = None
        self.aux_live: dict[str, AuxDeviceLiveState] = {}
        self.aux_history: list[AuxHistoryBucketRow] = []
        self.dhw_heater_energy: DhwHeaterEnergyStats = DhwHeaterEnergyStats()
        self.last_calls: dict[str, Any] = {}

    def _check(self) -> None:
        if self.raise_error is not None:
            raise self.raise_error

    def ping(self) -> tuple[bool, bool]:
        self._check()
        return (self.db_ok, self.schema_ok)

    def get_active_calibration(self) -> PowerCalibration:
        self._check()
        return self.calibration

    def fetch_latest_telemetry(self) -> TelemetryFastRow | None:
        self._check()
        return self.latest_telemetry

    def fetch_latest_diagnostic(
        self, tier: Literal["fast", "slow"] = "fast"
    ) -> PollDiagnosticRow | None:
        self._check()
        self.last_calls["latest_diag_tier"] = tier
        return self.latest_diagnostic

    def fetch_dhw_trend_samples(
        self, end_ts: datetime, *, window_minutes: int = 60
    ) -> list[tuple[datetime, float | None, bool]]:
        self._check()
        self.last_calls["dhw_trend_samples"] = (end_ts, window_minutes)
        return list(self.dhw_trend_samples)

    def fetch_current_weather(self, now_utc: datetime) -> WeatherHourlyRow | None:
        self._check()
        self.last_calls["current_weather"] = now_utc
        return self.current_weather

    def query_weather(
        self,
        start: datetime,
        end: datetime,
        *,
        now_utc: datetime,
        include_forecast: bool = True,
        forecast_hours: int = 48,
    ) -> WeatherQueryResult:
        self._check()
        self.last_calls["weather"] = (start, end, now_utc, include_forecast, forecast_hours)
        if self.weather_result is not None:
            return self.weather_result
        return WeatherQueryResult()

    def fetch_live_snapshot(self, now_utc: datetime) -> LiveSnapshotData:
        self._check()
        self.last_calls["live_snapshot"] = now_utc
        return LiveSnapshotData(
            calibration=self.calibration,
            latest_telemetry=self.latest_telemetry,
            dhw_trend_samples=list(self.dhw_trend_samples)
            if self.latest_telemetry is not None
            else [],
            latest_diagnostic=self.latest_diagnostic
            if self.latest_telemetry is not None
            else None,
            current_weather=self.current_weather,
        )

    def query_telemetry_raw(self, start: datetime, end: datetime) -> list[TelemetryFastRow]:
        self._check()
        self.last_calls["telemetry_raw"] = (start, end)
        return list(self.raw_rows)

    def query_telemetry_bucketed(
        self,
        start: datetime,
        end: datetime,
        bucket: Literal["5m", "15m", "1h", "1d"],
        *,
        tz: str | None = None,
    ) -> list[TelemetryBucketRow]:
        self._check()
        self.last_calls["telemetry_bucketed"] = (start, end, bucket, tz)
        return list(self.bucket_rows)

    def query_energy(
        self,
        start: datetime,
        end: datetime,
        *,
        bucket: Literal["raw", "15m", "1h", "1d"] = "raw",
        model: Literal["vi", "direct"] | None = None,
        tz: str | None = None,
        flow_lpm: float | None = None,
        glycol_heat_cap_wh_per_l_k: float | None = None,
    ) -> EnergySummary:
        self._check()
        self.last_calls["energy"] = (
            start,
            end,
            bucket,
            model,
            tz,
            flow_lpm,
            glycol_heat_cap_wh_per_l_k,
        )
        cal = self.calibration
        selected_model = model or cal.default_comp_model
        basis = BasisIntegrals(
            valid_hours=1.0,
            compressor_run_hours=0.8,
            motor_kwh_raw=1.2,
            motor_vi_kvah=1.3,
            fan_on_hours=0.8,
            fan_cubic_hours=0.2,
            pump_on_hours=1.0,
            pump_cubic_hours=1.0,
        )
        totals = evaluate_basis_energy(basis, cal)
        buckets = (
            []
            if bucket == "raw"
            else [
                EnergyBucket(
                    bucket_start=start,
                    bucket_end=start + timedelta(hours=1),
                    energy=totals,
                    valid_hours=1.0,
                    coverage_pct=100.0,
                    sample_count=144,
                    gap_capped_count=0,
                    compressor_run_hours=0.8,
                    avg_inlet_temp_c=31.0,
                    avg_outlet_temp_c=36.0,
                    avg_outdoor_temp_c=1.0,
                    avg_hot_water_temp_c=40.0,
                    avg_comp_speed_rps=48.0,
                    avg_poll_latency_ms=110.0,
                )
            ]
        )
        return EnergySummary(
            start=start,
            end=end,
            model=selected_model,
            bucket=bucket,
            totals=totals,
            valid_hours=1.0,
            coverage_pct=100.0,
            sample_count=144,
            gap_capped_count=0,
            compressor_run_hours=0.8,
            buckets=buckets,
        )

    def query_fouling_daily(
        self,
        start: datetime,
        end: datetime,
        raw_bands: Sequence[tuple[str, float, float]],
        *,
        model: Literal["vi", "direct"],
        tz: str,
        min_samples: int = 10,
    ) -> list[FoulingDayRow]:
        self._check()
        self.last_calls["fouling"] = (start, end, list(raw_bands), model, tz, min_samples)
        return list(self.fouling_rows)

    def query_diagnostics(
        self,
        start: datetime,
        end: datetime,
        *,
        bucket: Literal["15m", "1h", "1d"],
        tz: str | None = None,
        error_limit: int = 50,
    ) -> DiagnosticsReport:
        self._check()
        self.last_calls["diagnostics"] = (start, end, bucket, tz, error_limit)
        if self.diagnostics_report is not None:
            return self.diagnostics_report
        return DiagnosticsReport(
            start=start,
            end=end,
            bucket=bucket,
            summary=DiagnosticsSummary(
                fast=DiagnosticsTierSummary(),
                slow=DiagnosticsTierSummary(),
            ),
            series=[],
            recent_errors=[],
        )

    def query_config_snapshots(
        self,
        *,
        limit: int = 30,
        reason: Literal["startup", "changed", "audit"] | None = None,
    ) -> list[ConfigSnapshotRow]:
        self._check()
        self.last_calls["config_snapshots"] = (limit, reason)
        return list(self.snapshots)

    def fetch_latest_settings_snapshot(self) -> SettingsSnapshotData:
        self._check()
        self.last_calls["settings_snapshot"] = True
        if self.settings_data is not None:
            return self.settings_data.model_copy(update={"calibration": self.calibration})
        return SettingsSnapshotData(calibration=self.calibration)

    def fetch_latest_config_snapshot(self) -> ConfigSnapshotRow | None:
        self._check()
        return self.snapshots[0] if self.snapshots else None

    def get_control_queue_summary(self, now_utc: datetime) -> ControlQueueSummary:
        self._check()
        return ControlQueueSummary(latest_fast_diag=self.latest_diagnostic)

    def list_control_commands(
        self,
        *,
        limit: int = 30,
        status: CommandStatus | None = None,
        register_key: str | None = None,
    ) -> list[ControlCommandRow]:
        self._check()
        return []

    def get_control_command_with_events(
        self,
        command_id: int,
    ) -> tuple[ControlCommandRow, list[ControlAuditRow]] | None:
        self._check()
        return None

    def list_control_audit(
        self,
        *,
        limit: int = 50,
        register_key: str | None = None,
        event_type: AuditEventType | None = None,
    ) -> list[ControlAuditRow]:
        self._check()
        return []

    def query_energy_temperature_profile(
        self,
        start: datetime,
        end: datetime,
        *,
        model: Literal["vi", "direct"] | None = None,
        tz: str,
        flow_lpm: float | None = None,
        glycol_heat_cap_wh_per_l_k: float | None = None,
        now_utc: datetime | None = None,
    ) -> EnergyTemperatureProfile:
        self._check()
        self.last_calls["energy_profile"] = (
            start,
            end,
            model,
            tz,
            flow_lpm,
            glycol_heat_cap_wh_per_l_k,
            now_utc,
        )
        if self.energy_profile is not None:
            return self.energy_profile
        return EnergyTemperatureProfile(
            start=start,
            end=end,
            daily_start=min(start, end - timedelta(days=30)),
            daily_end=end,
            tz=tz,
            model=model or self.calibration.default_comp_model,
            bucket_size="15m",
            active_power=[],
            daily_signature=[],
        )

    def query_energy_calendar(
        self,
        *,
        mode: Literal["month", "year"],
        year: int,
        month: int | None = None,
        model: Literal["vi", "direct"] | None = None,
        tz: str,
        now_utc: datetime | None = None,
    ) -> EnergyCalendarReport:
        self._check()
        self.last_calls["energy_calendar"] = (mode, year, month, model, tz, now_utc)
        if self.energy_calendar is not None:
            return self.energy_calendar
        slot_count = 12 if mode == "year" else 31
        return EnergyCalendarReport(
            mode=mode,
            year=year,
            month=month,
            tz=tz,
            model=model or self.calibration.default_comp_model,
            available_years=[year],
            total_kwh=0.0,
            avg_outdoor_temp_c=None,
            buckets=[
                EnergyCalendarBucket(index=i, period_start=NOW_UTC)
                for i in range(1, slot_count + 1)
            ],
        )

    def fetch_aux_live(
        self, device_keys: Sequence[str] | None = None
    ) -> dict[str, AuxDeviceLiveState]:
        self._check()
        self.last_calls["aux_live"] = list(device_keys) if device_keys is not None else None
        return dict(self.aux_live)

    def query_aux_history(
        self,
        start: datetime,
        end: datetime,
        *,
        device_key: str | None = None,
        role: str | None = None,
        bucket_minutes: int = 1,
    ) -> list[AuxHistoryBucketRow]:
        self._check()
        self.last_calls["aux_history"] = (start, end, device_key, role, bucket_minutes)
        return list(self.aux_history)

    def query_dhw_heater_energy(
        self,
        start: datetime,
        end: datetime,
        *,
        active_power_min_w: float = 50.0,
        heating_threshold_w: float = 500.0,
        max_gap_s: float = 300.0,
    ) -> DhwHeaterEnergyStats:
        self._check()
        self.last_calls["dhw_heater_energy"] = (
            start,
            end,
            active_power_min_w,
            heating_threshold_w,
            max_gap_s,
        )
        return self.dhw_heater_energy


def _sample_row(
    ts: datetime,
    *,
    gap_capped: bool = False,
    mask0: int | None = (1 << 6) | (1 << 8),
    mask178: int | None = (1 << 1),
) -> TelemetryFastRow:
    return TelemetryFastRow(
        ts=ts,
        inlet_temp_c=31.0,
        outlet_temp_c=36.0,
        outdoor_temp_c=1.5,
        hot_water_temp_c=38.0,
        coil_temp_c=-2.0,
        discharge_gas_temp_c=67.0,
        suction_gas_temp_c=2.0,
        evaporation_temp_c=-4.5,
        suction_superheat_k=6.5,
        discharge_pressure_bar=21.0,
        suction_pressure_bar=6.0,
        fan_output_pct=55.0,
        pump_output_pct=100.0,
        comp_req_capacity_pct=60.0,
        comp_act_capacity_pct=58.0,
        comp_act_speed_rps=48.0,
        motor_power_kw=1.4,
        motor_voltage_v=136,
        motor_current_a=5.9,
        dc_fan1_feedback_rpm=0,
        dc_fan2_feedback_rpm=450,
        do2_fan_low_speed=True,
        do6_crank_heater=False,
        candidates={"unit_status_candidate": 1, "drive_temp_candidate": 26.5},
        raw_fc02_0_14_mask=mask0,
        raw_fc02_178_186_mask=mask178,
        gap_capped=gap_capped,
        poll_latency_ms=115.0,
    )


def _make_client(
    fw2325_mock_register_map: RegisterMap,
    repo: FakeReadRepository | None = None,
) -> tuple[TestClient, FakeReadRepository]:
    fake = repo or FakeReadRepository()
    api_cfg = ApiConfig(_env_file=None)  # type: ignore[call-arg]
    weather_cfg = WeatherConfig(_env_file=None)  # type: ignore[call-arg]
    app = create_app(
        repo=fake,
        reg_map=fw2325_mock_register_map,
        api_cfg=api_cfg,
        weather_cfg=weather_cfg,
        fast_interval_s=25.0,
        now_fn=lambda: NOW_UTC,
    )
    return TestClient(app), fake


def test_api_routes_are_strictly_get_only(fw2325_mock_register_map: RegisterMap) -> None:
    app = create_app(
        repo=FakeReadRepository(),
        reg_map=fw2325_mock_register_map,
        api_cfg=ApiConfig(_env_file=None),  # type: ignore[call-arg]
        weather_cfg=WeatherConfig(_env_file=None),  # type: ignore[call-arg]
    )
    allowed_non_get = {
        ("POST", "/api/v1/control/preview"),
        ("POST", "/api/v1/control/commands"),
        ("POST", "/api/v1/control/commands/{command_id}/cancel"),
        ("PUT", "/api/v1/calibration"),
    }
    found_non_get: set[tuple[str, str]] = set()
    for path, path_item in app.openapi()["paths"].items():
        for method in path_item:
            upper = method.upper()
            if upper not in {"GET", "HEAD", "OPTIONS"}:
                found_non_get.add((upper, path))
    assert found_non_get == allowed_non_get
    # Keep APIRoute import active for static route checks.
    assert any(isinstance(r, APIRoute) for r in app.routes)


def test_health_ok_and_degraded(fw2325_mock_register_map: RegisterMap) -> None:
    client, repo = _make_client(fw2325_mock_register_map)
    repo.latest_telemetry = _sample_row(NOW_UTC - timedelta(seconds=12))

    res = client.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["db_ok"] is True
    assert body["schema_ok"] is True
    assert body["sample_age_s"] == pytest.approx(12.0)

    # Schema not migrated yet -> 503 degraded
    repo.schema_ok = False
    res_schema = client.get("/health")
    assert res_schema.status_code == 503
    assert res_schema.json()["status"] == "degraded"
    assert res_schema.json()["db_ok"] is True
    assert res_schema.json()["schema_ok"] is False

    # DB unreachable / timeout -> 503 degraded
    repo.schema_ok = True
    repo.raise_error = StorageTimeoutError("timeout")
    res_down = client.get("/health")
    assert res_down.status_code == 503
    assert res_down.json()["status"] == "degraded"
    assert res_down.json()["db_ok"] is False


def test_metadata_series_keys_plotted_candidates_and_fc02_fallback(
    fw2325_mock_register_map: RegisterMap,
) -> None:
    client, _repo = _make_client(fw2325_mock_register_map)
    res = client.get("/api/v1/metadata")
    assert res.status_code == 200
    data = res.json()
    assert data["display_timezone"] == "Europe/Warsaw"
    assert data["fast_interval_s"] == 25.0
    assert len(data["fouling_bands_kw"]) == 3

    reg_by_key = {r["key"]: r for r in data["registers"]}
    assert reg_by_key["inlet_temp"]["series_key"] == "inlet_temp_c"
    assert reg_by_key["compressor_actual_speed_rps"]["series_key"] == "comp_act_speed_rps"
    # Fix #3: plotted candidates map explicitly to TelemetrySeriesPayload keys
    assert reg_by_key["unit_status_candidate"]["series_key"] == "unit_status_candidate"
    assert reg_by_key["drive_temp_candidate"]["series_key"] == "drive_temp_candidate"
    # Unplotted registers keep series_key = None
    assert reg_by_key["motor_power_kw"]["series_key"] is None
    assert reg_by_key["dc_fan2_feedback_rpm"]["series_key"] is None
    assert reg_by_key["rtc_year"]["series_key"] is None
    assert reg_by_key["do2_fan_low_speed"]["series_key"] is None

    # 24 ordered FC02 bits (0..14 + 178..186) with synthetic fallback for unmapped bits
    assert len(data["fc02_bits"]) == 24
    bits_by_addr = {b["address"]: b for b in data["fc02_bits"]}
    assert bits_by_addr[6]["key"] == "do2_fan_low_speed"
    assert bits_by_addr[6]["verified"] is True
    assert bits_by_addr[0]["key"] == "fc02_0"
    assert bits_by_addr[0]["label"] == "FC02@0"
    assert bits_by_addr[179]["key"] == "fc02_179"
    assert bits_by_addr[179]["bit_offset"] == 1


def test_live_empty_active_stale_and_nullable_masks(
    fw2325_mock_register_map: RegisterMap,
) -> None:
    client, repo = _make_client(fw2325_mock_register_map)

    # Empty DB returns 200 with has_data=False and is_stale=True
    empty = client.get("/api/v1/live")
    assert empty.status_code == 200
    body = empty.json()
    assert body["has_data"] is False
    assert body["is_stale"] is True
    assert body["operating_state"] is None
    assert body["dhw_trend_c_per_h"] is None
    assert body["candidates"] == {}
    assert body["fc02"] == {}
    assert body["power_w"] is None

    # Active sample with nullable 178..186 mask and 30-min warming DHW trend
    repo.latest_telemetry = _sample_row(
        NOW_UTC - timedelta(seconds=120),
        mask0=(1 << 6) | (1 << 8),
        mask178=None,
    )
    t_latest = NOW_UTC - timedelta(seconds=120)
    repo.dhw_trend_samples = [
        (t_latest - timedelta(minutes=30), 37.0, False),
        (t_latest - timedelta(minutes=15), 37.5, False),
        (t_latest, 38.0, False),
    ]
    repo.latest_diagnostic = PollDiagnosticRow(
        ts=NOW_UTC - timedelta(seconds=120),
        tier="fast",
        ok=True,
        poll_latency_ms=115.0,
        batches_count=5,
    )
    live = client.get("/api/v1/live?model=direct")
    assert live.status_code == 200
    data = live.json()
    assert data["has_data"] is True
    assert data["is_stale"] is True  # 120s > 90s
    assert data["selected_model"] == "direct"
    assert data["operating_state"] == "heating"
    assert data["dhw_trend_c_per_h"] == pytest.approx(2.0)
    assert data["temperatures"]["delta_t_c"] == pytest.approx(5.0)
    assert data["temperatures"]["dhw_minus_outlet_c"] == pytest.approx(2.0)
    assert data["actuators"]["fan_rpm"] == pytest.approx(450.0)
    assert data["power_w"]["pump_w"] == pytest.approx(93.0)
    assert data["fc02"]["do2_fan_low_speed"] is True
    assert data["fc02"]["do6_crank_heater"] is False
    assert data["fc02"]["fc02_179"] is None
    assert data["latest_diagnostic"]["tier"] == "fast"


def test_telemetry_raw_and_bucketed_columnar_payloads(
    fw2325_mock_register_map: RegisterMap,
) -> None:
    client, repo = _make_client(fw2325_mock_register_map)
    repo.raw_rows = [
        _sample_row(NOW_UTC - timedelta(seconds=50), gap_capped=False),
        _sample_row(
            NOW_UTC - timedelta(seconds=25),
            gap_capped=True,
            mask0=(1 << 6) | (1 << 8) | (1 << FC02_D03_DEFROST_BIT),
        ),
    ]

    raw_res = client.get("/api/v1/telemetry?preset=24h")
    assert raw_res.status_code == 200
    raw = raw_res.json()
    assert raw["resolution"] == "raw"
    assert raw["sample_count"] == 2
    assert raw["gap_capped"] == [False, True]
    assert raw["bucket_sample_counts"] is None
    assert raw["series"]["delta_t_c"] == [5.0, 5.0]
    assert raw["series"]["dhw_minus_outlet_c"] == [2.0, 2.0]
    assert raw["series"]["unit_status_candidate"] == [1, 1]
    assert raw["series"]["drive_temp_candidate"] == [26.5, 26.5]
    assert raw["series"]["operating_state"] == ["heating", "defrost"]
    assert raw["relays"]["mode"] == "stepped"
    assert raw["relays"]["bits"]["do2_fan_low_speed"]["values"] == [1, 1]

    # Bucketed 7d -> 15m duty_cycle with average-derived delta_t and bucket sample counts
    repo.bucket_rows = [
        TelemetryBucketRow(
            bucket_start=NOW_UTC - timedelta(minutes=15),
            bucket_end=NOW_UTC,
            inlet_temp_c=30.0,
            outlet_temp_c=34.5,
            hot_water_temp_c=36.0,
            basis=BasisIntegrals(
                valid_hours=0.25,
                compressor_run_hours=0.25,
                motor_kwh_raw=0.3,
                motor_vi_kvah=0.35,
                pump_on_hours=0.25,
                pump_cubic_hours=0.25,
            ),
            sample_count=36,
            gap_capped_count=0,
            fc02_bits={6: RelayBitStats(duty_pct=50.0, any_active=True)},
        )
    ]
    buck_res = client.get("/api/v1/telemetry?preset=7d&model=direct")
    assert buck_res.status_code == 200
    buck = buck_res.json()
    assert buck["resolution"] == "15m"
    assert buck["gap_capped"] is None
    assert buck["bucket_sample_counts"] == [36]
    assert buck["series"]["delta_t_c"] == [4.5]
    assert buck["series"]["dhw_minus_outlet_c"] == [1.5]
    assert buck["series"]["unit_status_candidate"] is None
    assert buck["series"]["drive_temp_candidate"] is None
    assert buck["series"]["operating_state"] is None
    assert buck["series"]["power_pump_w"] == [93.0]
    assert buck["relays"]["mode"] == "duty_cycle"
    assert buck["relays"]["bits"]["do2_fan_low_speed"]["duty_pct"] == [50.0]
    assert buck["relays"]["bits"]["do2_fan_low_speed"]["any_active"] == [True]


def test_energy_fouling_diagnostics_snapshots_and_calibration(
    fw2325_mock_register_map: RegisterMap,
) -> None:
    client, repo = _make_client(fw2325_mock_register_map)

    # Energy: bucket=raw allowed on season (180d)
    en_res = client.get("/api/v1/energy?preset=season&bucket=raw&model=direct&tz=Europe/Warsaw")
    assert en_res.status_code == 200
    en = en_res.json()
    assert en["bucket"] == "raw"
    assert en["model"] == "direct"
    assert en["tz"] == "Europe/Warsaw"
    assert en["buckets"] == []

    # Fouling: rejects 24h, accepts season, inverts bands
    assert client.get("/api/v1/fouling?preset=24h").status_code == 422
    repo.fouling_rows = [
        FoulingDayRow(
            day_start=NOW_UTC - timedelta(days=1),
            avg_outdoor_temp_c=-2.0,
            bands={
                "low": FoulingBandStat(median_delta_t_c=4.7, sample_count=15),
                "mid": FoulingBandStat(median_delta_t_c=None, sample_count=4),
                "high": FoulingBandStat(median_delta_t_c=5.5, sample_count=20),
            },
        )
    ]
    foul_res = client.get("/api/v1/fouling?preset=season&min_samples=10")
    assert foul_res.status_code == 200
    foul = foul_res.json()
    assert foul["series"]["low"]["median_delta_t_c"] == [4.7]
    assert foul["series"]["mid"]["median_delta_t_c"] == [None]
    assert len(repo.last_calls["fouling"][2]) == 3

    # Diagnostics: empty tiers report ok_rate_pct = None
    diag_res = client.get("/api/v1/diagnostics?preset=24h")
    assert diag_res.status_code == 200
    diag = diag_res.json()
    assert diag["bucket"] == "1h"
    assert diag["summary"]["fast"]["ok_rate_pct"] is None
    assert diag["summary"]["slow"]["ok_rate_pct"] is None

    # Config snapshots diff enrichment (mapped + unmapped + optional old)
    repo.snapshots = [
        ConfigSnapshotRow(
            ts=NOW_UTC,
            fingerprint="fp1",
            reason="changed",
            blocks={},
            diff={
                "fc3:188": {"old": 300, "new": 315},
                "fc3:42": {"new": 7},
            },
            poll_latency_ms=85.0,
            recovered_retries=0,
        )
    ]
    snap_res = client.get("/api/v1/config-snapshots?limit=10&reason=changed")
    assert snap_res.status_code == 200
    items = snap_res.json()["items"]
    assert len(items) == 1
    diffs = {d["address_key"]: d for d in items[0]["diff"]}
    assert diffs["fc3:188"]["key"] == "inlet_temp"
    assert diffs["fc3:188"]["old_decoded"] == pytest.approx(30.0)
    assert diffs["fc3:188"]["new_decoded"] == pytest.approx(31.5)
    assert diffs["fc3:42"]["key"] is None
    assert diffs["fc3:42"]["name"] == "FC03@42"
    assert diffs["fc3:42"]["old_raw"] is None
    assert diffs["fc3:42"]["new_decoded"] == 7

    # Calibration endpoint
    cal_res = client.get("/api/v1/calibration")
    assert cal_res.status_code == 200
    assert cal_res.json()["pump_min_w"] == pytest.approx(93.0)
    assert cal_res.json()["notes"] == "Speed 3 fixed pump"


def test_explicit_span_caps_validation_and_error_handlers(
    fw2325_mock_register_map: RegisterMap,
) -> None:
    client, repo = _make_client(fw2325_mock_register_map)

    # Fix #2: explicit resolution/bucket span caps
    # Telemetry raw > 48h -> 422; raw == 48h -> 200
    t_end = NOW_UTC.isoformat()
    t_49h = (NOW_UTC - timedelta(hours=49)).isoformat()
    t_48h = (NOW_UTC - timedelta(hours=48)).isoformat()
    assert (
        client.get("/api/v1/telemetry", params={"start": t_49h, "end": t_end, "resolution": "raw"})
        .status_code
        == 422
    )
    assert (
        client.get("/api/v1/telemetry", params={"start": t_48h, "end": t_end, "resolution": "raw"})
        .status_code
        == 200
    )

    # Telemetry 5m > 14d -> 422; 15m > 45d -> 422; 1h > 180d -> 422
    t_15d = (NOW_UTC - timedelta(days=15)).isoformat()
    t_46d = (NOW_UTC - timedelta(days=46)).isoformat()
    t_181d = (NOW_UTC - timedelta(days=181)).isoformat()
    t_401d = (NOW_UTC - timedelta(days=401)).isoformat()
    assert (
        client.get("/api/v1/telemetry", params={"start": t_15d, "end": t_end, "resolution": "5m"})
        .status_code
        == 422
    )
    assert (
        client.get("/api/v1/telemetry", params={"start": t_46d, "end": t_end, "resolution": "15m"})
        .status_code
        == 422
    )
    assert (
        client.get("/api/v1/telemetry", params={"start": t_181d, "end": t_end, "resolution": "1h"})
        .status_code
        == 422
    )
    assert (
        client.get("/api/v1/telemetry", params={"start": t_401d, "end": t_end, "resolution": "1d"})
        .status_code
        == 422
    )

    # Energy explicit bucket caps (15m <= 45d, 1h <= 180d, raw <= 400d)
    assert (
        client.get("/api/v1/energy", params={"start": t_46d, "end": t_end, "bucket": "15m"})
        .status_code
        == 422
    )
    assert (
        client.get("/api/v1/energy", params={"start": t_181d, "end": t_end, "bucket": "1h"})
        .status_code
        == 422
    )
    t_399d = (NOW_UTC - timedelta(days=399)).isoformat()
    assert (
        client.get(
            "/api/v1/energy",
            params={"start": t_399d, "end": t_end, "bucket": "raw"},
        ).status_code
        == 200
    )

    # Diagnostics explicit bucket caps (15m <= 45d, 1h <= 180d)
    assert (
        client.get("/api/v1/diagnostics", params={"start": t_46d, "end": t_end, "bucket": "15m"})
        .status_code
        == 422
    )
    assert (
        client.get("/api/v1/diagnostics", params={"start": t_181d, "end": t_end, "bucket": "1h"})
        .status_code
        == 422
    )

    # Invalid tz (ZoneInfoNotFoundError -> 422), conflicting preset+start -> 422, end without start
    assert client.get("/api/v1/telemetry?preset=24h&tz=Invalid/Zone").status_code == 422
    assert (
        client.get("/api/v1/telemetry", params={"preset": "24h", "start": t_48h}).status_code == 422
    )
    assert client.get("/api/v1/telemetry", params={"end": t_end}).status_code == 422

    # Fix #1: MRO exception handler dispatch: Timeout -> 504, Unavailable -> 503
    repo.raise_error = StorageTimeoutError("query timed out")
    assert client.get("/api/v1/calibration").status_code == 504

    repo.raise_error = StorageUnavailableError("db down")
    assert client.get("/api/v1/calibration").status_code == 503


def test_static_dashboard_and_vendored_echarts_cache_headers(
    fw2325_mock_register_map: RegisterMap,
) -> None:
    client, _repo = _make_client(fw2325_mock_register_map)

    index_res = client.get("/")
    assert index_res.status_code == 200
    assert index_res.headers.get("cache-control") == "no-cache"
    assert '<html lang="pl">' in index_res.text
    assert "/static/i18n.js" in index_res.text
    assert "/static/modal.js" in index_res.text
    assert "/static/calibration.js" in index_res.text
    assert "/static/settings.js" in index_res.text
    assert 'id="control-modal"' in index_res.text
    assert 'id="calibration-modal"' in index_res.text
    assert 'data-tab="settings"' in index_res.text
    assert 'id="sidebar"' in index_res.text
    assert 'id="range-popover"' in index_res.text
    assert 'id="range-dropdown-btn"' in index_res.text
    assert 'id="settings-lang-group"' in index_res.text
    assert 'id="settings-theme-group"' in index_res.text
    assert 'id="settings-model-group"' in index_res.text
    assert 'id="eco-curve-mode-group"' in index_res.text
    assert 'id="eco-curve-points-list"' in index_res.text
    assert 'id="eco-curve-drag-tooltip"' in index_res.text
    assert 'id="table-settings-curves"' not in index_res.text
    assert 'id="energy-calendar-card"' in index_res.text
    assert 'id="energy-cal-mode-group"' in index_res.text
    assert 'id="energy-cal-month-select"' in index_res.text
    assert 'id="energy-cal-year-select"' in index_res.text
    assert 'id="chart-energy-calendar"' in index_res.text
    assert 'id="aux-live-strip"' in index_res.text
    assert 'id="aux-indoor-temp"' in index_res.text
    assert 'id="aux-heater-power"' in index_res.text
    assert 'id="toggle-indoor-temp"' in index_res.text
    assert 'id="energy-aux-row"' in index_res.text
    assert 'id="en-dhw-heater"' in index_res.text
    assert 'id="en-total-with-heater"' in index_res.text
    assert 'id="tz-pill"' not in index_res.text
    assert 'class="controls-bar"' not in index_res.text
    kpi_hydraulics = index_res.text.split('id="kpi-hydraulics"', 1)[1].split("</article>", 1)[0]
    assert 'id="kpi-setpoint-val"' in kpi_hydraulics
    kpi_power_section = index_res.text.split('id="kpi-power"', 1)[1].split("</article>", 1)[0]
    assert 'id="model-group"' in kpi_power_section
    assert "/static/vendor/echarts.min.js?v=5.6.0" in index_res.text

    vendor_res = client.get("/static/vendor/echarts.min.js")
    assert vendor_res.status_code == 200
    assert vendor_res.headers.get("cache-control") == "public, max-age=31536000, immutable"
    assert len(vendor_res.content) > 500_000

    app_js = client.get("/static/app.js")
    assert app_js.status_code == 200
    assert app_js.headers.get("cache-control") == "no-cache"

    modal_js = client.get("/static/modal.js")
    assert modal_js.status_code == 200
    assert modal_js.headers.get("cache-control") == "no-cache"
    assert "bindModal" in modal_js.text

    calibration_js = client.get("/static/calibration.js")
    assert calibration_js.status_code == 200
    assert calibration_js.headers.get("cache-control") == "no-cache"
    assert "createCalibrationController" in calibration_js.text

    settings_js = client.get("/static/settings.js")
    assert settings_js.status_code == 200
    assert settings_js.headers.get("cache-control") == "no-cache"
    assert "renderSettings" in settings_js.text
    assert "createSettingsController" in settings_js.text

    i18n_js = client.get("/static/i18n.js")
    assert i18n_js.status_code == 200
    assert i18n_js.headers.get("cache-control") == "no-cache"
    assert "sprsun_lang" in i18n_js.text
    assert len(i18n_js.content) > 1_000


def test_classify_operating_state_all_modes_and_nulls() -> None:
    assert classify_operating_state(50.0, 450.0, 100.0, 0) == "heating"
    assert classify_operating_state(50.0, 0.0, 100.0, 0) == "defrost"
    assert (
        classify_operating_state(50.0, 450.0, 100.0, 1 << FC02_D03_DEFROST_BIT) == "defrost"
    )
    assert classify_operating_state(0.0, 0.0, 100.0, 0) == "standby"
    assert classify_operating_state(0.0, 0.0, 0.0, 0) == "shutdown"
    assert classify_operating_state(None, None, None, None) == "shutdown"
    assert classify_operating_state(40.0, None, None, None) == "defrost"


def test_compute_dhw_trend_ols_and_gap_isolation() -> None:
    t0 = NOW_UTC - timedelta(minutes=60)
    assert compute_dhw_trend_c_per_h([]) is None
    assert compute_dhw_trend_c_per_h([(t0, 40.0, False)]) is None

    # < 15 min span returns None
    short = [
        (t0, 40.0, False),
        (t0 + timedelta(minutes=10), 41.0, False),
    ]
    assert compute_dhw_trend_c_per_h(short) is None

    # Positive warming slope (+2.0 °C/h) skipping None B8 reading
    warming = [
        (t0, 40.0, False),
        (t0 + timedelta(minutes=15), None, False),
        (t0 + timedelta(minutes=30), 41.0, False),
        (t0 + timedelta(minutes=60), 42.0, False),
    ]
    assert compute_dhw_trend_c_per_h(warming) == pytest.approx(2.0)

    # Negative cooling slope (-1.5 °C/h)
    cooling = [
        (t0, 43.0, False),
        (t0 + timedelta(minutes=20), 42.5, False),
        (t0 + timedelta(minutes=40), 42.0, False),
    ]
    assert compute_dhw_trend_c_per_h(cooling) == pytest.approx(-1.5)

    # gap_capped truncates pre-outage points (post-gap span < 15 min -> None)
    short_after_gap = [
        (t0, 40.0, False),
        (t0 + timedelta(minutes=50), 45.0, True),
        (t0 + timedelta(minutes=60), 45.5, False),
    ]
    assert compute_dhw_trend_c_per_h(short_after_gap) is None

    # gap_capped truncates pre-outage points (post-gap span >= 15 min -> post-gap slope only)
    long_after_gap = [
        (t0, 30.0, False),
        (t0 + timedelta(minutes=30), 45.0, True),
        (t0 + timedelta(minutes=45), 44.5, False),
        (t0 + timedelta(minutes=60), 44.0, False),
    ]
    assert compute_dhw_trend_c_per_h(long_after_gap) == pytest.approx(-2.0)


def test_metadata_emits_dec27_register_labels_from_live_yaml() -> None:
    live_yaml = Path(__file__).resolve().parent.parent / "config" / "registers.yaml"
    reg_map = load_register_map(live_yaml)
    client, _repo = _make_client(reg_map)

    res = client.get("/api/v1/metadata")
    assert res.status_code == 200
    data = res.json()

    reg_by_key = {r["key"]: r for r in data["registers"]}
    assert reg_by_key["drive_temp_candidate"]["name"] == "Discharge Superheat (FC03@208)"
    assert reg_by_key["drive_temp_candidate"]["unit"] == "K"

    bits_by_addr = {b["address"]: b for b in data["fc02_bits"]}
    assert "Power-ON" in bits_by_addr[0]["label"]
    assert "flow switch" not in bits_by_addr[0]["label"].lower()
    assert "Flow Switch NC" in bits_by_addr[1]["label"]
    assert bits_by_addr[178]["key"] == "di_status_178_pump_mirror_candidate"
    assert bits_by_addr[183]["key"] == "di_status_183_power_on_mirror_candidate"


def test_energy_temperature_profile_endpoint(
    fw2325_mock_register_map: RegisterMap,
) -> None:
    client, repo = _make_client(fw2325_mock_register_map)

    # Empty DB response returns empty lists cleanly
    empty_res = client.get("/api/v1/energy/temperature-profile?preset=24h")
    assert empty_res.status_code == 200
    empty_body = empty_res.json()
    assert empty_body["active_power"] == []
    assert empty_body["daily_signature"] == []
    assert empty_body["bucket_size"] == "15m"

    # Populated response with model=direct forwarding
    repo.energy_profile = EnergyTemperatureProfile(
        start=NOW_UTC - timedelta(hours=24),
        end=NOW_UTC,
        daily_start=NOW_UTC - timedelta(days=30),
        daily_end=NOW_UTC,
        tz="Europe/Warsaw",
        model="direct",
        bucket_size="15m",
        active_power=[
            ActivePowerBucketPoint(
                bucket_start=NOW_UTC - timedelta(minutes=30),
                clean_outdoor_temp_c=4.5,
                avg_inlet_temp_c=29.2,
                avg_comp_speed_rps=58.0,
                avg_total_kw=1.62,
                avg_comp_kw=1.41,
                sample_count=36,
            )
        ],
        daily_signature=[
            DailySignaturePoint(
                day_start=NOW_UTC - timedelta(days=1),
                coverage_pct=96.0,
                is_complete=True,
                clean_outdoor_temp_c=3.2,
                total_kwh=18.4,
                comp_kwh=15.1,
                comp_run_hours=11.5,
                defrost_count=2,
                defrost_minutes=12.0,
            )
        ],
    )
    res = client.get("/api/v1/energy/temperature-profile?preset=24h&model=direct&tz=Europe/Warsaw")
    assert res.status_code == 200
    body = res.json()
    assert body["model"] == "direct"
    assert repo.last_calls["energy_profile"][2] == "direct"
    assert len(body["active_power"]) == 1
    assert body["active_power"][0]["avg_total_kw"] == pytest.approx(1.62)
    assert len(body["daily_signature"]) == 1
    assert body["daily_signature"][0]["defrost_count"] == 2

    # Validation errors match /api/v1/energy
    assert (
        client.get("/api/v1/energy/temperature-profile?preset=24h&tz=Invalid/Zone").status_code
        == 422
    )
    assert (
        client.get(
            "/api/v1/energy/temperature-profile",
            params={"preset": "24h", "start": (NOW_UTC - timedelta(hours=6)).isoformat()},
        ).status_code
        == 422
    )


def test_weather_endpoint_and_metadata_extensions(
    fw2325_mock_register_map: RegisterMap,
) -> None:
    client, repo = _make_client(fw2325_mock_register_map)

    # Metadata exposes COP assumptions and weather config summary
    meta = client.get("/api/v1/metadata").json()
    assert meta["cop_estimation"] == {
        "is_estimated": True,
        "estimated_flow_lpm": 16.5,
        "glycol_heat_cap_wh_per_l_k": 1.07,
    }
    assert meta["weather"] == {
        "model": "icon_seamless",
        "location_configured": True,
        "poll_interval_s": 3600,
    }

    # Empty / missing table returns HTTP 200 with null current and empty lists
    empty_w = client.get("/api/v1/weather?preset=24h")
    assert empty_w.status_code == 200
    assert empty_w.json()["current"] is None
    assert empty_w.json()["history"] == []
    assert empty_w.json()["forecast"] == []

    # Populated weather with frost_risk and staleness check
    fresh_row = WeatherHourlyRow(
        ts=NOW_UTC,
        temperature_2m=1.5,
        relative_humidity_2m=92.0,
        dew_point_2m=0.3,
        shortwave_radiation=50.0,
        model="icon_seamless",
        fetched_at=NOW_UTC - timedelta(minutes=30),
    )
    future_row = WeatherHourlyRow(
        ts=NOW_UTC + timedelta(hours=1),
        temperature_2m=1.0,
        relative_humidity_2m=90.0,
        dew_point_2m=-0.4,
        model="icon_seamless",
        fetched_at=NOW_UTC - timedelta(minutes=30),
    )
    repo.weather_result = WeatherQueryResult(
        current=fresh_row,
        history=[fresh_row],
        forecast=[future_row],
    )
    res = client.get("/api/v1/weather?preset=24h&forecast_hours=24")
    assert res.status_code == 200
    body = res.json()
    assert body["current"]["frost_risk"] == "high"
    assert body["current"]["is_stale"] is False
    assert len(body["history"]) == 1
    assert len(body["forecast"]) == 1

    # Stale fetched_at flips is_stale=True
    stale_row = fresh_row.model_copy(update={"fetched_at": NOW_UTC - timedelta(hours=4)})
    repo.weather_result = WeatherQueryResult(current=stale_row, history=[], forecast=[])
    assert client.get("/api/v1/weather").json()["current"]["is_stale"] is True

    # Invalid forecast_hours -> 422
    assert client.get("/api/v1/weather?forecast_hours=0").status_code == 422
    assert client.get("/api/v1/weather?forecast_hours=169").status_code == 422


def test_live_cop_and_weather_across_states(
    fw2325_mock_register_map: RegisterMap,
) -> None:
    client, repo = _make_client(fw2325_mock_register_map)
    repo.current_weather = WeatherHourlyRow(
        ts=NOW_UTC,
        temperature_2m=2.0,
        relative_humidity_2m=88.0,
        dew_point_2m=0.2,
        model="icon_seamless",
        fetched_at=NOW_UTC - timedelta(minutes=15),
    )

    # Empty telemetry still returns weather, cop=None
    empty = client.get("/api/v1/live").json()
    assert empty["has_data"] is False
    assert empty["cop"] is None
    assert empty["weather"]["frost_risk"] == "high"
    assert empty["weather"]["is_stale"] is False

    # Clean active heating (B2=36.0 >= B8-0.5=34.5) populates COP + Carnot
    heating_row = _sample_row(NOW_UTC - timedelta(seconds=10)).model_copy(
        update={
            "hot_water_temp_c": 35.0,
            "discharge_gas_temp_c": 68.0,
            "evaporation_temp_c": -5.0,
            "candidates": {"unit_status_candidate": 1, "drive_temp_candidate": 30.0},
        }
    )
    repo.latest_telemetry = heating_row
    live_h = client.get("/api/v1/live?model=direct").json()
    assert live_h["cop"]["is_estimated"] is True
    assert live_h["cop"]["est_thermal_kw"] == pytest.approx(round(1.0593 * 5.0, 3))
    assert live_h["cop"]["est_cop_system"] is not None
    assert live_h["cop"]["cop_carnot"] == pytest.approx(7.24, abs=0.01)
    assert live_h["cop"]["carnot_efficiency_ratio"] is not None

    # Defrost gates all COP/Carnot numbers to None while keeping cop object populated
    repo.latest_telemetry = heating_row.model_copy(
        update={"raw_fc02_0_14_mask": (1 << 6) | (1 << 8) | (1 << FC02_D03_DEFROST_BIT)}
    )
    live_d = client.get("/api/v1/live").json()
    assert live_d["operating_state"] == "defrost"
    assert live_d["cop"]["is_estimated"] is True
    assert live_d["cop"]["est_thermal_kw"] is None
    assert live_d["cop"]["cop_carnot"] is None

    # DHW bleed (B2=36.0 < B8-0.5=37.5) gates hydraulic COP fields
    repo.latest_telemetry = heating_row.model_copy(update={"hot_water_temp_c": 38.0})
    live_b = client.get("/api/v1/live").json()
    assert live_b["cop"]["est_thermal_kw"] is None
    assert live_b["cop"]["est_cop_system"] is None
    assert live_b["cop"]["carnot_efficiency_ratio"] is None


def test_settings_endpoint_empty_legacy_full_and_float32_diff_enrichment() -> None:
    from sprsun_monitor.api.metadata import enrich_config_diff

    live_yaml = Path(__file__).resolve().parent.parent / "config" / "registers.yaml"
    reg_map = load_register_map(live_yaml)
    client, repo = _make_client(reg_map)

    # 1. Empty DB degrades cleanly
    empty_res = client.get("/api/v1/settings")
    assert empty_res.status_code == 200
    empty_body = empty_res.json()
    assert empty_body["has_snapshot"] is False
    assert empty_body["is_partial_legacy"] is False
    assert len(empty_body["missing_blocks"]) == 10
    assert len(empty_body["manual_hardware"]) == 5

    # 2. Legacy 3-block partial snapshot -> is_partial_legacy=True, missing curves/timers None
    legacy_coils = [False] * 60
    legacy_coils[40] = True
    legacy_hr = [0] * 51
    legacy_hr[0] = 9  # unconfirmed enum code -> enum_label must fall back to None
    legacy_hr[1] = 285  # 28.5 C
    legacy_hr[14] = (-150) & 0xFFFF  # -15.0 C
    repo.settings_data = SettingsSnapshotData(
        snapshot=ConfigSnapshotRow(
            ts=NOW_UTC - timedelta(minutes=10),
            fingerprint="legacy-fp",
            reason="startup",
            blocks={
                "raw_fc01_coils_0_59": legacy_coils,
                "raw_fc03_config_0_50": legacy_hr,
                "raw_fc03_fw_325_329": [1, 3, 2, 2325, 0],
            },
            diff={},
            poll_latency_ms=110.0,
        ),
        latest_telemetry_ts=NOW_UTC,
        outdoor_temp_c=1.2,
        inlet_temp_c=29.8,
        active_target_temp_c=30.2,
    )
    leg_res = client.get("/api/v1/settings")
    assert leg_res.status_code == 200
    leg = leg_res.json()
    assert leg["has_snapshot"] is True
    assert leg["is_partial_legacy"] is True
    assert leg["firmware_version"] == "2325 00"
    assert "raw_fc03_eco_curves_276_296" in leg["missing_blocks"]
    pm_by_key = {p["key"]: p for p in leg["groups"]["power_mode"]}
    assert pm_by_key["unit_power_on"]["value"] is True
    assert pm_by_key["work_mode"]["value"] == 9
    assert pm_by_key["work_mode"]["enum_label"] is None
    assert leg["groups"]["curves_setpoints"]["heat"][0]["x_c"] is None
    assert leg["groups"]["curves_setpoints"]["active_target_temp_c"] == pytest.approx(30.2)
    assert leg["groups"]["clock_schedule"]["timer1"][0]["on_time"] is None

    # 3. Full 10-block snapshot: float32 rounded 65.2, signed -9.6, RTC write_candidate=False
    schedules = [0] * 44
    schedules[0], schedules[1] = 6, 0  # TIMER1 Mon ON 06:00
    schedules[14], schedules[15] = 19, 30  # TIMER1 Mon OFF 19:30
    schedules[28] = 10  # tz1_cooling_temp = 1.0 C
    eco_main = [0] * 21
    eco_main[4] = (-96) & 0xFFFF  # eco_heat_x1_temp = -9.6 C
    eco_main[15] = 321  # eco_heat_y1_temp = 32.1 C
    full_blocks: dict[str, list[int] | list[bool]] = {
        "raw_fc01_coils_0_59": legacy_coils,
        "raw_fc01_antileg_109": [True],
        "raw_fc03_config_0_50": legacy_hr,
        "raw_fc03_rtc_182_187": [26, 12, 28, 20, 45, 1],
        "raw_fc03_schedules_218_261": schedules,
        "raw_fc03_eco_curves_276_296": eco_main,
        "raw_fc03_fw_325_329": [1, 3, 2, 2325, 0],
        "raw_fc03_eco_tail_336_338": [405, 299, 406],
        "raw_fc03_timer2_432_459": [0] * 28,
        "raw_fc03_antileg_471_476": [17026, 26214, 1, 8, 0, 11],
    }
    repo.settings_data = repo.settings_data.model_copy(
        update={
            "snapshot": ConfigSnapshotRow(
                ts=NOW_UTC,
                fingerprint="full-fp",
                reason="changed",
                blocks=full_blocks,
                diff={},
                poll_latency_ms=140.0,
            )
        }
    )
    full_res = client.get("/api/v1/settings")
    assert full_res.status_code == 200
    full = full_res.json()
    assert full["has_snapshot"] is True
    assert full["is_partial_legacy"] is False
    assert full["missing_blocks"] == []

    dh_by_key = {p["key"]: p for p in full["groups"]["defrost_heaters"]}
    assert dh_by_key["antilegionella_enable"]["value"] is True
    assert dh_by_key["antilegionella_temp_setpoint"]["value"] == 65.2
    assert dh_by_key["aux_heater_ext_temp_setpoint"]["value"] == pytest.approx(-15.0)
    assert full["groups"]["curves_setpoints"]["heat"][0]["x_c"] == pytest.approx(-9.6)
    assert full["groups"]["curves_setpoints"]["heat"][0]["y_c"] == pytest.approx(32.1)
    assert full["groups"]["curves_setpoints"]["heat"][3]["y_c"] == pytest.approx(29.9)
    target_param = next(
        p
        for p in full["groups"]["curves_setpoints"]["params"]
        if p["key"] == "active_target_temp_candidate"
    )
    assert target_param["verification_status"] == "ab_verified"
    assert target_param["control_mode"] == "readonly_status"
    assert target_param["write_candidate"] is False
    assert full["groups"]["clock_schedule"]["rtc"]["formatted"] == "2026-12-28 20:45"
    for rtc_param in full["groups"]["clock_schedule"]["rtc"]["params"]:
        assert rtc_param["control_mode"] == "readonly_status"
        assert rtc_param["write_candidate"] is False
    assert full["groups"]["clock_schedule"]["timer1"][0]["on_time"] == "06:00"
    assert full["groups"]["clock_schedule"]["timer1"][0]["off_time"] == "19:30"
    assert full["groups"]["clock_schedule"]["timer1"][0]["is_active"] is True
    assert full["groups"]["clock_schedule"]["timer1"][0]["on_hour_param"]["write_candidate"] is True
    assert full["groups"]["clock_schedule"]["timer1"][0]["on_min_param"]["write_candidate"] is True
    assert full["groups"]["clock_schedule"]["timer1"][1]["on_hour_param"]["key"] == (
        "timer1_tue_on_hour"
    )
    assert full["groups"]["clock_schedule"]["timer1"][1]["on_hour_param"]["write_candidate"] is True
    assert (
        full["groups"]["clock_schedule"]["timer1"][1]["on_hour_param"]["write_policy"]["enabled"]
        is True
    )
    assert (
        full["groups"]["clock_schedule"]["timer2"][1]["on_hour_param"]["write_candidate"] is False
    )
    pm_full = {p["key"]: p for p in full["groups"]["power_mode"]}
    assert set(pm_full["work_mode"]["enum_values"].keys()) == {"0", "1", "2", "3", "4"}
    ph_full = {p["key"]: p for p in full["groups"]["pump_hydraulics"]}
    assert set(ph_full["pump_work_mode"]["enum_values"].keys()) == {"0", "1", "2"}
    assert set(ph_full["fan_mode"]["enum_values"].keys()) == {"0", "1", "2", "3"}
    assert full["groups"]["clock_schedule"]["timezones"][0]["cooling_temp"]["value"] == (
        pytest.approx(1.0)
    )

    # 4. Multi-register float32 diff enrichment preserves key, word index, and verified=True
    enriched = enrich_config_diff(
        {"fc3:471": {"old": 17026, "new": 17027}, "fc3:472": {"old": 0, "new": 26214}},
        reg_map,
    )
    assert enriched[0].key == "antilegionella_temp_setpoint"
    assert enriched[0].verified is True
    assert "(word 1/2)" in enriched[0].name
    assert enriched[1].key == "antilegionella_temp_setpoint"
    assert "(word 2/2)" in enriched[1].name


def test_energy_calendar_endpoint_month_and_year_modes(
    fw2325_mock_register_map: RegisterMap,
) -> None:
    client, repo = _make_client(fw2325_mock_register_map)

    # Default month mode resolves current local year/month from NOW_UTC (2026-12)
    res_default = client.get("/api/v1/energy/calendar")
    assert res_default.status_code == 200
    assert repo.last_calls["energy_calendar"][:3] == ("month", 2026, 12)

    # Explicit November 2026 + model=direct
    res_month = client.get("/api/v1/energy/calendar?mode=month&year=2026&month=11&model=direct")
    assert res_month.status_code == 200
    assert repo.last_calls["energy_calendar"][:4] == ("month", 2026, 11, "direct")

    # Year mode drops month even if passed
    res_year = client.get("/api/v1/energy/calendar?mode=year&year=2026&month=11")
    assert res_year.status_code == 200
    assert repo.last_calls["energy_calendar"][:3] == ("year", 2026, None)
    assert len(res_year.json()["buckets"]) == 12

    # Invalid month -> 422
    assert client.get("/api/v1/energy/calendar?mode=month&year=2026&month=13").status_code == 422


def test_integrate_dhw_heater_samples_and_aux_endpoints(
    fw2325_mock_register_map: RegisterMap,
) -> None:
    from sprsun_monitor.energy.aux_energy import integrate_dhw_heater_samples
    from sprsun_monitor.storage.models import AuxDeviceReadingRow, AuxPollDiagnosticRow

    # 1. Pure trapezoidal integrator excludes < 50 W noise and handles gaps
    t0 = NOW_UTC - timedelta(minutes=30)
    assert integrate_dhw_heater_samples([]).dhw_heater_kwh is None

    samples = [
        (t0, 15.2, True),  # idle noise -> eff=0 W, heat=False
        (t0 + timedelta(minutes=1), 16.8, True),  # idle noise -> eff=0 W, heat=False
        (t0 + timedelta(minutes=2), 2000.0, True),  # rising edge -> 0.5*2000*60/3.6e6 kWh
        (t0 + timedelta(minutes=3), 2000.0, True),  # steady -> 2000*60/3.6e6 kWh
        (t0 + timedelta(minutes=4), 14.0, True),  # falling edge -> 0.5*2000*60/3.6e6 kWh
        (t0 + timedelta(minutes=12), 2000.0, True),  # > 300s gap -> new cycle, no bridge
    ]
    stats = integrate_dhw_heater_samples(samples)
    expected_kwh = round((2000.0 * 120.0) / 3_600_000.0, 4)
    assert stats.dhw_heater_kwh == pytest.approx(expected_kwh)
    assert stats.dhw_heater_active_hours == pytest.approx(round(120.0 / 3600.0, 3))
    assert stats.dhw_heater_cycles == 2
    assert stats.dhw_heater_peak_w == pytest.approx(2000.0)
    assert stats.sample_count == 6

    # 2. FastAPI /api/v1/aux/live, /api/v1/aux/history, and /api/v1/energy extensions
    aux_cfg = AuxConfig(_env_file=None)  # type: ignore[call-arg]
    aux_devices = load_aux_devices(
        Path(__file__).resolve().parents[1] / "config" / "aux_devices.yaml"
    )
    fake = FakeReadRepository()
    app = create_app(
        repo=fake,
        reg_map=fw2325_mock_register_map,
        api_cfg=ApiConfig(_env_file=None),  # type: ignore[call-arg]
        weather_cfg=WeatherConfig(_env_file=None),  # type: ignore[call-arg]
        aux_cfg=aux_cfg,
        aux_devices=aux_devices,
        now_fn=lambda: NOW_UTC,
    )
    client = TestClient(app)

    # Empty/pre-004 state degrades cleanly
    empty_live = client.get("/api/v1/aux/live")
    assert empty_live.status_code == 200
    assert empty_live.json()["has_data"] is False
    assert len(empty_live.json()["devices"]) == 2
    assert all(d["has_data"] is False and d["stale"] is True for d in empty_live.json()["devices"])

    en_before = client.get("/api/v1/energy?preset=24h").json()
    assert en_before["dhw_heater_kwh"] is None
    assert en_before["total_electric_with_heater_kwh"] is None
    hp_total_before = en_before["totals"]["total_kwh_vi"]

    # Populated aux live, history, and energy
    fake.aux_live = {
        "indoor_thermostat": AuxDeviceLiveState(
            device_key="indoor_thermostat",
            latest_reading=AuxDeviceReadingRow(
                ts=NOW_UTC - timedelta(seconds=30),
                device_key="indoor_thermostat",
                role="indoor_thermostat",
                temp_c=22.5,
                setpoint_c=22.0,
                switch_on=True,
                is_heating=True,
            ),
            last_diagnostic=AuxPollDiagnosticRow(
                ts=NOW_UTC - timedelta(seconds=30),
                device_key="indoor_thermostat",
                ok=True,
                latency_ms=19.0,
            ),
        ),
        "dhw_heater_plug": AuxDeviceLiveState(
            device_key="dhw_heater_plug",
            latest_reading=AuxDeviceReadingRow(
                ts=NOW_UTC - timedelta(seconds=400),
                device_key="dhw_heater_plug",
                role="dhw_heater_plug",
                power_w=1985.0,
                voltage_v=231.5,
                current_ma=8700.0,
                switch_on=True,
                is_heating=True,
            ),
        ),
    }
    live_res = client.get("/api/v1/aux/live")
    assert live_res.status_code == 200
    live_data = live_res.json()
    assert live_data["has_data"] is True
    by_key = {d["device_key"]: d for d in live_data["devices"]}
    assert by_key["indoor_thermostat"]["temp_c"] == pytest.approx(22.5)
    assert by_key["indoor_thermostat"]["stale"] is False
    assert by_key["dhw_heater_plug"]["power_w"] == pytest.approx(1985.0)
    assert by_key["dhw_heater_plug"]["stale"] is True

    fake.aux_history = [
        AuxHistoryBucketRow(
            ts=NOW_UTC - timedelta(minutes=15),
            device_key="indoor_thermostat",
            role="indoor_thermostat",
            indoor_temp_c=22.5,
            setpoint_c=22.0,
            sample_count=5,
        )
    ]
    hist_res = client.get(
        "/api/v1/aux/history",
        params={
            "from": (NOW_UTC - timedelta(hours=6)).isoformat(),
            "to": NOW_UTC.isoformat(),
            "role": "indoor_thermostat",
            "bucket_minutes": 15,
        },
    )
    assert hist_res.status_code == 200
    assert hist_res.json()["points"][0]["indoor_temp_c"] == pytest.approx(22.5)
    assert fake.last_calls["aux_history"][2:] == (None, "indoor_thermostat", 15)

    fake.dhw_heater_energy = stats
    en_after = client.get("/api/v1/energy?preset=24h").json()
    # Heat pump totals remain strictly identical
    assert en_after["totals"]["total_kwh_vi"] == pytest.approx(hp_total_before)
    assert en_after["dhw_heater_kwh"] == pytest.approx(expected_kwh)
    assert en_after["dhw_heater_cycles"] == 2
    assert en_after["total_electric_with_heater_kwh"] == pytest.approx(
        round(hp_total_before + expected_kwh, 4)
    )
