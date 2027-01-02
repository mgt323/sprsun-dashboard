# Diagnostic Report — Week 1 Live Operation (`sprsun` TimescaleDB)

- **Audit generated at:** `2027-01-02 13:39:15 UTC` (`2027-01-02 14:39:15 CET`, `Europe/Warsaw`)
- **Database access mode:** strictly read-only (`default_transaction_read_only = on`, `transaction_read_only = on`), zero live Modbus/Tuya queries, zero repository changes.
- **System under audit:** Sprsun Select CGK-025V3L (3-phase, R32, Carel FW 2325, glycol, series loop without buffer tank) + Elfin-EW11 (`192.168.0.207:502`) + Open-Meteo (`icon_seamless`) + auxiliary Tuya LAN devices (`indoor_thermostat`, `dhw_heater_plug`).

---

## Executive Summary (TL;DR)

1. **Data hygiene and restart resilience — EXCELLENT:** `telemetry_fast` achieved **98.27% coverage** (`158.91 / 161.71 h`, `22,855` rows). Recomputing integrals with `BasisIntegrator(max_gap_s=300.0)` produces an **identical result down to 0.000000 kWh** (`105.4745 kWh` for `vi`, `111.5616 kWh` for `direct`, **0 anomalies**). All 4 gaps `> 300 s` were cleanly zeroed via `gap_capped = true` — no phantom kWh spikes or double counting.
2. **DHW immersion heater (`dhw_heater_plug`, Phase 4f) — DEFER:** The `aux` worker has only run for **15.77 h** (since `2027-01-01 22:53 CET`), so it **has not captured a single evening heating window (`19:50–21:00`) yet**. Direct socket consumption is `0.0000 kWh` (`switch_on = false`, `power_w = 0.0 W` on 100% of samples). The indirect `B8` (`hot_water_temp_c`) trace confirms daily evening heating (rises of `+4.2` to `+12.5 K` up to `~43–44 °C`) outside compressor operation. Given the low estimated ROI and lack of plug data, Phase 4f should be deferred until at least 14 days of measurements are collected.
3. **COP physics and calibration — CONSISTENT, BUT A THERMAL ENERGY SQL BUG WAS FOUND:** Active calibration (`estimated_flow_lpm = 16.5`, `glycol_heat_cap_wh_per_l_k = 1.07`, `pump_min_w = 93.0`) yields physically plausible Carnot efficiency: steady-state median $\eta_{\text{Carnot}} = 0.469$ (`vi`) / $0.441$ (`direct`) and overall `eSCOP` ratio $0.398$ (`vi`) — squarely inside the `0.35–0.55` physical band. **However, an inconsistency was found in `storage/repository.py` (`_ENERGY_THERMAL_CARNOT_COLUMNS`):** `thermal_kwh_heating_only` excludes samples with `B2 < B8 - 0.5` (`+10.536 kWh`), while `thermal_kwh_net` includes them, causing `net` to be paradoxically **higher** than `heating_only` on 2 days (`2026-12-30` and `2027-01-02`) and masking `Defrost` losses (`-11.393 kWh`).
4. **Hydraulics, cycling, and `Defrost`:**
   - **Zero real compressor short-cycling:** `0` complete cycles `< 15 min` (`min = 21.25 min`, median `38.13 min`, average `9.2` starts/day). Only `2` short runs (`0.83` and `6.25 min`) were artificially truncated by telemetry outages.
   - **Elevated $\Delta T = B2 - B1$:** median `6.2 K`, with **26.57% of heating runtime at $\Delta T > 7\text{ K}$** (at `>= 55 rps`, median `7.2 K`, `p90 = 7.9 K`). This is consistent at fixed Speed 3 circulation pump (`93 W`) and establishes the baseline for plate heat exchanger fouling tracking.
   - **Frequent `Defrost` despite mild weather (`+5.8 °C`):** `41` true defrost cycles (`D03`, `6.08/day`, `4.21%` of compressor runtime, costing `3.02 kWh_el` + `-11.38 kWh_th`) plus `2` false 1-sample `fan0_only` blips (`25 s`, `D03 = false`). During `Defrost`, the `B3` sensor heats up from the coil to as high as **`40.5 °C`** (`+35.9 °C` error vs. Open-Meteo).
5. **Indoor thermostat (`indoor_thermostat`) and heat-loss regression — INSUFFICIENT DATA:** Coverage is only `15.77 h` (`0` full overlapping days), and the week's daily mean outdoor temperature spread is just **`2.79 K`** (`4.10–6.89 °C`), yielding $R^2 = 0.014$ (pure noise). `0.5 °C` quantization (only `{21.5, 22.0, 22.5}` observed) prevents estimating short-window building thermal inertia.

---

## 1. Data Hygiene, Uptime & Restart Resilience

### 1.1. Time Span and Table Coverage

| Table / Series | Row Count | `min(ts)` UTC (`Europe/Warsaw`) | `max(ts)` UTC (`Europe/Warsaw`) | Nom. / Median Interval | Gaps `> 2×` Nom. | Total Gap Duration |
| :--- | ---: | :--- | :--- | :--- | ---: | ---: |
| `telemetry_fast` | 22,855 | `2026-12-26 19:56:24` (`20:56:24 CET`) | `2027-01-02 13:38:59` (`14:38:59 CET`) | `25 s` / `25.00 s` | **12** (`4` > `300 s`) | `185.94 min` (`3.10 h`) |
| `config_snapshots` | 40 | `2026-12-26 19:56:23` (`20:56:23 CET`) | `2027-01-01 17:01:04` (`18:01:04 CET`) | event-driven (`slow` = `900 s`) | `2` (`poll_diag` slow `> 1800 s`) | `112.19 min` |
| `weather_hourly` (all) | 384 | `2026-12-20 00:00:00` (`01:00:00 CET`) | `2027-01-04 23:00:00` (`01-05 00:00 CET`) | `3600 s` / `3600.0 s` | **0** | `0.00 min` |
| `weather_hourly` (observed) | 326 | `2026-12-20 00:00:00` (`01:00:00 CET`) | `2027-01-02 13:00:00` (`14:00:00 CET`) | `3600 s` / `3600.0 s` | **0** | `0.00 min` |
| `aux` — `indoor_thermostat` | 943 | `2027-01-01 21:52:59` (`22:52:59 CET`) | `2027-01-02 13:39:03` (`14:39:03 CET`) | `60 s` / `60.00 s` | **1** (`0` > `300 s`) | `5.00 min` |
| `aux` — `dhw_heater_plug` | 947 | `2027-01-01 21:53:00` (`22:53:00 CET`) | `2027-01-02 13:39:03` (`14:39:03 CET`) | `60 s` / `60.00 s` | **0** | `0.00 min` |

