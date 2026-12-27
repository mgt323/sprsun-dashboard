"""Unit tests for frost-risk classification, hydraulic Est. COP, and Carnot efficiency math."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sprsun_monitor.energy.cop import (
    classify_frost_risk,
    compute_carnot_cop,
    evaluate_bucket_cop,
    evaluate_live_cop,
    resolve_discharge_superheat_k,
    thermal_kw_per_k,
)
from sprsun_monitor.energy.models import PowerSample

_TS = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)


def _active_sample(
    *,
    speed_rps: float = 50.0,
    motor_voltage_v: float = 150.0,
    pump_output_pct: float = 100.0,
) -> PowerSample:
    return PowerSample(
        ts=_TS,
        compressor_actual_speed_rps=speed_rps,
        motor_voltage_v=motor_voltage_v,
        pump_output_pct=pump_output_pct,
    )


def test_classify_frost_risk_tiers_and_none_guards() -> None:
    assert classify_frost_risk(None, 95.0, -1.0) == "none"
    assert classify_frost_risk(2.0, 90.0, 0.5) == "high"
    assert classify_frost_risk(1.0, None, -0.5) == "high"  # dew spread 1.5 <= 2.0
    assert classify_frost_risk(-3.0, 85.0, None) == "high"
    assert classify_frost_risk(4.0, 85.0, None) == "high"

    assert classify_frost_risk(2.0, 78.0, -2.0) == "moderate"
    assert classify_frost_risk(-5.0, None, -8.0) == "moderate"  # dew spread 3.0 <= 3.5
    assert classify_frost_risk(5.5, 75.0, None) == "moderate"

    assert classify_frost_risk(2.0, 50.0, -8.0) == "low"
    assert classify_frost_risk(6.5, None, None) == "low"
    assert classify_frost_risk(-12.0, 90.0, None) == "low"
    assert classify_frost_risk(-12.0, None, -13.5) == "low"  # dew spread 1.5 <= 2.0

    assert classify_frost_risk(10.0, 95.0, 9.0) == "none"
    assert classify_frost_risk(-12.0, 60.0, -20.0) == "none"
    assert classify_frost_risk(-12.0, None, None) == "none"


def test_thermal_kw_per_k_and_validation() -> None:
    assert thermal_kw_per_k(16.5, 1.07) == pytest.approx(1.0593)
    with pytest.raises(ValueError, match="flow_lpm"):
        thermal_kw_per_k(0.0, 1.07)
    with pytest.raises(ValueError, match="glycol_heat_cap_wh_per_l_k"):
        thermal_kw_per_k(16.5, -1.0)


def test_resolve_discharge_superheat_k_precedence_and_bool_rejection() -> None:
    assert (
        resolve_discharge_superheat_k(
            {"discharge_superheat": 28.5, "drive_temp_candidate": 31.0}
        )
        == 28.5
    )
    assert resolve_discharge_superheat_k({"drive_temp_candidate": 31.0}) == 31.0
    assert resolve_discharge_superheat_k({"discharge_superheat": True}) is None
    assert (
        resolve_discharge_superheat_k(
            {"discharge_superheat": False, "drive_temp_candidate": 25.0}
        )
        == 25.0
    )
    assert resolve_discharge_superheat_k({"drive_temp_candidate": "bad"}) is None


def test_compute_carnot_cop_guards() -> None:
    # Nominal R32 heating: T_cond = 68 - 30 = 38 C, T_evap = -5 C -> lift 43 K
    t_cond, cop_c = compute_carnot_cop("heating", 68.0, 30.0, -5.0)
    assert t_cond == pytest.approx(38.0)
    assert cop_c == pytest.approx((38.0 + 273.15) / 43.0, abs=0.01)

    # Non-heating state returns (None, None)
    assert compute_carnot_cop("defrost", 68.0, 30.0, -5.0) == (None, None)
    assert compute_carnot_cop("standby", 68.0, 30.0, -5.0) == (None, None)
    assert compute_carnot_cop("shutdown", 68.0, 30.0, -5.0) == (None, None)

    # Out-of-range superheat (0..80 K) rejected
    assert compute_carnot_cop("heating", 68.0, -0.1, -5.0) == (None, None)
    assert compute_carnot_cop("heating", 100.0, 80.1, -5.0) == (None, None)
    assert compute_carnot_cop("heating", 100.0, 80.0, -5.0) == (20.0, pytest.approx(11.73))

    # Lift < 5 K yields condensing_temp_c but cop_carnot=None
    assert compute_carnot_cop("heating", 35.0, 25.0, 6.0) == (10.0, None)
    assert compute_carnot_cop("heating", 35.0, 25.0, None) == (10.0, None)


def test_evaluate_live_cop_gating() -> None:
    # Active heating with valid Carnot and no DHW bleed (B2=36.0 >= B8-0.5=34.5)
    snap = evaluate_live_cop(
        _active_sample(),
        operating_state="heating",
        inlet_temp_c=31.0,
        outlet_temp_c=36.0,
        hot_water_temp_c=35.0,
        discharge_gas_temp_c=68.0,
        evaporation_temp_c=-5.0,
        candidates={"drive_temp_candidate": 30.0},
        total_w=1600.0,
        comp_w=1400.0,
        flow_lpm=16.5,
        glycol_heat_cap_wh_per_l_k=1.07,
    )
    assert snap.is_estimated is True
    assert snap.est_thermal_kw == pytest.approx(5.297, abs=0.001)
    assert snap.est_cop_system == pytest.approx(3.31, abs=0.01)
    assert snap.est_cop_comp == pytest.approx(3.78, abs=0.01)
    assert snap.condensing_temp_c == pytest.approx(38.0)
    assert snap.cop_carnot == pytest.approx(7.24, abs=0.01)
    assert snap.carnot_efficiency_ratio == pytest.approx(3.31 / 7.24, abs=0.005)

    # Defrost, standby, shutdown gate everything to None while keeping is_estimated=True
    for state in ("defrost", "standby", "shutdown"):
        gated = evaluate_live_cop(
            _active_sample(),
            operating_state=state,
            inlet_temp_c=31.0,
            outlet_temp_c=36.0,
            hot_water_temp_c=35.0,
            discharge_gas_temp_c=68.0,
            evaporation_temp_c=-5.0,
            candidates={"drive_temp_candidate": 30.0},
            total_w=1600.0,
            comp_w=1400.0,
            flow_lpm=16.5,
            glycol_heat_cap_wh_per_l_k=1.07,
        )
        assert gated.is_estimated is True
        assert gated.est_thermal_kw is None
        assert gated.est_cop_system is None
        assert gated.est_cop_comp is None
        assert gated.condensing_temp_c is None
        assert gated.cop_carnot is None
        assert gated.carnot_efficiency_ratio is None

    # DHW bleed (B2=36.0 < B8-0.5=37.5) gates hydraulic COP + ratio
    bleed = evaluate_live_cop(
        _active_sample(),
        operating_state="heating",
        inlet_temp_c=31.0,
        outlet_temp_c=36.0,
        hot_water_temp_c=38.0,
        discharge_gas_temp_c=68.0,
        evaporation_temp_c=-5.0,
        candidates={"drive_temp_candidate": 30.0},
        total_w=1600.0,
        comp_w=1400.0,
        flow_lpm=16.5,
        glycol_heat_cap_wh_per_l_k=1.07,
    )
    assert bleed.est_thermal_kw is None
    assert bleed.est_cop_system is None
    assert bleed.est_cop_comp is None
    assert bleed.carnot_efficiency_ratio is None
    assert bleed.condensing_temp_c == pytest.approx(38.0)

    # motor_voltage_v == 0 guard disables both hydraulic and Carnot outputs
    idle_v = evaluate_live_cop(
        _active_sample(motor_voltage_v=0.0),
        operating_state="heating",
        inlet_temp_c=31.0,
        outlet_temp_c=36.0,
        hot_water_temp_c=35.0,
        discharge_gas_temp_c=68.0,
        evaporation_temp_c=-5.0,
        candidates={"drive_temp_candidate": 30.0},
        total_w=1600.0,
        comp_w=0.0,
        flow_lpm=16.5,
        glycol_heat_cap_wh_per_l_k=1.07,
    )
    assert idle_v.est_thermal_kw is None
    assert idle_v.condensing_temp_c is None
    assert idle_v.cop_carnot is None

    # Zero total_w disables hydraulic COP without crashing
    zero_p = evaluate_live_cop(
        _active_sample(),
        operating_state="heating",
        inlet_temp_c=31.0,
        outlet_temp_c=36.0,
        hot_water_temp_c=None,
        discharge_gas_temp_c=None,
        evaporation_temp_c=None,
        candidates={},
        total_w=0.0,
        comp_w=0.0,
        flow_lpm=16.5,
        glycol_heat_cap_wh_per_l_k=1.07,
    )
    assert zero_p.est_thermal_kw is None
    assert zero_p.est_cop_system is None


def test_evaluate_bucket_cop_signed_defrost_and_zero_hours() -> None:
    metrics = evaluate_bucket_cop(
        valid_hours=1.0,
        net_delta_t_hours=4.0,  # e.g. 5.0 heating - 1.0 defrost extraction
        heating_only_delta_t_hours=5.0,
        total_elec_kwh=1.5,
        avg_cop_carnot=7.126,
        flow_lpm=16.5,
        glycol_heat_cap_wh_per_l_k=1.07,
    )
    assert metrics.est_thermal_kwh_net == pytest.approx(4.237)
    assert metrics.est_thermal_kwh_heating_only == pytest.approx(round(1.0593 * 5.0, 3))
    assert metrics.est_scop == pytest.approx(2.82)
    assert metrics.avg_cop_carnot == pytest.approx(7.13)

    # Defrost-dominated bucket preserves negative est_scop
    neg = evaluate_bucket_cop(
        valid_hours=0.25,
        net_delta_t_hours=-1.0,
        heating_only_delta_t_hours=0.0,
        total_elec_kwh=0.5,
        avg_cop_carnot=None,
        flow_lpm=16.5,
        glycol_heat_cap_wh_per_l_k=1.07,
    )
    assert neg.est_thermal_kwh_net == pytest.approx(-1.059)
    assert neg.est_thermal_kwh_heating_only == 0.0
    assert neg.est_scop == pytest.approx(-2.12)

    # Zero valid hours yields None for thermal/eSCOP
    empty = evaluate_bucket_cop(
        valid_hours=0.0,
        net_delta_t_hours=0.0,
        heating_only_delta_t_hours=0.0,
        total_elec_kwh=0.0,
        avg_cop_carnot=None,
        flow_lpm=16.5,
        glycol_heat_cap_wh_per_l_k=1.07,
    )
    assert empty.est_thermal_kwh_net is None
    assert empty.est_thermal_kwh_heating_only is None
    assert empty.est_scop is None
    assert empty.avg_cop_carnot is None
