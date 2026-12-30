"""Read-only configuration snapshot decoder for `GET /api/v1/settings`."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from sprsun_monitor.api.schemas import (
    ClockScheduleSection,
    ControllerRtcPayload,
    ControlMode,
    CurvesSetpointsSection,
    EcoCurvePoint,
    LiveCurveOperatingPoint,
    ManualHardwareSetting,
    SettingParamItem,
    SettingsGroups,
    SettingsResponse,
    TimerDaySchedule,
    TimezoneSetpointItem,
    VerificationStatus,
    WritePolicySchema,
)
from sprsun_monitor.config import ApiConfig
from sprsun_monitor.energy.models import PowerCalibration
from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.poller.snapshot import build_address_lookup
from sprsun_monitor.registers.codec import decode_register
from sprsun_monitor.registers.schema import DataType, RegisterDef, RegisterMap
from sprsun_monitor.storage.models import SettingsSnapshotData

_DAYS: tuple[Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"], ...] = (
    "mon",
    "tue",
    "wed",
    "thu",
    "fri",
    "sat",
    "sun",
)

_SCREENS_BY_KEY: dict[str, str] = {
    "unit_power_on": "Main",
    "auto_start_enable": "U09",
    "amb_temp_switch_enable": "U10",
    "work_mode": "U00",
    "amb_temp_switch_setpoint": "U10",
    "amb_temp_switch_diff": "U10",
    "heating_setpoint": "U01",
    "cooling_setpoint": "U01",
    "hot_water_setpoint": "U01",
    "active_target_temp_candidate": "—",
    "hot_water_temp_diff": "U02",
    "cool_heat_temp_diff": "U03",
    "cool_heat_stop_temp_diff": "U03",
    "pid_kp": "U04",
    "pid_integral_s": "U04",
    "pid_differential_s": "U04",
    "pump_auto_enable": "U05",
    "pump_work_mode": "U05",
    "pump_delta_temp_setpoint": "U08",
    "fan_mode": "U06",
    "chassis_crank_heater_enable": "U06",
    "aux_heater_comp_delay_min": "U07",
    "aux_heater_ext_temp_setpoint": "U07",
    "antilegionella_enable": "U14",
    "antilegionella_temp_setpoint": "U14",
    "antilegionella_weekday": "U14",
    "antilegionella_start_hour": "U14",
    "antilegionella_end_hour": "U14",
    "timezone_onoff_enable": "C102",
    "timezone_setpoint_enable": "C102",
    "rtc_year": "C101",
    "rtc_month": "C101",
    "rtc_day": "C101",
    "rtc_hour": "C101",
    "rtc_minute": "C101",
    "rtc_weekday": "C101",
}

_RTC_ADDRESS_RANGE = range(182, 188)


def _verification_status(reg: RegisterDef) -> VerificationStatus:
    if reg.verified:
        return "ab_verified"
    src = (reg.source or "").lower()
    if "stride" in src:
        return "stride_inferred"
    if "live-diff" in src or "telemetry" in src:
        return "telemetry_correlated"
    return "panel_matched"


def _control_mode_and_write_flag(
    reg: RegisterDef,
) -> tuple[ControlMode, bool]:
    # RTC (FC03@182..187) and live calculated target (FC03@488) must never be write candidates.
    if (
        reg.fc == FunctionCode.HOLDING_REGISTERS and reg.address in _RTC_ADDRESS_RANGE
    ) or reg.group == "rtc" or reg.key == "active_target_temp_candidate":
        return ("readonly_status", False)
    return ("modbus", reg.is_writable)


def _decode_param(
    reg_map: RegisterMap,
    lookup: Mapping[tuple[FunctionCode, int], int | bool],
    key: str,
    *,
    override_value: int | float | bool | None = None,
) -> SettingParamItem:
    reg = reg_map.by_key(key)
    if reg is None:
        return SettingParamItem(
            key=key,
            name=key,
            fc=3,
            address=0,
            data_type="unknown",
            verification_status="panel_matched",
            control_mode="readonly_status",
            write_candidate=False,
        )

    status = _verification_status(reg)
    control_mode, write_candidate = _control_mode_and_write_flag(reg)
    write_policy = (
        WritePolicySchema(**reg.write_policy.model_dump())
        if reg.is_writable and reg.write_policy is not None
        else None
    )
    screen = _SCREENS_BY_KEY.get(reg.key)
    enum_values = dict(reg.enum_values) if reg.enum_values is not None else None

    if override_value is not None:
        return SettingParamItem(
            key=reg.key,
            name=reg.name,
            fc=int(reg.fc),
            address=reg.address,
            register_count=reg.register_count,
            data_type=reg.data_type.value,
            raw_value=None,
            value=override_value,
            unit=reg.unit,
            enum_label=None,
            enum_values=enum_values,
            verification_status=status,
            control_mode=control_mode,
            write_candidate=write_candidate,
            write_policy=write_policy,
            screen=screen,
            notes=reg.notes,
        )

    raw_slice: list[int | bool] = []
    for offset in range(reg.register_count):
        slot = (reg.fc, reg.address + offset)
        if slot not in lookup:
            return SettingParamItem(
                key=reg.key,
                name=reg.name,
                fc=int(reg.fc),
                address=reg.address,
                register_count=reg.register_count,
                data_type=reg.data_type.value,
                raw_value=None,
                value=None,
                unit=reg.unit,
                enum_label=None,
                enum_values=enum_values,
                verification_status=status,
                control_mode=control_mode,
                write_candidate=write_candidate,
                write_policy=write_policy,
                screen=screen,
                notes=reg.notes,
            )
        raw_slice.append(lookup[slot])

    decoded = decode_register(reg, raw_slice)
    raw_value: int | bool | list[int] | None = decoded.raw
    enum_label: str | None = None
    value: int | float | bool | str | None = None

    if reg.data_type == DataType.ENUM:
        raw_int = int(decoded.raw) if isinstance(decoded.raw, int) else None
        value = raw_int
        enum_label = (reg.enum_values or {}).get(raw_int) if raw_int is not None else None
    elif reg.data_type == DataType.FLOAT32:
        if isinstance(decoded.value, (int, float)) and not isinstance(decoded.value, bool):
            value = round(float(decoded.value), 3)
        else:
            value = None
    elif isinstance(decoded.value, (int, float, bool, str)):
        value = decoded.value

    return SettingParamItem(
        key=reg.key,
        name=reg.name,
        fc=int(reg.fc),
        address=reg.address,
        register_count=reg.register_count,
        data_type=reg.data_type.value,
        raw_value=raw_value,
        value=value,
        unit=reg.unit,
        enum_label=enum_label,
        enum_values=enum_values,
        verification_status=status,
        control_mode=control_mode,
        write_candidate=write_candidate,
        write_policy=write_policy,
        screen=screen,
        notes=reg.notes,
    )


def _opt_int_from_param(item: SettingParamItem) -> int | None:
    if isinstance(item.value, bool) or item.value is None:
        return None
    if isinstance(item.value, (int, float)):
        return int(item.value)
    return None


def _opt_float_from_param(item: SettingParamItem) -> float | None:
    if isinstance(item.value, bool) or item.value is None:
        return None
    if isinstance(item.value, (int, float)):
        return float(item.value)
    return None


def _format_hhmm(hour: int | None, minute: int | None) -> str | None:
    if hour is None or minute is None:
        return None
    return f"{hour:02d}:{minute:02d}"


def _build_curve(
    reg_map: RegisterMap,
    lookup: Mapping[tuple[FunctionCode, int], int | bool],
    prefix: str,
) -> list[EcoCurvePoint]:
    points: list[EcoCurvePoint] = []
    for idx in range(1, 5):
        x_param = _decode_param(reg_map, lookup, f"{prefix}_x{idx}_temp")
        y_param = _decode_param(reg_map, lookup, f"{prefix}_y{idx}_temp")
        points.append(
            EcoCurvePoint(
                index=idx,
                x_param=x_param,
                y_param=y_param,
                x_c=_opt_float_from_param(x_param),
                y_c=_opt_float_from_param(y_param),
            )
        )
    return points


def _build_timer_schedule(
    reg_map: RegisterMap,
    lookup: Mapping[tuple[FunctionCode, int], int | bool],
    timer_prefix: str,
) -> list[TimerDaySchedule]:
    schedule: list[TimerDaySchedule] = []
    for day in _DAYS:
        on_h_item = _decode_param(reg_map, lookup, f"{timer_prefix}_{day}_on_hour")
        on_m_item = _decode_param(reg_map, lookup, f"{timer_prefix}_{day}_on_min")
        off_h_item = _decode_param(reg_map, lookup, f"{timer_prefix}_{day}_off_hour")
        off_m_item = _decode_param(reg_map, lookup, f"{timer_prefix}_{day}_off_min")
        on_h = _opt_int_from_param(on_h_item)
        on_m = _opt_int_from_param(on_m_item)
        off_h = _opt_int_from_param(off_h_item)
        off_m = _opt_int_from_param(off_m_item)
        is_active = any(v is not None and v > 0 for v in (on_h, on_m, off_h, off_m))
        schedule.append(
            TimerDaySchedule(
                day=day,
                on_hour=on_h,
                on_min=on_m,
                off_hour=off_h,
                off_min=off_m,
                on_time=_format_hhmm(on_h, on_m),
                off_time=_format_hhmm(off_h, off_m),
                is_active=is_active,
                verification_status=on_h_item.verification_status,
                on_hour_addr=on_h_item.address,
                off_hour_addr=off_h_item.address,
                on_hour_param=on_h_item,
                on_min_param=on_m_item,
                off_hour_param=off_h_item,
                off_min_param=off_m_item,
            )
        )
    return schedule


def _extract_firmware_version(
    lookup: Mapping[tuple[FunctionCode, int], int | bool],
    reg_map: RegisterMap,
) -> str | None:
    fw_ver = lookup.get((FunctionCode.HOLDING_REGISTERS, 328))
    fw_sub = lookup.get((FunctionCode.HOLDING_REGISTERS, 329))
    if isinstance(fw_ver, int) and not isinstance(fw_ver, bool):
        if isinstance(fw_sub, int) and not isinstance(fw_sub, bool):
            return f"{fw_ver} {fw_sub:02d}"
        return str(fw_ver)
    return reg_map.device.firmware


def _build_manual_hardware(calibration: PowerCalibration) -> list[ManualHardwareSetting]:
    return [
        ManualHardwareSetting(
            key="circulation_pump_speed",
            name="Circulation Pump Speed",
            value=93.0,
            unit="W",
            notes="Fixed 3-speed AC pump set to Speed 3 (93 W); Speed 1 = 46 W.",
        ),
        ManualHardwareSetting(
            key="dhw_immersion_heater",
            name="DHW Immersion Heater (Standalone Timer)",
            value="19:50–21:00",
            unit="2 kW",
            notes="Independent socket plug timer (~2.33 kWh/day max); not wired to Carel Modbus.",
        ),
        ManualHardwareSetting(
            key="estimated_flow_lpm",
            name="Estimated Hydraulic Flow",
            value=calibration.estimated_flow_lpm,
            unit="L/min",
            notes="Used for hydraulic COP estimation at Speed 3.",
        ),
        ManualHardwareSetting(
            key="glycol_heat_capacity",
            name="Working Fluid Heat Capacity (Glycol)",
            value=calibration.glycol_heat_cap_wh_per_l_k,
            unit="Wh/(L·K)",
            notes="Glycol-water solution across CO loop and upper DHW coil.",
        ),
        ManualHardwareSetting(
            key="hydraulic_topology",
            name="Hydraulic Loop Topology",
            value="Series (no 3-way valve)",
            unit=None,
            notes="B2 -> Pump -> DHW 300 L upper coil -> CO -> B1; solar thermal on lower coil.",
        ),
    ]


def build_settings_response(
    data: SettingsSnapshotData,
    reg_map: RegisterMap,
    api_cfg: ApiConfig,
) -> SettingsResponse:
    """Build `/api/v1/settings` response cleanly degrading missing legacy blocks."""
    snap = data.snapshot
    has_snapshot = snap is not None
    blocks = snap.blocks if snap is not None else {}
    lookup, missing_blocks = build_address_lookup(blocks, reg_map)
    is_partial_legacy = has_snapshot and bool(missing_blocks)

    rtc_params = [
        _decode_param(reg_map, lookup, k)
        for k in ("rtc_year", "rtc_month", "rtc_day", "rtc_hour", "rtc_minute", "rtc_weekday")
    ]
    rtc_year = _opt_int_from_param(rtc_params[0])
    rtc_month = _opt_int_from_param(rtc_params[1])
    rtc_day = _opt_int_from_param(rtc_params[2])
    rtc_hour = _opt_int_from_param(rtc_params[3])
    rtc_min = _opt_int_from_param(rtc_params[4])
    rtc_weekday = _opt_int_from_param(rtc_params[5])
    rtc_formatted: str | None = None
    if all(v is not None for v in (rtc_year, rtc_month, rtc_day, rtc_hour, rtc_min)):
        rtc_formatted = (
            f"20{rtc_year:02d}-{rtc_month:02d}-{rtc_day:02d} {rtc_hour:02d}:{rtc_min:02d}"
        )

    timezones = [
        TimezoneSetpointItem(
            index=idx,
            screen=f"C{104 + idx}",
            cooling_temp=_decode_param(reg_map, lookup, f"tz{idx}_cooling_temp"),
            heating_temp=_decode_param(reg_map, lookup, f"tz{idx}_heating_temp"),
            tank_temp=_decode_param(reg_map, lookup, f"tz{idx}_tank_temp"),
        )
        for idx in range(1, 5)
    ]

    groups = SettingsGroups(
        power_mode=[
            _decode_param(reg_map, lookup, k)
            for k in (
                "unit_power_on",
                "auto_start_enable",
                "amb_temp_switch_enable",
                "work_mode",
                "amb_temp_switch_setpoint",
                "amb_temp_switch_diff",
            )
        ],
        curves_setpoints=CurvesSetpointsSection(
            params=[
                _decode_param(reg_map, lookup, "heating_setpoint"),
                _decode_param(reg_map, lookup, "cooling_setpoint"),
                _decode_param(reg_map, lookup, "hot_water_setpoint"),
                _decode_param(
                    reg_map,
                    lookup,
                    "active_target_temp_candidate",
                    override_value=data.active_target_temp_c,
                ),
            ],
            cool=_build_curve(reg_map, lookup, "eco_cool"),
            heat=_build_curve(reg_map, lookup, "eco_heat"),
            hot_water=_build_curve(reg_map, lookup, "eco_hot_water"),
            active_target_temp_c=data.active_target_temp_c,
            live_operating_point=LiveCurveOperatingPoint(
                ts=data.latest_telemetry_ts,
                outdoor_temp_c=data.outdoor_temp_c,
                inlet_temp_c=data.inlet_temp_c,
                active_target_temp_c=data.active_target_temp_c,
            ),
        ),
        hysteresis_pid=[
            _decode_param(reg_map, lookup, k)
            for k in (
                "hot_water_temp_diff",
                "cool_heat_temp_diff",
                "cool_heat_stop_temp_diff",
                "pid_kp",
                "pid_integral_s",
                "pid_differential_s",
            )
        ],
        pump_hydraulics=[
            _decode_param(reg_map, lookup, k)
            for k in (
                "pump_auto_enable",
                "pump_work_mode",
                "pump_delta_temp_setpoint",
                "fan_mode",
            )
        ],
        defrost_heaters=[
            _decode_param(reg_map, lookup, k)
            for k in (
                "chassis_crank_heater_enable",
                "aux_heater_comp_delay_min",
                "aux_heater_ext_temp_setpoint",
                "antilegionella_enable",
                "antilegionella_temp_setpoint",
                "antilegionella_weekday",
                "antilegionella_start_hour",
                "antilegionella_end_hour",
            )
        ],
        clock_schedule=ClockScheduleSection(
            rtc=ControllerRtcPayload(
                year=rtc_year,
                month=rtc_month,
                day=rtc_day,
                hour=rtc_hour,
                minute=rtc_min,
                weekday=rtc_weekday,
                formatted=rtc_formatted,
                note=(
                    "Carel C101 RTC refreshes on UI/clock events rather than ticking continuously; "
                    "host UTC timestamps remain authoritative."
                ),
                params=rtc_params,
            ),
            enables=[
                _decode_param(reg_map, lookup, "timezone_onoff_enable"),
                _decode_param(reg_map, lookup, "timezone_setpoint_enable"),
            ],
            timer1=_build_timer_schedule(reg_map, lookup, "timer1"),
            timer2=_build_timer_schedule(reg_map, lookup, "timer2"),
            timezones=timezones,
        ),
    )

    return SettingsResponse(
        has_snapshot=has_snapshot,
        snapshot_ts=snap.ts if snap is not None else None,
        reason=snap.reason if snap is not None else None,
        firmware_version=_extract_firmware_version(lookup, reg_map),
        is_partial_legacy=is_partial_legacy,
        missing_blocks=missing_blocks,
        groups=groups,
        manual_hardware=_build_manual_hardware(data.calibration),
    )