- `telemetry_fast` spans `161.71 h` (`6.74` days), with `valid_hours = 158.91 h` (**98.27% coverage**; `5` rows with `gap_capped = true`: initial row + 4 gaps `> 300 s`).

### 1.2. Full Gap Inventory (`> 2×` Nominal Interval)

#### `telemetry_fast` (threshold `> 50 s`)

| # | Start UTC (`CET`) | End UTC (`CET`) | Duration | `gap_capped` | Characterization / Cause (from `poll_diagnostics`) |
| ---: | :--- | :--- | ---: | :---: | :--- |
| 1 | `12-27 13:52:16` (`14:52:16`) | `12-27 14:45:27` (`15:45:27`) | **53.19 min** (`3191.3 s`) | `true` | EW11/RS485 communication loss: **107 consecutive errors** (`103` fast, `4` slow; `530× ModbusIOException`, `1× ConnectionException`). |
| 2 | `12-28 17:58:51` (`18:58:51`) | `12-28 18:00:44` (`19:00:44`) | `1.88 min` (`112.9 s`) | `false` | No errors in `poll_diagnostics` — planned `poller` stop (Phase 4a scan session). |
| 3 | `12-28 18:18:39` (`19:18:39`) | `12-28 18:23:36` (`19:23:36`) | `4.95 min` (`296.9 s`) | `false` | No errors in `poll_diagnostics` — maintenance pause just under the `300 s` cap (`0.0072 kVAh`). |
| 4 | `12-28 18:29:51` (`19:29:51`) | `12-28 19:29:51` (`20:29:51`) | **60.00 min** (`3599.9 s`) | `true` | Planned `poller` pause for Phase 4a A/B session and 10-block snapshot deploy (`startup` at `19:45:20 UTC`). |
| 5 | `12-30 16:06:10` (`17:06:10`) | `12-30 16:50:51` (`17:50:51`) | **44.69 min** (`2681.2 s`) | `true` | Planned `poller` pause for Phase 4d A/B recordings (unit switched off via UI `17:04:53–17:53:01 CET`). |
| 6 | `12-30 20:44:31` (`21:44:31`) | `12-30 20:54:54` (`21:54:54`) | **10.38 min** (`622.8 s`) | `true` | **Unplanned restart (PC/router/EW11):** `4.1 min` silence, then **10 errors** (`9` fast, `1` slow; `61× ModbusIOException`) until link recovery. |
| 7 | `12-31 14:02:26` (`15:02:26`) | `12-31 14:03:16` (`15:03:16`) | `0.83 min` (`50.0 s`) | `false` | `1` fast error (`ConnectionException` to `192.168.0.207:502`). |
| 8 | `01-01 08:29:38` (`09:29:38`) | `01-01 08:30:28` (`09:30:28`) | `0.83 min` (`50.0 s`) | `false` | `1` fast error (`ConnectionException`). |
| 9 | `01-01 12:25:28` (`13:25:28`) | `01-01 12:28:48` (`13:28:48`) | `3.33 min` (`200.0 s`) | `false` | `7` consecutive fast errors (`42× ConnectionException` — brief EW11 Wi-Fi/TCP drop). |
| 10 | `01-01 16:45:58` (`17:45:58`) | `01-01 16:49:45` (`17:49:45`) | `3.78 min` (`226.5 s`) | `false` | `9` consecutive errors (`8` fast, `1` slow; `60× ConnectionException`). |
| 11 | `01-02 09:16:04` (`10:16:04`) | `01-02 09:16:54` (`10:16:54`) | `0.83 min` (`50.0 s`) | `false` | `1` fast error (`ConnectionException`). |
| 12 | `01-02 09:18:09` (`10:18:09`) | `01-02 09:19:24` (`10:19:24`) | `1.25 min` (`75.0 s`) | `false` | `2` fast errors (`ConnectionException`). |

#### Other Tables
- `poll_diagnostics` (`slow`, threshold `> 1800 s`): **2 gaps** — `2026-12-28 18:23:35 – 19:29:50 UTC` (`66.25 min`) and `2026-12-30 16:04:53 – 16:50:49 UTC` (`45.94 min`), both matching planned `poller` maintenance pauses.
- `aux_device_readings` (`indoor_thermostat`, threshold `> 120 s`): **1 gap** — `2027-01-02 10:08:03 – 10:13:03 UTC` (`11:08:03 – 11:13:03 CET`, exactly `300.0 s` / `5.00 min`), caused by 4 consecutive `Unexpected Payload from Device` errors.
- `aux_device_readings` (`dhw_heater_plug`) and `weather_hourly`: **0 gaps**.

### 1.3. Error Rates and Latencies (`poll_diagnostics` & `aux_poll_diagnostics`)

