"""YAML-to-API metadata adapter and config_snapshots diff enrichment."""

from __future__ import annotations

import re
from collections.abc import Mapping

from sprsun_monitor.api.schemas import (
    CopEstimationMetadata,
    EnrichedDiffEntry,
    Fc02BitMetadataItem,
    MetadataResponse,
    RegisterMetadataItem,
    TelemetrySeriesPayload,
    WeatherMetadata,
)
from sprsun_monitor.config import ApiConfig, WeatherConfig
from sprsun_monitor.energy.models import PowerCalibration
from sprsun_monitor.modbus.types import FunctionCode
from sprsun_monitor.registers.codec import decode_register
from sprsun_monitor.registers.schema import RegisterMap
from sprsun_monitor.storage.models import VERIFIED_FLOAT_FIELDS, VERIFIED_INT_FIELDS

_DIFF_KEY_RE = re.compile(r"^fc(\d+):(\d+)$", re.IGNORECASE)

_PLOTTED_CANDIDATE_SERIES_KEYS: dict[str, str] = {
    "unit_status_candidate": "unit_status_candidate",
    "drive_temp_candidate": "drive_temp_candidate",
    "active_target_temp_candidate": "active_target_temp_candidate",
}

_REGISTER_TO_SERIES_KEY: dict[str, str] = {
    key: col
    for key, col in {
        **VERIFIED_FLOAT_FIELDS,
        **VERIFIED_INT_FIELDS,
        **_PLOTTED_CANDIDATE_SERIES_KEYS,
    }.items()
    if col in TelemetrySeriesPayload.model_fields
}


def build_fc02_bits_metadata(reg_map: RegisterMap) -> list[Fc02BitMetadataItem]:
    """Build the ordered 24-entry FC02 bit catalog covering 0..14 and 178..186."""
    items: list[Fc02BitMetadataItem] = []

    for addr in range(15):
        reg = reg_map.by_fc_address(FunctionCode.DISCRETE_INPUTS, addr)
        if reg is not None:
            items.append(
                Fc02BitMetadataItem(
                    key=reg.key,
                    label=reg.name,
                    address=addr,
                    mask_group="raw_fc02_0_14_mask",
                    bit_offset=addr,
                    verified=reg.verified,
                )
            )
        else:
            items.append(
                Fc02BitMetadataItem(
                    key=f"fc02_{addr}",
                    label=f"FC02@{addr}",
                    address=addr,
                    mask_group="raw_fc02_0_14_mask",
                    bit_offset=addr,
                    verified=False,
                )
            )

    for offset in range(9):
        addr = 178 + offset
        reg = reg_map.by_fc_address(FunctionCode.DISCRETE_INPUTS, addr)
        if reg is not None:
            items.append(
                Fc02BitMetadataItem(
                    key=reg.key,
                    label=reg.name,
                    address=addr,
                    mask_group="raw_fc02_178_186_mask",
                    bit_offset=offset,
                    verified=reg.verified,
                )
            )
        else:
            items.append(
                Fc02BitMetadataItem(
                    key=f"fc02_{addr}",
                    label=f"FC02@{addr}",
                    address=addr,
                    mask_group="raw_fc02_178_186_mask",
                    bit_offset=offset,
                    verified=False,
                )
            )

    return items


