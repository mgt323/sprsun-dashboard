"""Tests for canonical `registers.yaml` validation and community CSV importer."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.registers.importer import import_csv_to_register_map
from sprsun_monitor.registers.loader import load_register_map, save_register_map
from sprsun_monitor.registers.schema import DataType, RegisterDef, RegisterMap

_STARTER_MAP = Path(__file__).resolve().parent.parent / "config" / "registers.yaml"


def test_registers_yaml_validates_verified_fw2325_and_candidates() -> None:
    reg_map = load_register_map(_STARTER_MAP)
    assert reg_map.schema_version == 1
    assert reg_map.device.firmware == "2325"

    verified = [r for r in reg_map.registers if r.verified]
    unverified = [r for r in reg_map.registers if not r.verified]
    assert len(verified) == 36
    assert len(unverified) == 15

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
    assert reg_map.by_key("do7_three_way_valve_candidate") is not None
    assert reg_map.by_key("di_status_179_run_candidate") is not None

    # Ensure previously removed mismatched community seed keys remain absent.
    mismatched_keys = {
        "ac_constant_temp_diff",
        "wt_constant_temp_diff",
        "hot_water_setpoint",
        "cooling_setpoint",
        "heating_setpoint",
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