| Source / Tier | Total Cycles | OK | Errors | Error Rate | Recovered Retries | Latency med. / p95 / max | Top Error Messages |
| :--- | ---: | ---: | ---: | ---: | ---: | :--- | :--- |
| `poll_diagnostics` / `fast` | 22,987 | 22,855 | 132 | **0.57%** | 15 | `1544.7` / `1585.6` / `35,991 ms` | `ModbusIOException: No response received` (`559` batches), `ConnectionException: Failed to connect 192.168.0.207:502` (`96` batches) |
| `poll_diagnostics` / `slow` | 665 | 659 | 6 | **0.90%** | 0 | `2405.1` / `2423.2` / `70,138 ms` | `ModbusIOException` (`35` batches), `ConnectionException` (`9` batches) |
| `aux` / `indoor_thermostat` | 947 | 943 | 4 | **0.42%** | — | `98.6` / `232.3` / `3103.6 ms` | `Unexpected Payload from Device` after 3 attempts (`4×`) |
| `aux` / `dhw_heater_plug` | 947 | 947 | 0 | **0.00%** | — | `193.2` / `514.2` / `4609.7 ms` | None |

### 1.4. Gap Boundary and Energy Integration Integrity Audit

Every row in `telemetry_fast` was verified against an independent recomputation using `BasisIntegrator(max_gap_s=300.0)`:
- **Exact 1:1 agreement to 6 decimal places:** stored vs. recomputed `total_kwh_vi` = `105.4745` vs. `105.4745 kWh` (diff **`0.000000 kWh`**), `total_kwh_direct` = `111.5616` vs. `111.5616 kWh` (**`0.000000 kWh`**), `valid_hours` = `158.9055` vs. `158.9055 h`.
- **Integrity anomalies:** **`0`** (no uncapped gaps `> 300 s`, no nonzero integrals with `gap_capped = true`, no `interval_s` mismatches, no double counting).
- **Critical restart boundary verification:** Across `12-27 13:52 UTC` (`53.2 min`, `50 rps / 1.3 kW` prior) and `12-28 18:29 UTC` (`60.0 min`, `56.9 rps / 1.7 kW` prior), `max_gap_s = 300 s` set `gap_capped = true` and `valid_hours = 0.0`, preventing phantom `~1.2–1.5 kWh` spikes. The largest uncapped intervals were `12-28 18:18` (`296.9 s`, `0.007 kVAh`) and `01-01 12:25` (`200.0 s`, ramp `30 → 0 rps`, `0.024 kVAh`) — both safely bounded by `max_gap_s`.
- For `dhw_heater_plug` (`integrate_dhw_heater_samples`, `max_gap_s = 300 s`), no gap occurred during heating (`0` gaps `> 120 s`).

---

## 2. DHW Immersion Heater Plug (`dhw_heater_plug`, LSP-16DL) — Phase 4f Verdict

### 2.1. Raw `power_w` Distribution and BL0937 Noise

| `power_w` Band | Samples | Share | Notes |
| :--- | ---: | ---: | :--- |
| `0 W` (exact `0.0 W`) | **947** | **100.0%** | `switch_on = false` on `947/947` samples, `current_ma = 0.0 mA`, `voltage_v` avg `238.4 V` (`224.8–242.3 V`) |
| `(0, 50) W` (noise/standby band) | 0 | 0.0% | Zero samples with `switch_on = true` |
| `[50, 500) W` | 0 | 0.0% | — |
| `>= 500 W` (active heating) | 0 | 0.0% | — |

- **Key observation about the measurement window:** The `aux` worker started at `2027-01-01 22:53:00 CET` and collected `15.77 h` up to `2027-01-02 14:39:03 CET` — **it has not yet spanned a single evening `19:50–21:00 CET` window**.
- **Verification of the `13–18 W` noise band:** With the relay off (`switch_on = false`), both power and current read a rock-steady **`0.0 W` / `0.0 mA`** (`std = 0.0`). This indicates the previously observed `12.9–17.6 W` (`58–95 mA`) baseline is a BL0937 measurement artifact occurring **only while the relay is closed (`switch_on = true`)** after the immersion heater thermostat opens — not a constant 24/7 offset. The `active_power_min_w = 50.0 W` filter remains appropriate for `switch_on = true` tails.
- **Integrated metrics (direct, `15.77 h`):** cycles = **`0`**, active hours = **`0.000 h`**, energy `>= 50 W` = **`0.0000 kWh`**, raw energy `>= 0 W` = **`0.0000 kWh`** (noise diff `0.0000 kWh`), peak power = **`0.0 W`**, compressor overlap = **`0` samples** (`N/A`).

### 2.2. Indirect Full-Week Heater Signature via `B8` (`hot_water_temp_c`)

Since `telemetry_fast` covers 6 complete evenings (`19:30–21:30 CET`), the `2 kW` immersion heater signature is clearly visible on tank sensor `B8`:

| Date (`Europe/Warsaw`) | `B8` start (`19:30`) | `B8` max (`19:30–21:30`) | Rise $\Delta B8$ | `B8` max morning (`05:00–08:30`) |
| :--- | ---: | ---: | ---: | ---: |
| `2026-12-27` | `33.2 °C` | `43.3 °C` | **`+10.4 K`** | `31.8 °C` |
| `2026-12-28` | `39.4 °C` | `43.6 °C` | `+4.2 K` | `33.0 °C` |
| `2026-12-29` | `33.4 °C` | `44.1 °C` | **`+10.7 K`** | `32.4 °C` |
| `2026-12-30` | `30.9 °C` | `43.4 °C` | **`+12.5 K`** | **`38.5 °C`** *(morning CO bleed!)* |
| `2026-12-31` | `31.3 °C` | `35.5 °C` | `+4.2 K` | `33.4 °C` |
| `2027-01-01` | `32.9 °C` | `43.7 °C` | **`+11.8 K`** | `34.0 °C` |

