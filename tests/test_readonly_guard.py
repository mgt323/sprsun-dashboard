"""Automated safety guard: Modbus write symbols quarantined strictly to `modbus/write_gate.py`."""

from __future__ import annotations

import ast
from pathlib import Path

from sprsun_monitor.modbus.client import ReadOnlyModbusClient
from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.modbus.write_gate import ControlledModbusClient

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

# Even inside write_gate.py, only single-register write_coil / write_register are permitted.
_WRITE_GATE_FORBIDDEN_SUBSTRINGS = tuple(
    tok for tok in _FORBIDDEN_SUBSTRINGS if tok not in ("write_coil", "write_register")
)

_SRC_ROOT = Path(__file__).resolve().parent.parent / "src"
_WRITE_GATE_PATH = (_SRC_ROOT / "sprsun_monitor" / "modbus" / "write_gate.py").resolve()

_NON_CONTROL_DIRS = (
    "api",
    "discovery",
    "weather",
    "storage",
    "registers",
    "energy",
    "recording",
)


def _scan_forbidden_tokens(py_file: Path, tokens: tuple[str, ...]) -> list[str]:
    hits: list[str] = []
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            if any(tok in node.id for tok in tokens):
                hits.append(f"{py_file}:{node.lineno} Name {node.id!r}")
        elif isinstance(node, ast.Attribute):
            if any(tok in node.attr for tok in tokens):
                hits.append(f"{py_file}:{node.lineno} Attribute {node.attr!r}")
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if any(tok in alias.name for tok in tokens):
                    hits.append(f"{py_file}:{node.lineno} Import {alias.name!r}")
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and any(tok in node.value for tok in tokens)
        ):
            hits.append(f"{py_file}:{node.lineno} String {node.value!r}")
    return hits


def test_no_write_symbols_in_src_ast() -> None:
    violations: list[str] = []
    py_files = sorted(_SRC_ROOT.rglob("*.py"))
    assert py_files, "Expected Python files under src/"

    for py_file in py_files:
        resolved = py_file.resolve()
        if resolved == _WRITE_GATE_PATH:
            violations.extend(_scan_forbidden_tokens(py_file, _WRITE_GATE_FORBIDDEN_SUBSTRINGS))
        else:
            violations.extend(_scan_forbidden_tokens(py_file, _FORBIDDEN_SUBSTRINGS))

    assert not violations, "Forbidden Modbus write references found:\n" + "\n".join(violations)


def test_write_gate_import_isolation() -> None:
    pkg_root = _SRC_ROOT / "sprsun_monitor"
    candidates: list[Path] = [
        pkg_root / "modbus" / "__init__.py",
        pkg_root / "modbus" / "client.py",
        pkg_root / "modbus" / "control_protocol.py",
    ]
    for dirname in _NON_CONTROL_DIRS:
        candidates.extend(sorted((pkg_root / dirname).rglob("*.py")))

    violations: list[str] = []
    for py_file in candidates:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if "write_gate" in alias.name or "ControlledModbusClient" in alias.name:
                        violations.append(f"{py_file}:{node.lineno} import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if "write_gate" in mod:
                    violations.append(f"{py_file}:{node.lineno} from {mod} import ...")
                for alias in node.names:
                    if "write_gate" in alias.name or alias.name == "ControlledModbusClient":
                        violations.append(f"{py_file}:{node.lineno} import {alias.name}")

    assert not violations, "Non-control module imports write_gate:\n" + "\n".join(violations)


def test_function_code_enum_strictly_fc01_to_fc04() -> None:
    assert {int(fc) for fc in FunctionCode} == {1, 2, 3, 4}


def test_readonly_client_exposes_no_write_methods() -> None:
    attrs = [name for name in dir(ReadOnlyModbusClient) if not name.startswith("__")]
    bad = [name for name in attrs if "write" in name.lower()]
    assert not bad, f"ReadOnlyModbusClient exposes write-like attributes: {bad}"


def test_controlled_client_exposes_no_public_raw_write_methods() -> None:
    attrs = [name for name in dir(ControlledModbusClient) if not name.startswith("_")]
    write_like = sorted(name for name in attrs if "write" in name.lower())
    assert write_like == ["execute_gated_write"]
