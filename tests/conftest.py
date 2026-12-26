"""Shared pytest fixtures decoupled from the live `config/registers.yaml` map."""

from __future__ import annotations

from pathlib import Path

import pytest

from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.registers.loader import save_register_map
from sprsun_monitor.registers.schema import (
    DataType,
    PollTier,
    RawBlockDef,
    RegisterDef,
    RegisterMap,
    WordOrder,
)


def build_mock_register_map() -> RegisterMap:
    """Return a canonical RegisterMap matching `MockCarelTransport` for offline unit tests."""
    return RegisterMap(
        registers=[
            RegisterDef(
                key="supply_water_temp",
                name="Supply Water Temperature",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=0,
                data_type=DataType.INT16,
                scale=0.1,
                unit="°C",
                group="temperatures",
            ),
            RegisterDef(
                key="return_water_temp",
                name="Return Water Temperature",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=1,
                data_type=DataType.INT16,
                scale=0.1,
                unit="°C",
                group="temperatures",
            ),
            RegisterDef(
                key="outdoor_temp",
                name="Outdoor Ambient Temperature",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=2,
                data_type=DataType.INT16,
                scale=0.1,
                unit="°C",
                group="temperatures",
            ),
            RegisterDef(
                key="compressor_freq",
                name="Compressor Frequency",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=20,
                data_type=DataType.UINT16,
                unit="Hz",
                group="compressor_fan",
            ),
            RegisterDef(
                key="motor_power",
                name="Inverter Motor Power",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=40,
                data_type=DataType.UINT16,
                unit="W",
                group="power_inverter",
            ),
            RegisterDef(
                key="energy_total_kwh_candidate",
                name="Cumulative Energy",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=46,
                data_type=DataType.UINT32,
                word_order=WordOrder.BIG,
                scale=0.1,
                unit="kWh",
                group="power_inverter",
            ),
            RegisterDef(
                key="defrost_active",
                name="Defrost Active",
                fc=FunctionCode.COILS,
                address=2,
                data_type=DataType.BOOL,
                group="states_coils",
            ),
        ]
    )


@pytest.fixture
def mock_register_map() -> RegisterMap:
    return build_mock_register_map()


@pytest.fixture
def mock_registers_yaml(tmp_path: Path) -> Path:
    path = tmp_path / "mock_registers.yaml"
    save_register_map(build_mock_register_map(), path)
    return path