- The immersion heater runs after `TIMER1` shuts the heat pump down (`19:00–19:40 CET`) — **zero overlap with the compressor**.
- The hard upper bound for the `19:50–21:00` schedule (`70 min × 2 kW`) is `<= 2.33 kWh/day` (`<= 16.3 kWh/week`, i.e. at most `~13%` of total electricity), and on days starting warmer (`12-28`, `12-31`) actual runtime is clearly shorter.
- Secondary effect: DHW heat surplus (immersion heater or solar) drives morning/daytime heat bleed from the tank into space heating (`B8 > B2 + 0.5 °C` with pump on) for **`24.47 h`** total during the week (`2.63 h` during compressor operation — most notable on `2026-12-30`, morning `B8 = 38.5 °C`).

### 2.3. Engineering Verdict — Phase 4f (Smart Plug Relay Control)

> **VERDICT: DEFER Phase 4f.**
> 1. **Insufficient empirical plug data (`0` heating cycles in `15.77 h`).** Collect at least `7–14` full days from `dhw_heater_plug` first to measure actual kWh/day, thermostat cutoff timing, and BL0937 noise when `switch_on = true`.
> 2. **Low ROI relative to the heat pump.** Realistic savings from skipping sunny days or trimming the morning `B8 → CO` bleed are `~0.2–0.4 kWh/day` (`~70–150 kWh/year`). Simply avoiding unnecessary circulation pump `standby` runtime (`19.37 h × 93 W = 1.80 kWh/week`) or reducing excessive `Defrost` cycles (`3.02 kWh_el` + `11.38 kWh_th` in 1 week) offers equal or greater savings without adding a Tuya write path.

---

## 3. Heat Pump Hydraulics, Cycling, `Defrost` & `COP` Physics

### 3.1. Active `power_calibration` and Weekly Config Changes

- **Active `power_calibration` row (`id=1`, `name='default'`, updated `2026-12-28 22:05:31 UTC` / `23:05:31 CET`):**
  - `default_comp_model = 'vi'`, `inverter_efficiency = 0.95`, `motor_pf = 0.92`, `inverter_active_overhead_w = 25.0`
  - `pump_min_w = 93.0`, `pump_var_w = 0.0` *(fixed Speed 3 AC pump)*
  - `fan_idle_w = 5.0`, `fan_max_w = 120.0`, `fan_ref_rpm = 800.0`
  - `chassis_heater_w = 0.0`, `crank_heater_w = 40.0`, `backup_heater_w = 3000.0`, `standby_w = 18.0`
  - Thermal constants: `estimated_flow_lpm = 16.5`, `glycol_heat_cap_wh_per_l_k = 1.07` $\Rightarrow k_{\text{th}} = 1.0593\text{ kW/K}$.
- **`control_commands` (`26` commands) and `config_snapshots` (`40` snapshots):**
  - `22` `succeeded`, `2` `dry_run_ok`, `1` `skipped_noop`, `1` `rejected_disabled` (before enabling `SPRSUN_CONTROL_ENABLED=true`) — **0 Modbus write/verification errors**.
  - Notable operational changes during the week:
    - `2026-12-29 22:07 CET` (panel): lowered `U12` Eco curve by `0.8–1.0 °C` (`Y1: 32.1→31.3`, `Y2: 31.3→30.5`, `Y3: 30.6→29.7`, `Y4: 29.9→28.9`).
    - `2026-12-30`–`2027-01-01` (UI): `TIMER1` adjustments (`Thu/Fri OFF 19:00→19:40`, `Fri/Sat ON 05:30/05:00→06:00`), restored `cool_heat_stop_temp_diff = 2.5 °C`, tested `pump_work_mode = 1` (`Demand`, `01-01 16:12–18:01 CET`) and reverted to `0` (`Normal`).
    - **Current Eco curve (`U12`, since `2027-01-01 17:32 CET`):** `(-9.6 → 31.3 °C)`, `(-2.5 → 30.6 °C)`, `(+2.7 → 30.0 °C)`, `(+9.5 → 29.6 °C)`. Active setpoint `active_target_temp_candidate` (`FC03@488`): median `29.6 °C` (`28.9–30.6 °C`). Other settings: `work_mode = Heating`, `cool_heat_temp_diff = 4.0 °C`, `cool_heat_stop_temp_diff = 2.5 °C`, `pid_kp = 5.0 °C`, `pid_integral_s = 200 s`, `fan_mode = EcoMode`, `pump_work_mode = Normal`, `antilegionella_enable = false`.

### 3.2. Outdoor Temperature and `B3` Sensor Bias

| Source / Subset | `N` | `min` | `p10` | Median | Mean | `p90` | `max` |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `weather_hourly` (telemetry span) | 163 h | `1.1 °C` | `2.94 °C` | **`5.80 °C`** | `5.52 °C` | `7.50 °C` | `8.7 °C` |
| `B3` (`outdoor_temp_c`, all) | 22,855 | `-0.5 °C` | `2.20 °C` | **`5.80 °C`** | `5.51 °C` | `7.70 °C` | **`40.5 °C`** |
| Bias `B3 - weather_hourly` (all) | 22,855 | `-3.6 K` | `-1.40 K` | `-0.10 K` | `+0.01 K` | `+1.10 K` | **`+35.9 K`** |
| Bias during `heating` | 8,979 | `-3.6 K` | `-1.60 K` | **`-0.50 K`** | `-0.51 K` | `+0.20 K` | `+31.2 K` |
| Bias during `shutdown` (fan OFF) | 10,709 | `-2.7 K` | `-1.30 K` | `+0.20 K` | `+0.07 K` | `+1.20 K` | `+1.9 K` |
| Bias during `Defrost` | 392 | `-2.9 K` | `-1.40 K` | **`+3.55 K`** | **`+9.87 K`** | **`+29.09 K`** | **`+35.9 K`** |

