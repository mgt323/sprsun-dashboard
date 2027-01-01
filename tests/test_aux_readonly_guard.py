"""Automated AST safety guard: `aux_devices/` must remain strictly read-only."""

from __future__ import annotations

import ast
from pathlib import Path

from sprsun_monitor.aux_devices.tuya_client import ReadOnlyTuyaClient

_FORBIDDEN_TUYA_TOKENS = (
    "set_value",
    "set_status",
    "set_multiple_values",
    "turn_on",
    "turn_off",
    "set_timer",
    "control",
)

_SRC_ROOT = Path(__file__).resolve().parent.parent / "src"
_AUX_ROOT = _SRC_ROOT / "sprsun_monitor" / "aux_devices"


def test_aux_package_has_no_tuya_write_symbols() -> None:
    py_files = sorted(_AUX_ROOT.rglob("*.py"))
    assert py_files, "Expected Python files under src/sprsun_monitor/aux_devices/"

    violations: list[str] = []
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                if any(tok in node.id for tok in _FORBIDDEN_TUYA_TOKENS):
                    violations.append(f"{py_file}:{node.lineno} Name {node.id!r}")
            elif isinstance(node, ast.Attribute):
                if any(tok in node.attr for tok in _FORBIDDEN_TUYA_TOKENS):
                    violations.append(f"{py_file}:{node.lineno} Attribute {node.attr!r}")
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if any(tok in alias.name for tok in _FORBIDDEN_TUYA_TOKENS):
                        violations.append(f"{py_file}:{node.lineno} Import {alias.name!r}")
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and any(tok in node.value for tok in _FORBIDDEN_TUYA_TOKENS)
            ):
                violations.append(f"{py_file}:{node.lineno} String {node.value!r}")

    assert not violations, "Forbidden Tuya write references in aux_devices:\n" + "\n".join(
        violations
    )


def test_aux_package_does_not_import_write_gate() -> None:
    py_files = sorted(_AUX_ROOT.rglob("*.py"))
    violations: list[str] = []
    for py_file in py_files:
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

    assert not violations, "aux_devices imports write_gate:\n" + "\n".join(violations)


def test_readonly_tuya_client_exposes_no_write_methods() -> None:
    public_attrs = [name for name in dir(ReadOnlyTuyaClient) if not name.startswith("_")]
    bad = [
        name
        for name in public_attrs
        if any(tok in name.lower() for tok in ("write", "set", "turn", "control"))
    ]
    assert not bad, f"ReadOnlyTuyaClient exposes non-read attributes: {bad}"
