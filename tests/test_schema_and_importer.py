"""Tests for canonical `registers.yaml` validation and community CSV importer."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from sprsun_monitor.config import (
    DEFAULT_FOULING_BANDS_KW,
    ApiConfig,
    CliConfig,
    ControlConfig,
    DatabaseConfig,
    FoulingBand,
    PollerConfig,
    WeatherConfig,
    validate_iana_timezone,
)
from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.registers.importer import import_csv_to_register_map
from sprsun_monitor.registers.loader import load_register_map, save_register_map
from sprsun_monitor.registers.schema import (
    DataType,
    PollTier,
    RawBlockDef,
    RegisterDef,
    RegisterMap,
    WritePolicy,
)

_STARTER_MAP = Path(__file__).resolve().parent.parent / "config" / "registers.yaml"


def test_registers_yaml_validates_verified_fw2325_and_candidates() -> None:
    reg_map = load_register_map(_STARTER_MAP)
    assert reg_map.schema_version == 1
    assert reg_map.device.firmware == "2325"

    verified = [r for r in reg_map.registers if r.verified]
    unverified = [r for r in reg_map.registers if not r.verified]
    assert len(verified) == 98
    assert len(unverified) == 77

    # C101 controller RTC buffer (FC03 182..187) stays slow; hour/minute are A/B-verified.
    for rtc_key in ("rtc_year", "rtc_month", "rtc_day", "rtc_weekday"):
        rtc_reg = reg_map.by_key(rtc_key)
        assert rtc_reg is not None
        assert rtc_reg.verified is False
        assert rtc_reg.poll_tier == PollTier.SLOW
    for rtc_key in ("rtc_hour", "rtc_minute"):
        rtc_reg = reg_map.by_key(rtc_key)
        assert rtc_reg is not None
        assert rtc_reg.verified is True
        assert rtc_reg.poll_tier == PollTier.SLOW

    # Promoted registers must be in fast tier; no active FW 2325 registers remain in medium.
    for fast_key in (
        "outdoor_temp",
        "hot_water_temp",
        "drive_temp_candidate",
        "active_target_temp_candidate",
    ):
        fast_reg = reg_map.by_key(fast_key)
        assert fast_reg is not None
        assert fast_reg.poll_tier == PollTier.FAST
    assert reg_map.registers_for_tier(PollTier.MEDIUM) == []

    # FC03@488 active calculated setpoint is verified read-only (never writable).
    target_reg = reg_map.by_key("active_target_temp_candidate")
    assert target_reg is not None
    assert target_reg.verified is True
    assert target_reg.poll_tier == PollTier.FAST
    assert target_reg.write_policy is None
    assert target_reg.is_writable is False

    # Raw capture blocks: 2 fast, 10 slow.
    assert len(reg_map.raw_blocks) == 12
    assert [b.key for b in reg_map.raw_blocks_for_tier(PollTier.FAST)] == [
        "raw_fc02_io_0_14",
        "raw_fc02_status_178_186",
    ]
    assert [b.key for b in reg_map.raw_blocks_for_tier(PollTier.SLOW)] == [
        "raw_fc03_config_0_50",
        "raw_fc03_fw_325_329",
        "raw_fc01_coils_0_59",
        "raw_fc01_antileg_109",
        "raw_fc03_rtc_182_187",
        "raw_fc03_schedules_218_261",
        "raw_fc03_eco_curves_276_296",
        "raw_fc03_eco_tail_336_338",
        "raw_fc03_timer2_432_459",
        "raw_fc03_antileg_471_476",
    ]

    # Ensure key verified telemetry and metadata entries exist with expected scales.
    assert reg_map.by_key("inlet_temp") is not None
    assert reg_map.by_key("evaporation_temp") is not None
    assert reg_map.by_key("suction_superheat") is not None
    assert reg_map.by_key("fw_version") is not None
    assert reg_map.by_key("motor_power_kw") is not None
    assert reg_map.by_key("motor_current_a") is not None
    do2 = reg_map.by_key("do2_fan_low_speed")
    do6 = reg_map.by_key("do6_crank_heater")
    assert do2 is not None and do2.verified is True
    assert do6 is not None and do6.verified is True
    assert reg_map.by_key("di1_flow_switch_candidate") is not None
    di1 = reg_map.by_key("di1_flow_switch_candidate")
    assert di1 is not None and "flow switch" not in di1.name.lower()
    drive_cand = reg_map.by_key("drive_temp_candidate")
    assert drive_cand is not None and drive_cand.unit == "K"
    assert reg_map.by_key("do7_three_way_valve_candidate") is not None
    assert reg_map.by_key("di_status_179_run_candidate") is not None
    for mirror_key in (
        "di_status_178_pump_mirror_candidate",
        "di_status_183_power_on_mirror_candidate",
    ):
        mirror_reg = reg_map.by_key(mirror_key)
        assert mirror_reg is not None
        assert mirror_reg.poll_tier == PollTier.FAST
        assert mirror_reg.verified is False
        assert mirror_reg.data_type == DataType.BOOL
        assert mirror_reg.name.strip() != ""

    # Ensure Phase 4a config coils, setpoints, schedules, curves, and AntiLeg map cleanly.
    for verified_cfg_key, expected_fc, expected_addr in (
        ("chassis_crank_heater_enable", FunctionCode.COILS, 1),
        ("auto_start_enable", FunctionCode.COILS, 2),
        ("timezone_onoff_enable", FunctionCode.COILS, 38),
        ("timezone_setpoint_enable", FunctionCode.COILS, 39),
        ("unit_power_on", FunctionCode.COILS, 40),
        ("pump_auto_enable", FunctionCode.COILS, 47),
        ("amb_temp_switch_enable", FunctionCode.COILS, 52),
        ("antilegionella_enable", FunctionCode.COILS, 109),
        ("work_mode", FunctionCode.HOLDING_REGISTERS, 0),
        ("heating_setpoint", FunctionCode.HOLDING_REGISTERS, 1),
        ("cool_heat_temp_diff", FunctionCode.HOLDING_REGISTERS, 6),
        ("cool_heat_stop_temp_diff", FunctionCode.HOLDING_REGISTERS, 7),
        ("pid_kp", FunctionCode.HOLDING_REGISTERS, 8),
        ("pid_integral_s", FunctionCode.HOLDING_REGISTERS, 9),
        ("pid_differential_s", FunctionCode.HOLDING_REGISTERS, 10),
        ("pump_work_mode", FunctionCode.HOLDING_REGISTERS, 11),
        ("fan_mode", FunctionCode.HOLDING_REGISTERS, 12),
        ("pump_delta_temp_setpoint", FunctionCode.HOLDING_REGISTERS, 15),
        ("timer1_mon_on_hour", FunctionCode.HOLDING_REGISTERS, 218),
        ("timer1_mon_on_min", FunctionCode.HOLDING_REGISTERS, 219),
        ("timer1_tue_on_hour", FunctionCode.HOLDING_REGISTERS, 220),
        ("timer1_sun_on_hour", FunctionCode.HOLDING_REGISTERS, 230),
        ("timer1_sun_on_min", FunctionCode.HOLDING_REGISTERS, 231),
        ("timer1_mon_off_hour", FunctionCode.HOLDING_REGISTERS, 232),
        ("timer1_sun_off_min", FunctionCode.HOLDING_REGISTERS, 245),
        ("tz1_cooling_temp", FunctionCode.HOLDING_REGISTERS, 246),
        ("tz2_tank_temp", FunctionCode.HOLDING_REGISTERS, 253),
        ("eco_heat_x1_temp", FunctionCode.HOLDING_REGISTERS, 280),
        ("eco_heat_x4_temp", FunctionCode.HOLDING_REGISTERS, 283),
        ("eco_heat_y1_temp", FunctionCode.HOLDING_REGISTERS, 291),
        ("eco_heat_y3_temp", FunctionCode.HOLDING_REGISTERS, 293),
        ("eco_heat_y4_temp", FunctionCode.HOLDING_REGISTERS, 337),
        ("eco_hot_water_y4_temp", FunctionCode.HOLDING_REGISTERS, 338),
        ("timer2_mon_on_hour", FunctionCode.HOLDING_REGISTERS, 432),
        ("timer2_fri_on_hour", FunctionCode.HOLDING_REGISTERS, 440),
        ("timer2_mon_off_hour", FunctionCode.HOLDING_REGISTERS, 446),
        ("antilegionella_temp_setpoint", FunctionCode.HOLDING_REGISTERS, 471),
    ):
        cfg_reg = reg_map.by_key(verified_cfg_key)
        assert cfg_reg is not None
        assert cfg_reg.fc == expected_fc
        assert cfg_reg.address == expected_addr
        assert cfg_reg.poll_tier == PollTier.SLOW
        assert cfg_reg.verified is True

    antileg_temp = reg_map.by_key("antilegionella_temp_setpoint")
    assert antileg_temp is not None
    assert antileg_temp.data_type == DataType.FLOAT32
    assert antileg_temp.register_count == 2

    for matched_cfg_key, expected_addr in (
        ("cooling_setpoint", 2),
        ("hot_water_setpoint", 3),
        ("amb_temp_switch_setpoint", 28),
        ("amb_temp_switch_diff", 29),
        ("eco_cool_y1_temp", 336),
    ):
        cfg_reg = reg_map.by_key(matched_cfg_key)
        assert cfg_reg is not None
        assert cfg_reg.fc == FunctionCode.HOLDING_REGISTERS
        assert cfg_reg.address == expected_addr
        assert cfg_reg.poll_tier == PollTier.SLOW
        assert cfg_reg.verified is False

    # Ensure previously removed mismatched community seed keys remain absent.
    mismatched_keys = {
        "ac_constant_temp_diff",
        "wt_constant_temp_diff",
        "wt_temp_calibration_f44",
        "inlet_temp_calibration_f45",
        "outlet_temp_calibration_f46",
        "wt_temp_offset_setpoint_f49",
    }
    present_keys = {r.key for r in reg_map.registers}
    assert not (present_keys & mismatched_keys)


def test_schema_rejects_duplicate_keys_and_32bit_overlap() -> None:
    with pytest.raises(ValidationError, match="Duplicate register key"):
        RegisterMap(
            registers=[
                RegisterDef(key="a", name="A", fc=3, address=0, data_type=DataType.UINT16),
                RegisterDef(key="a", name="B", fc=3, address=1, data_type=DataType.UINT16),
            ]
        )

    with pytest.raises(ValidationError, match="Address overlap"):
        RegisterMap(
            registers=[
                RegisterDef(
                    key="energy", name="Energy", fc=3, address=46, data_type=DataType.UINT32
                ),
                RegisterDef(key="clash", name="Clash", fc=3, address=47, data_type=DataType.UINT16),
            ]
        )


def test_schema_rejects_invalid_fc_and_bool_combinations() -> None:
    with pytest.raises(ValidationError, match="must use data_type 'bool'"):
        RegisterDef(key="bad_coil", name="Bad", fc=1, address=0, data_type=DataType.UINT16)

    with pytest.raises(ValidationError, match="cannot use data_type 'bool'"):
        RegisterDef(key="bad_hr", name="Bad", fc=3, address=0, data_type=DataType.BOOL)


def test_import_csv_semicolon_offset_and_preserves_verified(tmp_path: Path) -> None:
    csv_file = tmp_path / "sprsun_ref.csv"
    csv_file.write_text(
        "Address;Type;Name;Data_Type;Scale;Unit;Notes\n"
        "1;holding;Supply Water Temp;int16;0.1;°C;Outlet\n"
        "2;holding;Outdoor Temp;;0.1;°C;Ambient\n"
        "3;coil;Defrost Active;bool;1;;Flag\n"
        "4;holding;Motor Power;uint16;1;W;Inverter\n",
        encoding="utf-8",
    )

    existing = RegisterMap(
        registers=[
            RegisterDef(
                key="supply_verified",
                name="Supply Water Temp (Verified)",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=0,
                data_type=DataType.INT16,
                scale=0.1,
                unit="°C",
                verified=True,
                source="live-panel",
            )
        ]
    )

    report = import_csv_to_register_map(
        csv_file,
        source="remcovn/ha-sprsun-modbus",
        address_offset=-1,
        existing=existing,
    )
    assert report.preserved_verified_count == 1
    assert report.imported_count == 3
    assert len(report.skipped_rows) == 1  # row at doc addr 1 -> 0 overlaps verified entry

    verified = report.register_map.by_key("supply_verified")
    assert verified is not None and verified.verified is True

    outdoor = report.register_map.by_fc_address(FunctionCode.HOLDING_REGISTERS, 1)
    assert outdoor is not None
    assert outdoor.data_type == DataType.INT16  # inferred from temperature
    assert outdoor.doc_address == 2
    assert outdoor.verified is False

    out_yaml = tmp_path / "out.yaml"
    save_register_map(report.register_map, out_yaml)
    reloaded = load_register_map(out_yaml)
    assert len(reloaded.registers) == 4
    assert "raw_blocks:" not in out_yaml.read_text(encoding="utf-8")


def test_raw_block_def_validation() -> None:
    block = RawBlockDef(
        key="test_block",
        fc="fc02",  # type: ignore[arg-type]
        start=0,
        count=15,
        poll_tier=PollTier.FAST,
    )
    assert block.fc == FunctionCode.DISCRETE_INPUTS

    with pytest.raises(ValidationError, match="not a valid FunctionCode"):
        RawBlockDef(key="bad_fc", fc=6, start=0, count=1, poll_tier=PollTier.FAST)  # type: ignore[arg-type]

    with pytest.raises(ValidationError, match="Unsupported or non-read-only"):
        RawBlockDef(key="bad_fc_str", fc="fc06", start=0, count=1, poll_tier=PollTier.FAST)  # type: ignore[arg-type]

    with pytest.raises(ValidationError):
        RawBlockDef(
            key="bad_tier",
            fc=3,
            start=0,
            count=1,
            poll_tier=PollTier.MEDIUM,  # type: ignore[arg-type]
        )

    with pytest.raises(ValidationError, match="lowercase snake_case"):
        RawBlockDef(key="BadKey", fc=3, start=0, count=1, poll_tier=PollTier.FAST)

    with pytest.raises(ValidationError, match="exceeds protocol limit 125"):
        RawBlockDef(key="too_big_hr", fc=3, start=0, count=126, poll_tier=PollTier.SLOW)

    with pytest.raises(ValidationError, match="exceeds protocol limit 2000"):
        RawBlockDef(key="too_big_coil", fc=1, start=0, count=2001, poll_tier=PollTier.SLOW)

    with pytest.raises(ValidationError, match="exceeds Modbus address space"):
        RawBlockDef(key="overflow", fc=3, start=65530, count=10, poll_tier=PollTier.SLOW)

    with pytest.raises(ValidationError, match="Duplicate raw block key"):
        RegisterMap(
            raw_blocks=[
                RawBlockDef(key="dup", fc=2, start=0, count=5, poll_tier=PollTier.FAST),
                RawBlockDef(key="dup", fc=3, start=0, count=5, poll_tier=PollTier.SLOW),
            ]
        )


def test_raw_blocks_roundtrip_and_import_csv_preservation(tmp_path: Path) -> None:
    block = RawBlockDef(
        key="raw_fc02_io",
        fc=FunctionCode.DISCRETE_INPUTS,
        start=0,
        count=15,
        poll_tier=PollTier.FAST,
        purpose="IO bitmask",
    )
    existing = RegisterMap(
        registers=[
            RegisterDef(
                key="inlet_temp",
                name="Inlet",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=188,
                data_type=DataType.INT16,
                scale=0.1,
                verified=True,
            )
        ],
        raw_blocks=[block],
    )

    out_yaml = tmp_path / "with_blocks.yaml"
    save_register_map(existing, out_yaml)
    raw_text = out_yaml.read_text(encoding="utf-8")
    assert "raw_blocks:" in raw_text
    assert "fc: 2" in raw_text

    reloaded = load_register_map(out_yaml)
    assert reloaded.raw_blocks == [block]

    csv_file = tmp_path / "cand.csv"
    csv_file.write_text("address,fc,name\n190,3,Outdoor Temp\n", encoding="utf-8")
    report = import_csv_to_register_map(csv_file, existing=existing)
    assert report.register_map.raw_blocks == [block]


def test_database_and_poller_config(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "SPRSUN_DB_URL",
        "SPRSUN_DB_HOST",
        "SPRSUN_DB_PORT",
        "SPRSUN_DB_NAME",
        "SPRSUN_DB_USER",
        "SPRSUN_DB_PASSWORD",
        "SPRSUN_POLL_HEARTBEAT_PATH",
    ):
        monkeypatch.delenv(var, raising=False)

    explicit = DatabaseConfig(_env_file=None, url="  postgresql://u:p@db:5432/custom  ")  # type: ignore[call-arg]
    assert explicit.build_dsn() == "postgresql://u:p@db:5432/custom"

    blank_url = DatabaseConfig(
        _env_file=None,  # type: ignore[call-arg]
        url="   ",
        host="timescaledb",
        port=5432,
        name="my db",
        user="user@name",
        password="p:w/d?s#1",
    )
    assert blank_url.build_dsn() == "postgresql://user%40name:p%3Aw%2Fd%3Fs%231@timescaledb:5432/my+db"

    poller_cfg = PollerConfig(_env_file=None, heartbeat_path="   ")  # type: ignore[call-arg]
    assert poller_cfg.fast_interval_s == 25.0
    assert poller_cfg.slow_interval_s == 900.0
    assert poller_cfg.slow_audit_interval_s == 86400.0
    assert poller_cfg.max_gap_s == 300.0
    assert poller_cfg.backoff_ms == 300
    assert poller_cfg.require_all_fast_batches is True
    assert poller_cfg.buffer_max_cycles == 120
    assert poller_cfg.heartbeat_path is None


def test_api_config_fouling_band_and_timezone_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "SPRSUN_API_HOST",
        "SPRSUN_API_PORT",
        "SPRSUN_API_DISPLAY_TIMEZONE",
        "SPRSUN_API_STATEMENT_TIMEOUT_MS",
        "SPRSUN_API_REGISTERS_PATH",
        "SPRSUN_REGISTERS_PATH",
    ):
        monkeypatch.delenv(var, raising=False)

    assert validate_iana_timezone(" Europe/Warsaw ") == "Europe/Warsaw"
    assert validate_iana_timezone("UTC") == "UTC"
    with pytest.raises(ValueError, match="Invalid IANA timezone"):
        validate_iana_timezone("Mars/Olympus_Mons")
    with pytest.raises(ValueError, match="non-empty"):
        validate_iana_timezone("   ")

    with pytest.raises(ValidationError, match="requires low_kw"):
        FoulingBand(id="bad", label="bad", low_kw=1.5, high_kw=1.5)

    cfg = ApiConfig(_env_file=None)  # type: ignore[call-arg]
    assert cfg.host == "0.0.0.0"
    assert cfg.port == 8080
    assert cfg.display_timezone == "Europe/Warsaw"
    assert cfg.statement_timeout_ms == 15000
    assert cfg.registers_path == Path("config/registers.yaml")
    assert cfg.pool_min_size == 1
    assert cfg.pool_max_size == 6
    assert cfg.pool_timeout_s == 2.5
    assert cfg.stale_threshold_s == 90.0
    assert cfg.fouling_min_samples == 10
    assert cfg.fouling_bands_kw == list(DEFAULT_FOULING_BANDS_KW)

    monkeypatch.setenv("SPRSUN_REGISTERS_PATH", "custom/shared.yaml")
    cfg_shared = ApiConfig(_env_file=None)  # type: ignore[call-arg]
    assert cfg_shared.registers_path == Path("custom/shared.yaml")

    monkeypatch.setenv("SPRSUN_API_REGISTERS_PATH", "custom/api.yaml")
    cfg_override = ApiConfig(_env_file=None)  # type: ignore[call-arg]
    assert cfg_override.registers_path == Path("custom/api.yaml")

    cfg_kwarg = ApiConfig(_env_file=None, registers_path=Path("direct/kw.yaml"))  # type: ignore[call-arg]
    assert cfg_kwarg.registers_path == Path("direct/kw.yaml")

    with pytest.raises(ValidationError, match="Invalid IANA timezone"):
        ApiConfig(_env_file=None, display_timezone="Invalid/Zone")  # type: ignore[call-arg]

    assert cfg.estimated_flow_lpm == 16.5
    assert cfg.glycol_heat_cap_wh_per_l_k == 1.07
    with pytest.raises(ValidationError):
        ApiConfig(_env_file=None, estimated_flow_lpm=0.0)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        ApiConfig(_env_file=None, glycol_heat_cap_wh_per_l_k=0.4)  # type: ignore[call-arg]


def test_weather_config_defaults_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "SPRSUN_WEATHER_LATITUDE",
        "SPRSUN_WEATHER_LONGITUDE",
        "SPRSUN_WEATHER_MODEL",
        "SPRSUN_WEATHER_POLL_INTERVAL_S",
        "SPRSUN_WEATHER_PAST_DAYS",
        "SPRSUN_WEATHER_FORECAST_DAYS",
        "SPRSUN_WEATHER_REQUEST_TIMEOUT_S",
        "SPRSUN_WEATHER_STALE_THRESHOLD_S",
        "SPRSUN_WEATHER_HEARTBEAT_PATH",
    ):
        monkeypatch.delenv(var, raising=False)

    cfg = WeatherConfig(_env_file=None, heartbeat_path="   ")  # type: ignore[call-arg]
    assert cfg.latitude == pytest.approx(51.27)
    assert cfg.longitude == pytest.approx(16.72)
    assert cfg.model == "icon_seamless"
    assert cfg.poll_interval_s == 3600
    assert cfg.past_days == 7
    assert cfg.forecast_days == 3
    assert cfg.request_timeout_s == pytest.approx(15.0)
    assert cfg.stale_threshold_s == pytest.approx(10800.0)
    assert cfg.heartbeat_path is None

    with pytest.raises(ValidationError, match="stale_threshold_s"):
        WeatherConfig(
            _env_file=None,  # type: ignore[call-arg]
            poll_interval_s=3600,
            stale_threshold_s=1800.0,
        )

    with pytest.raises(ValidationError):
        WeatherConfig(_env_file=None, forecast_days=8)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        WeatherConfig(_env_file=None, forecast_days=0)  # type: ignore[call-arg]


def test_control_config_cli_config_and_live_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "SPRSUN_CONTROL_ENABLED",
        "SPRSUN_CONTROL_MAX_WRITES_PER_HOUR",
        "SPRSUN_CONTROL_POST_WRITE_SETTLE_MS",
        "SPRSUN_API_URL",
    ):
        monkeypatch.delenv(var, raising=False)

    ctrl = ControlConfig(_env_file=None)  # type: ignore[call-arg]
    assert set(ControlConfig.model_fields.keys()) == {
        "enabled",
        "max_writes_per_hour",
        "post_write_settle_ms",
    }
    assert ctrl.enabled is False
    assert ctrl.max_writes_per_hour == 30
    assert ctrl.post_write_settle_ms == 250

    with pytest.raises(ValidationError):
        ControlConfig(_env_file=None, max_writes_per_hour=0)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        ControlConfig(_env_file=None, max_writes_per_hour=501)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        ControlConfig(_env_file=None, post_write_settle_ms=5001)  # type: ignore[call-arg]

    cli_cfg = CliConfig(_env_file=None)  # type: ignore[call-arg]
    assert cli_cfg.api_url == "http://127.0.0.1:8080"

    reg_map = load_register_map(_STARTER_MAP)
    writable = reg_map.writable_registers()
    expected_keys = {
        "chassis_crank_heater_enable",
        "auto_start_enable",
        "timezone_onoff_enable",
        "timezone_setpoint_enable",
        "unit_power_on",
        "pump_auto_enable",
        "amb_temp_switch_enable",
        "antilegionella_enable",
        "work_mode",
        "heating_setpoint",
        "cool_heat_temp_diff",
        "cool_heat_stop_temp_diff",
        "pid_kp",
        "pid_integral_s",
        "pid_differential_s",
        "pump_work_mode",
        "fan_mode",
        "pump_delta_temp_setpoint",
        "eco_heat_x1_temp",
        "eco_heat_x2_temp",
        "eco_heat_x3_temp",
        "eco_heat_x4_temp",
        "eco_heat_y1_temp",
        "eco_heat_y2_temp",
        "eco_heat_y3_temp",
        "eco_heat_y4_temp",
        "eco_hot_water_y4_temp",
        *(
            f"timer1_{day}_{edge}_{unit}"
            for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
            for edge in ("on", "off")
            for unit in ("hour", "min")
        ),
        "timer2_mon_on_hour",
        "timer2_fri_on_hour",
        "timer2_mon_off_hour",
        "tz1_cooling_temp",
        "tz1_heating_temp",
        "tz1_tank_temp",
        "tz2_cooling_temp",
        "tz2_heating_temp",
        "tz2_tank_temp",
    }
    assert len(writable) == 64
    assert {r.key for r in writable} == expected_keys
    for excluded in (
        "antilegionella_temp_setpoint",
        "rtc_hour",
        "rtc_minute",
        "fw_version",
        "cooling_setpoint",
        "amb_temp_switch_setpoint",
    ):
        r = reg_map.by_key(excluded)
        assert r is not None and not r.is_writable


def test_write_policy_validation_rejects_unsafe_configs() -> None:
    # Unverified
    with pytest.raises(ValidationError, match="verified=True"):
        RegisterDef(
            key="unver",
            name="Unver",
            fc=1,
            address=1,
            data_type=DataType.BOOL,
            poll_tier=PollTier.SLOW,
            verified=False,
            write_policy=WritePolicy(enabled=True),
        )
    # Fast tier
    with pytest.raises(ValidationError, match="poll_tier='slow'"):
        RegisterDef(
            key="fast_reg",
            name="Fast",
            fc=1,
            address=1,
            data_type=DataType.BOOL,
            poll_tier=PollTier.FAST,
            verified=True,
            write_policy=WritePolicy(enabled=True),
        )
    # FC02
    with pytest.raises(ValidationError, match="FC01 or FC03"):
        RegisterDef(
            key="di_reg",
            name="DI",
            fc=2,
            address=1,
            data_type=DataType.BOOL,
            poll_tier=PollTier.SLOW,
            verified=True,
            write_policy=WritePolicy(enabled=True),
        )
    # Multi-register float32
    with pytest.raises(ValidationError, match="1 register"):
        RegisterDef(
            key="f32_reg",
            name="F32",
            fc=3,
            address=471,
            data_type=DataType.FLOAT32,
            poll_tier=PollTier.SLOW,
            verified=True,
            write_policy=WritePolicy(enabled=True, min_value=0.0, max_value=10.0, step=1.0),
        )
    # Protected group / address
    with pytest.raises(ValidationError, match="protected group"):
        RegisterDef(
            key="rtc_bad",
            name="RTC",
            fc=3,
            address=10,
            data_type=DataType.UINT16,
            group="rtc",
            poll_tier=PollTier.SLOW,
            verified=True,
            write_policy=WritePolicy(enabled=True, min_value=0, max_value=23, step=1),
        )
    with pytest.raises(ValidationError, match="protected address"):
        RegisterDef(
            key="fw_addr",
            name="FW",
            fc=3,
            address=328,
            data_type=DataType.UINT16,
            group="other",
            poll_tier=PollTier.SLOW,
            verified=True,
            write_policy=WritePolicy(enabled=True, min_value=0, max_value=10, step=1),
        )
    # Non-positive scale & off-grid step
    with pytest.raises(ValidationError, match="scale > 0"):
        RegisterDef(
            key="bad_scale",
            name="BadScale",
            fc=3,
            address=10,
            data_type=DataType.INT16,
            scale=0.0,
            poll_tier=PollTier.SLOW,
            verified=True,
            write_policy=WritePolicy(enabled=True, min_value=0, max_value=10, step=1),
        )
    with pytest.raises(ValidationError, match="integer register grid"):
        RegisterDef(
            key="off_grid",
            name="OffGrid",
            fc=3,
            address=10,
            data_type=DataType.INT16,
            scale=0.1,
            poll_tier=PollTier.SLOW,
            verified=True,
            write_policy=WritePolicy(enabled=True, min_value=10.05, max_value=20.0, step=0.1),
        )
    # Enum outside enum_values
    with pytest.raises(ValidationError, match="missing from enum_values"):
        RegisterDef(
            key="bad_enum",
            name="BadEnum",
            fc=3,
            address=5,
            data_type=DataType.ENUM,
            enum_values={0: "Off"},
            poll_tier=PollTier.SLOW,
            verified=True,
            write_policy=WritePolicy(enabled=True, allowed_values=[0, 1]),
        )
    # Bitmask
    with pytest.raises(ValidationError, match="cannot be writable"):
        RegisterDef(
            key="bad_mask",
            name="BadMask",
            fc=3,
            address=5,
            data_type=DataType.BITMASK,
            poll_tier=PollTier.SLOW,
            verified=True,
            write_policy=WritePolicy(enabled=True),
        )
    # Missing slow raw_block coverage
    with pytest.raises(ValidationError, match="not covered by any slow-tier raw_block"):
        RegisterMap(
            registers=[
                RegisterDef(
                    key="uncovered",
                    name="Uncovered",
                    fc=1,
                    address=50,
                    data_type=DataType.BOOL,
                    poll_tier=PollTier.SLOW,
                    verified=True,
                    write_policy=WritePolicy(enabled=True),
                )
            ],
            raw_blocks=[],
        )