- **Conclusion:** The near-zero mean bias (`+0.01 K`) is deceptive — two strong physical effects cancel out: (1) fan-driven cooling of `B3` by **`~-0.5 K`** during `heating`, and (2) severe heating of `B3` by the hot outdoor coil during `Defrost` up to **`40.5 °C`** (with a thermal tail spilling into the first minutes of `heating`, `max = +31.2 K`). `weather_hourly` must remain the primary $T_{\text{out}}$ source for correlations and daily averages.

### 3.3. Hydraulics During Active Heating (`heating`, `62.47 h`, `N = 8,979`)

> **Carel FW 2325 naming note (`config/registers.yaml` & `docs/STATUS.md`):** on this unit **`B2` (`outlet_temp_c`) = supply**, **`B1` (`inlet_temp_c`) = return**, so $\Delta T = B2 - B1$.

| Parameter | `min` | `p10` | Median | Mean | `p90` | `p95` | `max` |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Supply `B2` (`outlet_temp_c`) | `17.7 °C` | `32.7 °C` | **`34.9 °C`** | `34.82 °C` | `37.2 °C` | `37.8 °C` | `39.0 °C` |
| Return `B1` (`inlet_temp_c`) | `19.0 °C` | `27.8 °C` | **`29.5 °C`** | `29.19 °C` | `30.5 °C` | `30.8 °C` | `31.3 °C` |
| DHW tank `B8` (`hot_water_temp_c`) | `27.1 °C` | `30.5 °C` | `31.9 °C` | `31.85 °C` | `33.4 °C` | `33.6 °C` | `37.7 °C` |
| $\Delta T = B2 - B1$ (all `heating`) | `-1.3 K` | `3.5 K` | **`6.2 K`** | `5.62 K` | **`7.6 K`** | `7.9 K` | `8.4 K` |
| $\Delta T$ excl. `B8` bleed & 3 min post-`Defrost` (`N=8,234`) | `2.0 K` | `3.6 K` | **`6.3 K`** | `5.80 K` | `7.7 K` | `7.9 K` | `8.4 K` |

- **Extreme $\Delta T$ shares during active heating (`62.47 h`):**
  - **$\Delta T < 2\text{ K}$:** **`2.11%` of runtime** (`1.99%` of samples; `1.34%` at $\Delta T \le 0\text{ K}$) — occurs exclusively during morning `B8` bleed (`488` samples) and post-`Defrost` recovery (`min ΔT = 2.0 K` once excluded).
  - **$\Delta T > 7\text{ K}$:** **`26.57%` of runtime** (`26.63%` of samples; `62.69%` of runtime has $\Delta T > 5\text{ K}$).
- **$\Delta T$ segmented by compressor speed (excluding `B8` bleed):**
  - `< 35 rps` (`N=2,390`): median **`3.7 K`** (`p10 3.3`, `p90 4.2 K`)
  - `35–45 rps` (`N=858`): median **`5.1 K`** (`p10 4.2`, `p90 6.0 K`)
  - `45–55 rps` (`N=1,320`): median **`5.9 K`** (`p10 4.9`, `p90 7.2 K`)
  - `>= 55 rps` (`N=3,923`, 46% of clean heating): median **`7.2 K`** (`p10 6.4`, `p90 7.9`, `max 8.3 K`).
- **Diagnosis:** At fixed `~16.5 L/min` flow (Speed 3 pump, series DHW coil + CO), `>= 55 rps` (`~7.5–8.4 kW_th`) naturally produces $\Delta T = 7.2\text{–}7.9\text{ K}$. This causes no flow alarms or cycling, though it slightly elevates condensing temperature (~1–1.5 K) and should be tracked long-term on the **Fouling ΔT** tab (no mesh strainer or magnetic separator before the monoblock).

### 3.4. Compressor Cycling

| Metric | All Runs (`N=62`) | Complete Runs Excl. Gap-Truncated (`N=60`) |
| :--- | ---: | ---: |
| Starts per day (avg) | **9.20** (`6–14`/full day) | **8.90** |
| Duration: `min` / `p10` / **median** / `p90` / `max` | `0.83` / `25.83` / **`37.50`** / `173.79` / `394.59 min` | **`21.25`** / `25.83` / **`38.13`** / `184.04` / `394.59 min` |
| Short cycles `< 15 min` (count / share) | `2` / `3.23%` | **`0` / `0.00%`** |

- Both runs `< 15 min` (`12-27 14:51–14:52 CET`, `0.83 min` and `12-28 19:23–19:29 CET`, `6.25 min`) ended right at major telemetry outages (`53 min` and `60 min`). **No genuine short-cycling occurs (`0%`).** There were also `0` compressor stops around `Defrost` — the inverter rides through defrost reversals continuously.

### 3.5. `Defrost` Audit

- **Detected episodes (`energy/state.py`):** **`43`** (`6.38/day`, `2.743 h` = **`4.21%`** of compressor runtime — higher than the `2.86%` long-term average since Nov 2024).
- **Signal breakdown (`D03` vs `fan_rpm == 0`):**
  - **`41` true `Defrost` episodes with `D03` active (`FC02@7`):** `6.08/day`, median duration **`3.75 min`** (`p10 2.50`, `p90 5.00`, `max 5.83 min`), `coil_min` down to `-7.9 °C`, `coil_max` `30–32.4 °C`, $\Delta T$ dipping to `-8.8..-11.8 K`.
  - **`2` false 1-sample (`25 s`) `fan0_only` detections (`D03 = false`):** `2026-12-29 07:43:26 CET` (`coil = +4.7 °C`) and `2027-01-01 10:36:18 CET` (`coil = +1.2 °C`) — transient start/stop samples before fan RPM reported.
