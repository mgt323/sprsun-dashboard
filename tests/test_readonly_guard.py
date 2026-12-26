"""Automated safety guard: zero Modbus write operations permitted anywhere in `src/`."""

from __future__ import annotations

import ast
from pathlib import Path

from sprsun_monitor.modbus.client import ReadOnlyModbusClient
from sprsun_monitor.modbus.types import FunctionCode

_FORBIDDEN_SUBSTRINGS = (
    "write_coil",
    "write_coils",
    "write_register",
    "write_registers",
    "mask_write",
    "readwrite_register",
    "WriteSingleCoil",
    "WriteMultipleCoils",
    "WriteSingleRegister",
    "WriteMultipleRegisters",
    "MaskWriteRegister",
    "ReadWriteMultipleRegisters",
)

_SRC_ROOT = Path(__file__).resolve().parent.parent / "src"


def test_no_write_symbols_in_src_ast() -> None:
    violations: list[str] = []
    py_files = sorted(_SRC_ROOT.rglob("*.py"))
    assert py_files, "Expected Python files under src/"

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                if any(tok in node.id for tok in _FORBIDDEN_SUBSTRINGS):
                    violations.append(f"{py_file}:{node.lineno} Name {node.id!r}")
            elif isinstance(node, ast.Attribute):
                if any(tok in node.attr for tok in _FORBIDDEN_SUBSTRINGS):
                    violations.append(f"{py_file}:{node.lineno} Attribute {node.attr!r}")
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if any(tok in alias.name for tok in _FORBIDDEN_SUBSTRINGS):
                        violations.append(f"{py_file}:{node.lineno} Import {alias.name!r}")
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and any(tok in node.value for tok in _FORBIDDEN_SUBSTRINGS)
            ):
                violations.append(f"{py_file}:{node.lineno} String {node.value!r}")

    assert not violations, "Forbidden Modbus write references found:\n" + "\n".join(violations)


def test_function_code_enum_strictly_fc01_to_fc04() -> None:
    assert {int(fc) for fc in FunctionCode} == {1, 2, 3, 4}


def test_readonly_client_exposes_no_write_methods() -> None:
    attrs = [name for name in dir(ReadOnlyModbusClient) if not name.startswith("__")]
    bad = [name for name in attrs if "write" in name.lower()]
    assert not bad, f"ReadOnlyModbusClient exposes write-like attributes: {bad}"
