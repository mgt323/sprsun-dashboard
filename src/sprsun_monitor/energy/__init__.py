"""Virtual power model, basis integration, and offline JSONL replay."""

from sprsun_monitor.energy.integrator import (
    BasisIntegrator,
    evaluate_basis_energy,
    evaluate_instantaneous_power,
    integrate_jsonl_replay,
    invert_comp_power_band_kw,
    is_compressor_active,
    resolve_fan_rpm,
)
from sprsun_monitor.energy.models import (
    BasisIntegrals,
    ComponentEnergy,
    ComponentPower,
    EnergyBucket,
    EnergySummary,
    PowerCalibration,
    PowerSample,
)
from sprsun_monitor.energy.state import (
    FC02_D03_DEFROST_BIT,
    OperatingState,
    classify_operating_state,
    compute_dhw_trend_c_per_h,
)

__all__ = [
    "FC02_D03_DEFROST_BIT",
    "BasisIntegrals",
    "BasisIntegrator",
    "ComponentEnergy",
    "ComponentPower",
    "EnergyBucket",
    "EnergySummary",
    "OperatingState",
    "PowerCalibration",
    "PowerSample",
    "classify_operating_state",
    "compute_dhw_trend_c_per_h",
    "evaluate_basis_energy",
    "evaluate_instantaneous_power",
    "integrate_jsonl_replay",
    "invert_comp_power_band_kw",
    "is_compressor_active",
    "resolve_fan_rpm",
]