- **Weather clustering:**
  - `B3` at start: `0.3–7.3 °C` (median **`4.7 °C`**); `weather_hourly`: `2.8–7.9 °C` (median **`5.8 °C`**), `RH = 59–89%` (median **`74%`**), dew spread `T - T_dew = 1.7–7.4 °C` (median `4.2 °C`).
  - `classify_frost_risk()` breakdown: `low`: **25**, `moderate`: 10, `none`: 6, `high`: only 2.
  - **Root cause:** Frequent high compressor speed (`>= 55 rps`) combined with `fan_mode = EcoMode` drives `evaporation_temp_c` down (median **`-2.2 °C`**, `p10 = -4.8 °C`, `min = -10.5 °C`), causing coil frosting even at `+5..+7 °C` ambient.
- **Estimated energy penalty (41 `D03` episodes):**
  - Electricity: **`3.016 kWh`** (`vi`, `2.86%` of total HP electricity) / `3.232 kWh` (`direct`, all 43).
  - Thermal heat extracted from CO loop: **`-11.379 kWh`** (`-11.393 kWh` all 43; `~3.1%` of gross heat delivered).

### 3.6. Code Discrepancy Found: `thermal_kwh_net` vs `thermal_kwh_heating_only`

In `src/sprsun_monitor/storage/repository.py` (`_ENERGY_THERMAL_CARNOT_COLUMNS`), filter definitions diverge:
- `thermal_kwh_heating_only` (`361.500 kWh`) **excludes** samples where `outlet_temp_c < hot_water_temp_c - 0.5` (`B8` tank bleed).
- `thermal_kwh_net` (`360.245 kWh`) **omits** that filter — counting those samples as positive heat while subtracting negative `Defrost` $\Delta T$.

**Exact weekly decomposition (reconciles to `0.001 kWh`):**
- Clean heating (`heating_only_clean`, `58.987 h`): **`+361.500 kWh`**
- Heating with `B2 < B8 - 0.5 °C` (`2.626 h`, `378` samples): **`+10.536 kWh`** *(excluded from `heating_only`, kept in `net`!)*
- `Defrost` (`2.743 h`): **`-11.393 kWh`**
- Heating with $\Delta T \le 0$ (`0.839 h`): **`-0.457 kWh`**
- Heating with `motor_voltage_v == 0` (`0.014 h`): **`+0.058 kWh`**
- **Sum = `360.244 kWh` (`≈ 360.245 kWh` `net`).**

Impact: on days with a warm `B8` tank (`2026-12-30`: bleed `+3.153 kWh` vs `Defrost` `-1.229 kWh`; `2027-01-02`: bleed `+2.299 kWh` vs `Defrost` `-1.468 kWh`), reported `thermal_kwh_net` is **higher than `thermal_kwh_heating_only`**, and the weekly delta (`1.255 kWh`) almost completely hides the real `Defrost` thermal loss (`-11.393 kWh`).

### 3.7. Daily and Overall Energy / Efficiency Table + Carnot Check

| Date (`Europe/Warsaw`) | Cov. | Comp [h] | $T_{\text{wx}}$ / `B3` [°C] | `Defrost` | HP elec `vi` (`dir`) [kWh] | Thermal `net` (`heat`) [kWh] | `eSCOP` `vi` (`dir`) | `COP_Carnot` | $\eta_{\text{Carnot}}$ (`eSCOP` `vi`) | DHW heater [kWh] | Total elec `vi` [kWh] |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `2026-12-26`* | 12.7% | 0.00 | `3.86` / `5.37` | 0 | `0.18` (`0.18`) | `0.00` (`0.00`) | `0.00` | `N/A` | `N/A` | `N/A` | `0.18` |
| `2026-12-27` | 96.3% | 7.75 | `4.75` / `3.74` | 4 | `13.58` (`14.31`) | `44.74` (`45.57`) | `3.30` (`3.13`) | `8.46` | `0.390` | `N/A` | `13.58` |
| `2026-12-28` | 95.8% | 10.40 | `4.76` / `4.30` | 5 | `17.65` (`18.73`) | `60.52` (`62.26`) | `3.43` (`3.23`) | `8.48` | `0.404` | `N/A` | `17.65` |
| `2026-12-29` | 100.0% | 10.49 | `6.11` / `6.20` | 9 | `16.33` (`17.28`) | `58.40` (`58.76`) | `3.58` (`3.38`) | `8.67` | `0.413` | `N/A` | `16.33` |
| `2026-12-30` | 96.2% | 9.42 | `6.80` / `6.79` | 4 | `14.29` (`15.06`) | `50.05` (`48.18`)† | `3.50` (`3.32`) | `8.88` | `0.394` | `N/A` | `14.29` |
| `2026-12-31` | 100.0% | 9.65 | `6.89` / `7.31` | 6 | `15.36` (`16.24`) | `55.32` (`55.91`) | `3.60` (`3.41`) | `8.82` | `0.408` | `N/A` | `15.36` |
| `2027-01-01` | 100.0% | 9.90 | `4.10` / `4.59` | 10 | `16.48` (`17.45`) | `52.28` (`52.67`) | `3.17` (`3.00`) | `8.25` | `0.384` | `0.00`* | `16.48` |
| `2027-01-02`* | 61.1% | 7.57 | `5.20` / `5.65` | 5 | `11.61` (`12.32`) | `38.94` (`38.16`)† | `3.36` (`3.16`) | `8.53` | `0.394` | `0.00`* | `11.61` |
| **TOTAL** | **98.3%** | **65.18** | **`5.52` / `5.51`** | **43** | **`105.48` (`111.56`)** | **`360.25` (`361.50`)** | **`3.42` (`3.23`)** | **`8.59`** | **`0.398`** | **`0.00`*** | **`105.48`** |

*\*Partial days (`12-26`: from `20:56 CET`; `01-02`: until `14:39 CET`); DHW plug monitored only since `01-01 22:53 CET` (`0` evening heating windows). †Days where `net > heating_only` due to the `B8` bleed filter.*

