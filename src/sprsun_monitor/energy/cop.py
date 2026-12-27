"""Side-effect-free frost-risk classification, hydraulic COP, and Carnot efficiency math."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel

from sprsun_monitor.energy.integrator import _as_float, is_compressor_active
from sprsun_monitor.energy.models import PowerSample
from sprsun_monitor.energy.state import OperatingState

FrostRiskLevel = Literal["none", "low", "moderate", "high"]

SUPERHEAT_MIN_K = 0.0
SUPERHEAT_MAX_K = 80.0
MIN_CARNOT_LIFT_K = 5.0
DHW_BLEED_TOLERANCE_C = 0.5


class LiveCopSnapshot(BaseModel):
    """Instantaneous estimated hydraulic COP and flow-independent Carnot check."""

    is_estimated: Literal[True] = True
    estimated_flow_lpm: float
    glycol_heat_cap_wh_per_l_k: float
    est_thermal_kw: float | None = None
    est_cop_system: float | None = None
    est_cop_comp: float | None = None
    condensing_temp_c: float | None = None
    cop_carnot: float | None = None
    carnot_efficiency_ratio: float | None = None


class BucketCopMetrics(BaseModel):
    """Aggregated thermal energy, net system eSCOP, and mean Carnot COP for a bucket/window."""

    est_thermal_kwh_net: float | None = None
    est_thermal_kwh_heating_only: float | None = None
    est_scop: float | None = None
    avg_cop_carnot: float | None = None


def _normalize_zero(value: float) -> float:
    return 0.0 if value == 0.0 else value


def classify_frost_risk(
    temperature_2m: float | None,
    relative_humidity_2m: float | None,
    dew_point_2m: float | None,
) -> FrostRiskLevel:
    """Classify outdoor-coil frost/icing risk from ambient T, RH, and dew point."""
    if temperature_2m is None:
        return "none"

    dew_spread = temperature_2m - dew_point_2m if dew_point_2m is not None else None
    high_moisture = (relative_humidity_2m is not None and relative_humidity_2m >= 85.0) or (
        dew_spread is not None and dew_spread <= 2.0
    )
    moderate_moisture = (relative_humidity_2m is not None and relative_humidity_2m >= 75.0) or (
        dew_spread is not None and dew_spread <= 3.5
    )

    if -3.0 <= temperature_2m <= 4.0 and high_moisture:
        return "high"
    if -6.0 <= temperature_2m <= 5.5 and moderate_moisture:
        return "moderate"
    if -10.0 <= temperature_2m <= 7.0 or (temperature_2m < -10.0 and high_moisture):
        return "low"
    return "none"


def thermal_kw_per_k(flow_lpm: float, glycol_heat_cap_wh_per_l_k: float) -> float:
    """Compute hydraulic thermal conversion factor `k_th` in kW per K of ΔT."""
    if flow_lpm <= 0.0:
        raise ValueError(f"flow_lpm must be > 0, got {flow_lpm}")
    if glycol_heat_cap_wh_per_l_k <= 0.0:
        raise ValueError(
            f"glycol_heat_cap_wh_per_l_k must be > 0, got {glycol_heat_cap_wh_per_l_k}"
        )
    return (flow_lpm * 60.0 * glycol_heat_cap_wh_per_l_k) / 1000.0


def resolve_discharge_superheat_k(candidates: Mapping[str, object]) -> float | None:
    """Resolve discharge superheat (K) from candidates, rejecting booleans/non-numbers."""
    primary = _as_float(candidates.get("discharge_superheat"))
    if primary is not None:
        return primary
    return _as_float(candidates.get("drive_temp_candidate"))


def compute_carnot_cop(
    operating_state: OperatingState,
    discharge_gas_temp_c: float | None,
    discharge_superheat_k: float | None,
    evaporation_temp_c: float | None,
) -> tuple[float | None, float | None]:
    """Compute flow-independent `(condensing_temp_c, cop_carnot)` for active heating."""
    if operating_state != "heating":
        return (None, None)
    if discharge_gas_temp_c is None or discharge_superheat_k is None:
        return (None, None)
    if not (SUPERHEAT_MIN_K <= discharge_superheat_k <= SUPERHEAT_MAX_K):
        return (None, None)

    raw_t_cond = discharge_gas_temp_c - discharge_superheat_k
    condensing_temp_c = _normalize_zero(round(raw_t_cond, 2))
    if evaporation_temp_c is None or (raw_t_cond - evaporation_temp_c) < MIN_CARNOT_LIFT_K:
        return (condensing_temp_c, None)

    cop_carnot = round((raw_t_cond + 273.15) / (raw_t_cond - evaporation_temp_c), 2)
    return (condensing_temp_c, cop_carnot)


def evaluate_live_cop(
    sample: PowerSample,
    *,
    operating_state: OperatingState,
    inlet_temp_c: float | None,
    outlet_temp_c: float | None,
    hot_water_temp_c: float | None,
    discharge_gas_temp_c: float | None,
    evaporation_temp_c: float | None,
    candidates: Mapping[str, object],
    total_w: float,
    comp_w: float,
    flow_lpm: float,
    glycol_heat_cap_wh_per_l_k: float,
) -> LiveCopSnapshot:
    """Evaluate gated live hydraulic Est. COP and Carnot sanity check."""
    k_th = thermal_kw_per_k(flow_lpm, glycol_heat_cap_wh_per_l_k)
    active = is_compressor_active(sample)

    est_thermal_kw: float | None = None
    est_cop_system: float | None = None
    est_cop_comp: float | None = None

    hydraulic_ok = (
        operating_state == "heating"
        and active
        and sample.pump_output_pct is not None
        and sample.pump_output_pct > 0.0
        and outlet_temp_c is not None
        and inlet_temp_c is not None
        and outlet_temp_c > inlet_temp_c
        and (hot_water_temp_c is None or outlet_temp_c >= hot_water_temp_c - DHW_BLEED_TOLERANCE_C)
        and total_w > 0.0
    )
    if hydraulic_ok and outlet_temp_c is not None and inlet_temp_c is not None:
        raw_thermal_kw = k_th * (outlet_temp_c - inlet_temp_c)
        est_thermal_kw = _normalize_zero(round(raw_thermal_kw, 3))
        est_cop_system = _normalize_zero(round(raw_thermal_kw / (total_w / 1000.0), 2))
        if comp_w > 0.0:
            est_cop_comp = _normalize_zero(round(raw_thermal_kw / (comp_w / 1000.0), 2))

    condensing_temp_c: float | None = None
    cop_carnot: float | None = None
    if active:
        superheat_k = resolve_discharge_superheat_k(candidates)
        condensing_temp_c, cop_carnot = compute_carnot_cop(
            operating_state,
            discharge_gas_temp_c,
            superheat_k,
            evaporation_temp_c,
        )

    carnot_efficiency_ratio: float | None = None
    if est_cop_system is not None and cop_carnot is not None and cop_carnot > 0.0:
        carnot_efficiency_ratio = _normalize_zero(round(est_cop_system / cop_carnot, 3))

    return LiveCopSnapshot(
        is_estimated=True,
        estimated_flow_lpm=flow_lpm,
        glycol_heat_cap_wh_per_l_k=glycol_heat_cap_wh_per_l_k,
        est_thermal_kw=est_thermal_kw,
        est_cop_system=est_cop_system,
        est_cop_comp=est_cop_comp,
        condensing_temp_c=condensing_temp_c,
        cop_carnot=cop_carnot,
        carnot_efficiency_ratio=carnot_efficiency_ratio,
    )


def evaluate_bucket_cop(
    *,
    valid_hours: float,
    net_delta_t_hours: float,
    heating_only_delta_t_hours: float,
    total_elec_kwh: float,
    avg_cop_carnot: float | None,
    flow_lpm: float,
    glycol_heat_cap_wh_per_l_k: float,
) -> BucketCopMetrics:
    """Convert aggregated ΔT·h basis terms into thermal kWh, net eSCOP, and rounded Carnot."""
    k_th = thermal_kw_per_k(flow_lpm, glycol_heat_cap_wh_per_l_k)

    est_thermal_kwh_net: float | None = None
    est_thermal_kwh_heating_only: float | None = None
    est_scop: float | None = None

    if valid_hours > 0.0:
        est_thermal_kwh_net = _normalize_zero(round(k_th * net_delta_t_hours, 3))
        est_thermal_kwh_heating_only = _normalize_zero(round(k_th * heating_only_delta_t_hours, 3))
        if total_elec_kwh > 0.0:
            est_scop = _normalize_zero(round(est_thermal_kwh_net / total_elec_kwh, 2))

    rounded_carnot = (
        _normalize_zero(round(avg_cop_carnot, 2)) if avg_cop_carnot is not None else None
    )
    return BucketCopMetrics(
        est_thermal_kwh_net=est_thermal_kwh_net,
        est_thermal_kwh_heating_only=est_thermal_kwh_heating_only,
        est_scop=est_scop,
        avg_cop_carnot=rounded_carnot,
    )