def build_metadata_response(
    reg_map: RegisterMap,
    api_cfg: ApiConfig,
    *,
    fast_interval_s: float = 25.0,
    weather_cfg: WeatherConfig | None = None,
    calibration: PowerCalibration | None = None,
) -> MetadataResponse:
    """Build `/api/v1/metadata` payload directly from `RegisterMap`, `ApiConfig`, and weather."""
    resolved_weather = weather_cfg or WeatherConfig()
    flow_lpm = (
        calibration.estimated_flow_lpm
        if calibration is not None
        else api_cfg.estimated_flow_lpm
    )
    heat_cap = (
        calibration.glycol_heat_cap_wh_per_l_k
        if calibration is not None
        else api_cfg.glycol_heat_cap_wh_per_l_k
    )
    registers = [
        RegisterMetadataItem(
            key=reg.key,
            series_key=_REGISTER_TO_SERIES_KEY.get(reg.key),
            name=reg.name,
            unit=reg.unit,
            group=reg.group,
            verified=reg.verified,
            notes=reg.notes,
        )
        for reg in reg_map.registers
    ]
    return MetadataResponse(
        device=reg_map.device,
        display_timezone=api_cfg.display_timezone,
        fast_interval_s=fast_interval_s,
        fouling_bands_kw=list(api_cfg.fouling_bands_kw),
        registers=registers,
        fc02_bits=build_fc02_bits_metadata(reg_map),
        cop_estimation=CopEstimationMetadata(
            is_estimated=True,
            estimated_flow_lpm=flow_lpm,
            glycol_heat_cap_wh_per_l_k=heat_cap,
        ),
        weather=WeatherMetadata(
            model=resolved_weather.model,
            location_configured=(
                resolved_weather.latitude is not None and resolved_weather.longitude is not None
            ),
            poll_interval_s=resolved_weather.poll_interval_s,
        ),
    )


def enrich_config_diff(
    diff: Mapping[str, Mapping[str, int | bool]],
    reg_map: RegisterMap,
) -> list[EnrichedDiffEntry]:
    """Enrich `config_snapshots.diff` entries using `config/registers.yaml` metadata."""
    entries: list[tuple[tuple[int, int, str], EnrichedDiffEntry]] = []

    for address_key, change in diff.items():
        old_raw = change.get("old")
        new_raw = change.get("new")
        match = _DIFF_KEY_RE.match(address_key.strip())

        fc_num: int | None = None
        addr: int | None = None
        reg = None
        if match:
            fc_num = int(match.group(1))
            addr = int(match.group(2))
            if fc_num in (1, 2, 3, 4):
                reg = reg_map.by_fc_address(FunctionCode(fc_num), addr)

        if reg is not None and reg.register_count == 1:
            old_decoded = (
                decode_register(reg, [old_raw]).value if old_raw is not None else None
            )
            new_decoded = (
                decode_register(reg, [new_raw]).value if new_raw is not None else None
            )
            item = EnrichedDiffEntry(
                address_key=address_key,
                fc=fc_num,
                address=addr,
                key=reg.key,
                name=reg.name,
                unit=reg.unit,
                verified=reg.verified,
                old_raw=old_raw,
                new_raw=new_raw,
                old_decoded=old_decoded,
                new_decoded=new_decoded,
            )
        elif reg is not None and reg.register_count > 1 and addr is not None:
            word_idx = (addr - reg.address) + 1
            item = EnrichedDiffEntry(
                address_key=address_key,
                fc=fc_num,
                address=addr,
                key=reg.key,
                name=f"{reg.name} (word {word_idx}/{reg.register_count})",
                unit=None,
                verified=reg.verified,
                old_raw=old_raw,
                new_raw=new_raw,
                old_decoded=old_raw,
                new_decoded=new_raw,
            )
        else:
            fallback_name = (
                f"FC{fc_num:02d}@{addr}"
                if (fc_num is not None and addr is not None)
                else address_key
            )
            item = EnrichedDiffEntry(
                address_key=address_key,
                fc=fc_num,
                address=addr,
                key=None,
                name=fallback_name,
                unit=None,
                verified=False,
                old_raw=old_raw,
                new_raw=new_raw,
                old_decoded=old_raw,
                new_decoded=new_raw,
            )

        sort_key = (
            fc_num if fc_num is not None else 999,
            addr if addr is not None else 999999,
            address_key,
        )
        entries.append((sort_key, item))

    entries.sort(key=lambda pair: pair[0])
    return [item for _, item in entries]