- **Heat pump electricity breakdown (`105.475 kWh` `vi`):** compressor **`89.109 kWh`** (`84.5%`; `direct`: `95.196 kWh`, `+6.8%`), circulation pump **`7.866 kWh`** (`7.5%`, incl. **`1.80 kWh` in `standby`** with compressor off for `19.37 h`), crankcase heater `DO6` **`3.635 kWh`** (`3.4%`, on for `90.9 h`: 100% of `shutdown` + 85% of `standby`), controller standby **`2.860 kWh`** (`2.7%`), fan **`2.004 kWh`** (`1.9%`), chassis/backup heater `0.000 kWh`.
- **Carnot physics sanity check ($\eta_{\text{Carnot}} = \text{COP} / \text{COP}_{\text{Carnot}}$):**
  - **Steady-state `heating` (`N=8,489`, via `evaluate_live_cop`):** `T_cond` median `34.0 °C`, `T_evap` median `-2.2 °C`, `COP_Carnot` median `8.43` (mean `8.59`).
  - System `est_cop_system` (`vi`): median **`3.98`** (`p10 3.50`, `p90 4.43`) $\Rightarrow$ **$\eta_{\text{Carnot}} = 0.469$** (`p10 0.399`, `p90 0.536`).
  - System `est_cop_system` (`direct`): median **`3.74`** $\Rightarrow$ **$\eta_{\text{Carnot}} = 0.441$** (`p10 0.377`, `p90 0.508`).
  - Compressor-only `est_cop_comp` (`vi`): median **`4.39`** $\Rightarrow$ $\eta_{\text{Carnot,comp}} = 0.515$.
  - Overall seasonal (incl. `Defrost`, `standby`, `crank_heater`): `eSCOP / avg_cop_carnot` = **`0.398`** (`vi`) / **`0.376`** (`direct`).
  - **Calibration conclusion:** Both steady-state $\eta_{\text{Carnot}}$ (`0.469`) and overall `eSCOP` (`0.398`) sit **centrally inside the realistic `0.35–0.55` band**. Hitting the `0.45` midpoint under `vi` corresponds to `15.83 L/min` (only `-4%` from `16.5 L/min`; the `0.35–0.55` band spans `12.3–19.4 L/min`). **No flow/glycol calibration drift detected.**

---

## 4. Indoor Temperature Coupling (`indoor_thermostat`, Moes BHT-002)

### 4.1. Coverage, Distribution, and Diurnal Swing (`Europe/Warsaw`)

- **Coverage:** `943` samples spanning `2027-01-01 22:52:59 CET` – `2027-01-02 14:39:03 CET` (**`15.77 h`**, missing hours `15:00–21:59 CET`).
- **`temp_c` and `setpoint_c` distribution:**
  - `temp_c`: `min 21.5 °C`, `p10 21.5 °C`, **median `22.0 °C`** (`mean 21.87 °C`), `p90 22.0 °C`, `max 22.5 °C`.
  - Observed unique values: **only `{21.5, 22.0, 22.5}`** — confirming **`0.5 °C` quantization**.
  - `setpoint_c`: constant **`22.0 °C`** (`100%` of samples).
- **Time share vs. `22.0 °C` setpoint:** above (`22.5 °C`) **`7.65%`**, at setpoint (`22.0 °C`) **`57.91%`**, below (`21.5 °C`) **`34.44%`** (almost entirely overnight `01:52–07:11 CET`).
- **Partial diurnal profile:** cooling from `22.5 °C` (`22:53`) $\to$ `22.0 °C` (`23:09`) $\to$ `21.5 °C` (`01:23–01:52`, overnight HP shutdown) $\to$ recovery to `22.0 °C` at `07:11 CET` (~71 min after `06:00` HP start) $\to$ peak `22.5 °C` (`11:13–14:32 CET`). Observed swing: **`1.0 K`**.
- **`is_heating` (`dps 104`) anomaly:** `switch_on = true` and `is_heating = true` on **100% (`943/943`)** of samples — including when `temp_c = 22.5 °C` (`+0.5 K` above setpoint `22.0 °C`). This suggests either `>= 1.0 °C` BHT-002 hysteresis or different `dps 104` semantics; do not use it as a heat-demand indicator.

### 4.2. Heat-Loss Regression: `(T_indoor - T_outdoor)` vs. Daily Thermal Energy (`kWh_th`)

| Regression Variant | `N` Days | $\Delta T_{\text{out}}$ Spread | $R^2$ | Slope (`W/K`) | Reliability Assessment |
| :--- | ---: | ---: | ---: | ---: | :--- |
| Full overlapping days (`>= 85%` HP & thermostat) | **0** | `N/A` | **`N/A`** | **`N/A`** | **No full overlapping days** (`aux` uptime `15.77 h`). |
| All overlapping days (partial `01-01` and `01-02`) | 2 | `1.10 K` | `1.000`* | `405.7 W/K`* | **Unreliable (degenerate $N=2$):** intercept `-123.2 kWh/day`. |
| All 6 full HP days (`12-27`..`01-01`, fixed $T_{\text{in}}=21\text{ °C}$) | 6 | **`2.79 K`** (`4.10–6.89 °C`) | **`0.0143`** | **`-24.2 ± 100.7 W/K`** | **Insufficient weather variance** — noise-dominated (`residual std 6.41 kWh/d`) plus curve/schedule changes. |