def build_fw2325_mock_register_map() -> RegisterMap:
    """Return a RegisterMap matching `MockFW2325Transport` decoupled from config/registers.yaml."""
    return RegisterMap(
        registers=[
            RegisterDef(
                key="inlet_temp",
                name="Inlet Water Temp",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=188,
                data_type=DataType.INT16,
                scale=0.1,
                unit="°C",
                group="temperatures",
                poll_tier=PollTier.FAST,
                verified=True,
            ),
            RegisterDef(
                key="outlet_temp",
                name="Outlet Water Temp",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=189,
                data_type=DataType.INT16,
                scale=0.1,
                unit="°C",
                group="temperatures",
                poll_tier=PollTier.FAST,
                verified=True,
            ),
            RegisterDef(
                key="outdoor_temp",
                name="Outdoor Temp",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=190,
                data_type=DataType.INT16,
                scale=0.1,
                unit="°C",
                group="temperatures",
                poll_tier=PollTier.FAST,
                verified=True,
            ),
            RegisterDef(
                key="fan_output_pct",
                name="Fan Output",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=197,
                data_type=DataType.UINT16,
                scale=0.1,
                unit="%",
                group="compressor_fan",
                poll_tier=PollTier.FAST,
                verified=True,
            ),
            RegisterDef(
                key="pump_output_pct",
                name="Pump Output",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=198,
                data_type=DataType.UINT16,
                scale=0.1,
                unit="%",
                group="hydraulics",
                poll_tier=PollTier.FAST,
                verified=True,
            ),
            RegisterDef(
                key="dc_fan1_feedback_rpm",
                name="DC Fan 1 Feedback",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=200,
                data_type=DataType.UINT16,
                unit="rpm",
                group="compressor_fan",
                poll_tier=PollTier.FAST,
                verified=True,
            ),
            RegisterDef(
                key="dc_fan2_feedback_rpm",
                name="DC Fan 2 Feedback",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=202,
                data_type=DataType.UINT16,
                unit="rpm",
                group="compressor_fan",
                poll_tier=PollTier.FAST,
                verified=True,
            ),
            RegisterDef(
                key="compressor_actual_speed_rps",
                name="Compressor Actual Speed",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=205,
                data_type=DataType.UINT16,
                scale=0.1,
                unit="rps",
                group="compressor_fan",
                poll_tier=PollTier.FAST,
                verified=True,
            ),
            RegisterDef(
                key="drive_temp_candidate",
                name="Drive Temp Candidate",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=208,
                data_type=DataType.INT16,
                scale=0.1,
                unit="°C",
                group="candidates",
                poll_tier=PollTier.FAST,
                verified=False,
            ),
            RegisterDef(
                key="suction_superheat",
                name="Suction Superheat",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=211,
                data_type=DataType.INT16,
                scale=0.1,
                unit="K",
                group="temperatures",
                poll_tier=PollTier.FAST,
                verified=True,
            ),
            RegisterDef(
                key="unit_status_candidate",
                name="Unit Status Candidate",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=217,
                data_type=DataType.UINT16,
                group="candidates",
                poll_tier=PollTier.FAST,
                verified=False,
            ),
            RegisterDef(
                key="unknown_eev_or_ctrl_309",
                name="Unknown 309",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=309,
                data_type=DataType.UINT16,
                group="candidates",
                poll_tier=PollTier.FAST,
                verified=False,
            ),
            RegisterDef(
                key="motor_power_kw",
                name="Motor Power",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=333,
                data_type=DataType.UINT16,
                scale=0.1,
                unit="kW",
                group="power_inverter",
                poll_tier=PollTier.FAST,
                verified=True,
            ),
            RegisterDef(
                key="motor_voltage_v",
                name="Motor Voltage",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=334,
                data_type=DataType.UINT16,
                unit="V",
                group="power_inverter",
                poll_tier=PollTier.FAST,
                verified=True,
            ),
            RegisterDef(
                key="motor_current_a",
                name="Motor Current",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=335,
                data_type=DataType.UINT16,
                scale=0.1,
                unit="A",
                group="power_inverter",
                poll_tier=PollTier.FAST,
                verified=True,
            ),
            RegisterDef(
                key="do2_fan_low_speed",
                name="Fan Low Speed",
                fc=FunctionCode.DISCRETE_INPUTS,
                address=6,
                data_type=DataType.BOOL,
                group="states_do",
                poll_tier=PollTier.FAST,
                verified=True,
            ),
            RegisterDef(
                key="do4_pump_candidate",
                name="Pump Candidate",
                fc=FunctionCode.DISCRETE_INPUTS,
                address=8,
                data_type=DataType.BOOL,
                group="hydraulics",
                poll_tier=PollTier.FAST,
                verified=False,
            ),
            RegisterDef(
                key="do5_chassis_heater_candidate",
                name="Chassis Heater Candidate",
                fc=FunctionCode.DISCRETE_INPUTS,
                address=9,
                data_type=DataType.BOOL,
                group="heaters",
                poll_tier=PollTier.FAST,
                verified=False,
            ),
            RegisterDef(
                key="do6_crank_heater",
                name="Crank Heater",
                fc=FunctionCode.DISCRETE_INPUTS,
                address=10,
                data_type=DataType.BOOL,
                group="heaters",
                poll_tier=PollTier.FAST,
                verified=True,
            ),
            RegisterDef(
                key="rtc_year",
                name="Frozen RTC Year",
                fc=FunctionCode.HOLDING_REGISTERS,
                address=182,
                data_type=DataType.UINT16,
                group="rtc",
                poll_tier=PollTier.SLOW,
                verified=False,
            ),
        ],
        raw_blocks=[
            RawBlockDef(
                key="raw_fc02_io_0_14",
                fc=FunctionCode.DISCRETE_INPUTS,
                start=0,
                count=15,
                poll_tier=PollTier.FAST,
            ),
            RawBlockDef(
                key="raw_fc02_status_178_186",
                fc=FunctionCode.DISCRETE_INPUTS,
                start=178,
                count=9,
                poll_tier=PollTier.FAST,
            ),
            RawBlockDef(
                key="raw_fc03_config_0_50",
                fc=FunctionCode.HOLDING_REGISTERS,
                start=0,
                count=51,
                poll_tier=PollTier.SLOW,
            ),
            RawBlockDef(
                key="raw_fc03_fw_325_329",
                fc=FunctionCode.HOLDING_REGISTERS,
                start=325,
                count=5,
                poll_tier=PollTier.SLOW,
            ),
            RawBlockDef(
                key="raw_fc01_coils_0_59",
                fc=FunctionCode.COILS,
                start=0,
                count=60,
                poll_tier=PollTier.SLOW,
            ),
        ],
    )


@pytest.fixture
def fw2325_mock_register_map() -> RegisterMap:
    return build_fw2325_mock_register_map()
