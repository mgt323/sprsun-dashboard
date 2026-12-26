"""YAML loader and serializer for canonical `registers.yaml` files."""

from __future__ import annotations

from pathlib import Path

import yaml

from sprsun_monitor.registers.schema import RegisterMap


def load_register_map(path: Path) -> RegisterMap:
    """Load and validate a canonical `registers.yaml` file."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if data is None:
        return RegisterMap()
    return RegisterMap.model_validate(data)


def save_register_map(register_map: RegisterMap, path: Path) -> None:
    """Serialize a validated `RegisterMap` to clean, human-editable YAML."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = register_map.model_dump(mode="json", exclude_none=True)
    for reg in payload.get("registers", []):
        if "fc" in reg:
            reg["fc"] = int(reg["fc"])
        if "enum_values" in reg and isinstance(reg["enum_values"], dict):
            reg["enum_values"] = {int(k): v for k, v in reg["enum_values"].items()}
        if "bit_fields" in reg and isinstance(reg["bit_fields"], dict):
            reg["bit_fields"] = {int(k): v for k, v in reg["bit_fields"].items()}
    if payload.get("raw_blocks"):
        for block in payload["raw_blocks"]:
            if "fc" in block:
                block["fc"] = int(block["fc"])
    else:
        payload.pop("raw_blocks", None)
    text = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True, width=100)
    path.write_text(text, encoding="utf-8", newline="\n")