- **Variance and `0.5 °C` quantization assessment:**
  1. **1 week with $\Delta T_{\text{out}} = 2.79\text{ K}$ is completely insufficient** to estimate a trustworthy building heat-loss coefficient ($H_{\text{loss}}$ in `W/K`).
  2. **`0.5 °C` quantization limit:** Overnight cooldown over `~7 h` (`23:09–06:00 CET`) spanned exactly **1 quantization step** (`22.0 → 21.5 °C`, rate `~0.07–0.12 °C/h`). With `±0.25 °C` quantization error on each end, short-window cooling-rate uncertainty is **`50–100%`**. The Moes BHT-002 is fine for comfort monitoring and multi-day mean $T_{\text{in}}$, but **unsuitable** for estimating thermal time constant ($\tau$) from `< 12 h` windows.

---

## 5. Engineering Verdict & Prioritized Next Steps

### Findings Ranked by Impact (Highest First)

#### Priority 1 — Code Fixes & Data Quality (Before Collecting More Weeks)
1. **Fix `thermal_kwh_heating_only` vs. `thermal_kwh_net` discrepancy (`src/sprsun_monitor/storage/repository.py`):** Align the `B8` bleed filter (`outlet_temp_c >= hot_water_temp_c - 0.5`) so `heating_only` does not undercount gross heat by `10.54 kWh` (`2.8%`) or produce days where `net > heating_only` (`12-30`, `01-02`). If the `B8` filter is meant solely to guard instantaneous `COP`, it should not drop energy from `heating_only`.
2. **Filter 1-sample false `Defrost` detections (`fan0_only`):** `2` of `43` episodes were single `25 s` samples with `D03 = false` and `coil > +1 °C`. In `energy/state.py` / SQL, require `D03` (once confirmed on panel) or `>= 2` consecutive samples / `coil_temp_c < 0 °C` for the `fan_rpm == 0` branch.
3. **Verify Moes BHT-002 `dps 104` (`is_heating`) mapping:** Confirm why `dps 104 = true` at `22.5 °C > 22.0 °C` (device hysteresis vs. wrong DPS) before using it in Phase 5 analytics.
4. **EW11 link hygiene:** The `132` failed `fast` cycles (`0.57%`) clustered into `7` brief Wi-Fi/TCP incidents (including the `53 min` outage on `12-27`). Complete open Phase 0 hardening (disable Telnet port 23, change default password, verify Wi-Fi RSSI / static DHCP).

#### Priority 2 — Setpoint Tuning & Verification
5. **Test `pump_work_mode = Demand (1)` or `Interval (2)` instead of `Normal (0)`:** Currently the circulation pump (`93 W`) runs in `standby` with the compressor off for **`19.37 h/week`** (`1.80 kWh/week`, `22.9%` of total pump energy), accelerating `B8` tank bleed into CO. A controlled `Demand` test can save `~1.5–1.8 kWh/week` (`~80–90 kWh/season`).
6. **Evaluate `fan_mode = EcoMode` impact on `Defrost` frequency (`41` cycles = `6.08/day` at `+5.8 °C`):** Compare standard fan mode vs. `EcoMode` on a comparable humid day — higher airflow may raise `evaporation_temp_c` (currently median `-2.2 °C`) and reduce defrosts (`3.02 kWh_el` + `11.38 kWh_th` penalty in 1 week).
7. **Clamp-meter / DIN sub-meter calibration (low urgency):** Hydraulic calibration (`16.5 L/min`, `1.07 Wh/(L·K)`) is already physically sound ($\eta_{\text{Carnot}} = 0.469$ steady-state, `0.398` `eSCOP`) — **no urgent flow change needed**. Opportunistically verify `vi` vs. `direct` (`105.5` vs. `111.6 kWh`, `5.8%` gap) and actual `DO6` crankcase heater draw (`3.64 kWh/week` assuming `40 W`).
8. **Freeze setpoints for 2–3 weeks:** Frequent manual `U12` and `TIMER1` edits in week 1 add noise to the daily energy signature. After an optional one-time `pump_work_mode` test, hold settings constant for a clean Phase 5 baseline.

#### Priority 3 — Roadmap (Direct Answers)

| Question | Answer & Quantitative Rationale |
| :--- | :--- |
| **1. Build Phase 4f now or defer?** | **DEFER.** `dhw_heater_plug` has `15.77 h` of data and `0` captured heating cycles. Even the schedule upper bound (`<= 2.33 kWh/d`, zero compressor overlap) leaves modest potential savings (`~0.2–0.4 kWh/d`). Revisit after `>= 14` full days of plug telemetry (including sunny solar days). |
| **2. Any urgent fixes before collecting more weeks?** | **Code: YES (2 small fixes)** — `net` vs. `heating_only` filter mismatch (`10.54 kWh` `B8` bleed) and 1-sample `fan0_only` `Defrost` filter (+ verify `dps 104` on thermostat). **`COP` calibration: NO** ($\eta_{\text{Carnot}} = 0.469$ is healthy). **Settings:** optional `pump_work_mode` test (`1.80 kWh/week` potential), then freeze. |
| **3. Data prerequisites and highest-value Phase 5 scope?** | **Minimum requirements for $H_{\text{loss}}$ (`W/K`) regression and `U12` recommendations:** (a) **`N >= 21–30` full days** (`>= 90%` coverage across `telemetry_fast`, `weather_hourly`, `indoor_thermostat`), (b) daily mean outdoor temperature spread **`ΔT_out >= 10–12 K`** (including freezing days `< -2 °C`, vs. `2.79 K` now), (c) `>= 14` days of **frozen** `U12`/`TIMER1` settings, (d) for thermal inertia ($\tau$), a separate indoor sensor with `0.1 °C` resolution. **Highest-value Phase 5 scope:** (1) periodic diagnostic reports (fouling ΔT trend at `>= 55 rps`, `Defrost` efficiency, tuned `classify_frost_risk`, `B8` bleed accounting), (2) energy signature & `U12` curve proposals (via 4c modal) once `ΔT_out >= 10 K`, (3) schedule advisor (`TIMER1` / `pump_work_mode` / daytime shift for `0.8` net-metering). |
