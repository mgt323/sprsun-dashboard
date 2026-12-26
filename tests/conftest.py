"""Shared pytest fixtures decoupled from the live `config/registers.yaml` map."""

from __future__ import annotations

from pathlib import Path

import pytest

from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.registers.loader import save_register_map
from sprsun_monitor.registers.schema import DataType, RegisterDef, RegisterMap, WordOrder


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
