# Phase 3.1: UI Simplification, Operating-State Rendering & Telemetry Fixes

*   **Author:** mgt323
*   **Status:** Proposed
*   **Date:** 2026-12-27

---

## Overview

Phase 3 delivered a read-only FastAPI service and zero-build Apache ECharts `5.6.0` web dashboard over TimescaleDB for the **Sprsun Select CGK-025V3L** heat pump (Carel controller, firmware `2325`). Live telemetry collected over 14.8 hours on `2026-12-27` exposed register misidentifications, post-defrost thermal-soak distortion in daily fouling statistics, missing operating-state and Domestic Hot Water (DHW) trend indicators, and visual crowding on the Overview tab.

Phase 3.1 addresses these issues on branch `phase-3.1/ui-deslop-and-telemetry-fixes` (branched off `main`). It updates register metadata and the Dec 27 operational baseline, adds server-side operating-state classification (`heating`, `defrost`, `standby`, `shutdown`) and trailing DHW tank slope, excludes the 3-minute post-defrost recovery tail from daily fouling queries, and simplifies the Overview dashboard while leaving the live `poller` (`RestartCount == 0`) and `timescaledb` containers untouched.

## Domain & Phase 3 Terminology

| Term | Definition in This System |
| :--- | :--- |
| **Probes `B1–B9`** | Carel analog sensors: `B1` (`inlet_temp_c`, return water), `B2` (`outlet_temp_c`, supply water), `B3` (`outdoor_temp_c`, outdoor ambient), `B4` (`discharge_gas_temp_c`), `B5` (`suction_gas_temp_c`), `B6` (`discharge_pressure_bar`), `B7` (`suction_pressure_bar`), `B8` (`hot_water_temp_c`, 300 L DHW tank NTC sensor), and `B9` (`coil_temp_c`, outdoor coil). |
| **HVAC & Carel terms** | **DHW**: Domestic Hot Water tank (`300 L`, upper coil wired in series upstream of space heating). **EEV / EVI**: Electronic Expansion Valve / Enhanced Vapor Injection secondary EEV. **NTC**: Negative Temperature Coefficient probe (`0.1 °C` resolution). **`T_sat(B6)`**: R32 saturation temperature at discharge pressure `B6`. **Power+**: Carel BLDC compressor inverter drive. **`Y3`**: Carel circulation pump output register (`pump_output_pct`, `100%` ON / `0%` OFF). **Circulation Pump Speed 3 (`93 W`)**: Fixed 3-speed AC boiler-room pump operating at constant `93 W` when active. |
| **Digital outputs `D03` / `D05` / `D06`** | Carel `FC02` discrete bits stored in `telemetry_fast.raw_fc02_0_14_mask`: `D03` (`FC02@7`, 4-way reversing valve active during defrost), `D05` (`FC02@9`, basepan/chassis heater), `D06` (`FC02@10`, compressor crankcase heater, `40 W`). `raw_fc02_status_178_186` is a fast-tier `config/registers.yaml` raw block captured into `telemetry_fast.raw_fc02_178_186_mask`. |
| **`VI` vs. `Direct` & `power_calibration`** | Two virtual AC compressor power models evaluated from `power_calibration` constants and pre-integrated `telemetry_fast` trapezoidal basis columns (cumulative run-hours and motor kWh/kVAh deltas enabling retroactive recalibration). `VI` computes $\sqrt{3} \cdot U \cdot I \cdot \cos\varphi$; `Direct` scales `motor_power_kw` (`0.1 kW` steps). |
| **`gap_capped` & `fast_interval_s`** | `fast_interval_s` (`25 s`, stored on `app.state`) is the fast-tier polling cadence. `gap_capped = True` is stored on a `telemetry_fast` row when the gap since the previous sample exceeds `max_gap_s` (`300 s`) or on the first row after a restart. |
| **`resolve_fan_rpm` (`effective_fan_rpm`)** | Helper in `energy/integrator.py` resolving active outdoor fan speed with FW 2325 precedence: `dc_fan2_feedback_rpm` (primary), then `dc_fan1_feedback_rpm`, then `0.0` if either feedback exists, else scaled `fan_output_pct`. |
| **Frontend & test identifiers** | **`FOUC`**: Flash of Un-themed Content on initial page load. **`cutoffMs`**: Sliding window start (`newestMs - windowMs`) used by `mergeTailTelemetry()` to trim aged raw points. **`StubCursor` / `FakeReadRepository`**: Offline unit-test doubles in `tests/test_storage_offline.py` and `tests/test_api.py`. **`sprsun_test`**: Isolated PostgreSQL/TimescaleDB database for opt-in `@pytest.mark.integration` tests. |

## The Problem

Live operation on `2026-12-27` exposed four defects in the Phase 3 monitoring stack:

1. **Outdated and inaccurate register metadata:** `config/registers.yaml` still labels `FC03@208` (`drive_temp_candidate`) as Power+ Drive Temperature (`°C`), whereas Dec 27 telemetry correlates it with **Discharge Superheat (`0.1 K`, `B4 - T_sat(B6)`)**. `FC03@207` (Main EEV), `FC03@309` (Secondary / EVI EEV), and `FC02` bits `0`, `1`, `7`, `8`, `9`, `178`, `179`, `180`, and `183` either carry stale guesses (e.g., `FC02@0` worded as a flow switch when it flipped 25 s before the pump as Unit Power-ON) or lack catalog entries (`FC02@178`, `183`).
2. **Implicit operating state and missing DHW direction:** Neither `/api/v1/live` nor `/api/v1/telemetry` exposes an explicit operating state (`Heating`, `Defrost`, `Standby`, `Shutdown`). Operators must cross-check compressor speed, fan RPM, pump percentage, and `D03` manually to explain temperature or `ΔT` shifts. Similarly, the DHW card shows instantaneous `B8` without its recent rate of change (`°C/h`), hiding whether the tank is warming, stable, or bleeding heat into space heating.
3. **Post-defrost thermal-soak bias in fouling analytics:** During defrost cycles, the `B3` outdoor probe heats to `38.5–40.5 °C` and takes `2.1–2.9 minutes` to cool back to ambient after heating resumes. `ReadOnlyStorageRepository.query_fouling_daily()` currently excludes rows only while the outdoor fan is off (`fan == 0`), so recovery rows immediately after defrost still pass the steady-heating filter and bias daily `avg_outdoor_temp_c` and `median_delta_t_c`.
4. **Crowded Overview layout and mixed chart scales:** The Overview tab currently stacks 6 KPI cards, a temperature chart mixing `°C`, `ΔT / K`, and `bar` on up to three Y-axes alongside a brown `DHW Bleed` shaded area, a power chart mixing `rps` with `unit_status_candidate`, and a 24-bit `FC02` relay timeline. Primary signals (`B2`/`B1`/`B8`/`B3`, `ΔT`, power, and today's `kWh`) are crowded by secondary refrigerant series and 24 discrete relay tracks on desktop (`1440×900`) and mobile (`375×812`).

## Goals

*   **Align register metadata and baseline documentation with Dec 27 telemetry:**
    *   Update `name`, `unit`, and `notes` in `config/registers.yaml` for `FC03@207`, `208` (`K`), `309`, and `FC02@0, 1, 7, 8, 9, 179, 180`; add `FC02@178` and `FC02@183` entries; leave `chassis_heater_w = 0.0` unchanged until clamp-verified and keep `verified: false` until confirmed directly on the physical wall panel.
    *   Maintain full backward compatibility with historical `telemetry_fast.candidates` rows and the running `poller` container (`RestartCount == 0`).
    *   Record the Dec 27 14.8 h baseline (`ΔT` cruise reference bands on Circulation Pump Speed 3, `B3` defrost soak decay, `D06` 100% idle duty `40 W` / `0.45 kWh` overnight, and Dec 27 telemetry-correlated register roles) in `docs/STATUS.md`.
*   **Expose deterministic operating state and DHW slope in the read-only API:**
    *   Implement shared `classify_operating_state` and `compute_dhw_trend_c_per_h` helpers in a dedicated core module (`src/sprsun_monitor/energy/state.py`), keeping `energy/integrator.py` focused strictly on electrical power/kWh math.
    *   Add `operating_state` and a gap-aware 60-minute trailing OLS `dhw_trend_c_per_h` (`°C/h`, 15-minute minimum contiguous span) to `GET /api/v1/live` without running full-day energy scans inside `/api/v1/live`.
    *   Add a columnar `operating_state: list[OperatingState] | None` series inside `TelemetrySeriesPayload` on `GET /api/v1/telemetry` (populated in `raw` mode, `None` in bucketed modes) so the frontend renders state bands without duplicating state logic in JavaScript or adding interval-merging code.
*   **Eliminate post-defrost thermal soak from daily fouling metrics:**
    *   Exclude defrost rows and any row within `3 minutes` after a defrost event inside `query_fouling_daily()`, skipping idle rows before windowing and covering `D03` equalization pauses.
*   **Simplify the Overview tab using zero-dependency native web standards:**
    *   Lead with an explicit `operating_state` pill alongside the freshness pill and 4 primary KPI cards (`Supply / Return & ΔT`, `DHW Tank + trend`, `Outdoor B3 + defrost soak note`, `Instantaneous Power + Today kWh`).
    *   Provide a compact 6-pill live ON/OFF strip and a native `<details>` technical drawer at the top of `#panel-overview` for secondary probes, pressures, superheat (`FC03@208`/`211`), and EEV positions (`FC03@207`/`309`).
    *   Separate Overview charts into 3 synchronized panels (`echarts.connect('telemetry-group')`): single-axis `Temperatures (°C)` with 4 default series and state bands, dedicated `ΔT (K)` chart, and `Power & Modulation (W + rps)`.
    *   Relocate the full `FC02` Discrete Inputs & Relays chart (`stepped` on raw `6h`/`24h`, `duty_cycle %` on bucketed `7d+`, plus the hide-constant toggle) to `Diagnostics & System`.
    *   Apply zero-dependency web standards (`<meta name="color-scheme" content="light dark">` FOUC prevention, ARIA forced-colors-safe tab underlines with activation-on-select keyboard navigation, `.tab-panel[hidden] { display: none; }`, and `clamp()` zoom-safe KPI numerals) while preserving zero external CDN requests, 25 s incremental tail polling, `dataZoom` persistence, and `gap_capped` breaks.
*   **Preserve read-only safety and verify end-to-end:**
    *   Keep zero Modbus write paths (`tests/test_readonly_guard.py`), `GET`-only API routes, and zero schema migrations.
    *   Cover all new backend logic in offline unit tests and the 3-minute post-defrost exclusion in an opt-in `sprsun_test` integration test.
    *   Rebuild and restart only the `api` container and confirm `poller` `RestartCount == 0`.

## Non-Goals

*   **No Phase 4 analytics or control UI:** No interactive `power_calibration` editing, no webhook alerts, and no dead placeholder tab buttons.
*   **No historical refrigerant pressure (`B6`/`B7`) or superheat (`FC03@208`/`211`) time-series charts:** Restricting Chart 1 to a single `°C` axis intentionally removes historical `bar` and `K` refrigerant plots from Overview. Live values remain 1 click away inside `<details>`; multi-axis refrigerant diagnostics are deferred to Phase 4.
*   **No database schema migrations:** `migrations/001_initial_schema.sql` remains untouched.
*   **No `poller` or `timescaledb` restart:** The live 25 s poller continues uninterrupted throughout rollout.
*   **No external CDN scripts, polyfills, or frontend build tooling:** Features requiring CDN polyfills (e.g., `focusgroup`, `popover` polyfills) are excluded.
*   **No change to `chassis_heater_w`:** Remains `0.0` until clamp-meter verification.

## Resolved Design Decisions

*   **`FC03@208` JSONB key stability:** Retain `key: drive_temp_candidate` while updating `name` (`Discharge Superheat (FC03@208)`), `unit: "K"`, and `notes` so historical rows and the un-restarted `poller` stay backward-compatible without dual-key `COALESCE` logic.
*   **Columnar `series.operating_state` instead of interval `state_spans`:** Emit server-classified `operating_state: list[OperatingState] | None` inside `TelemetrySeriesPayload` (`raw` mode only; `None` in bucketed modes). This keeps state classification 100% server-side while letting `mergeTailTelemetry()` reuse its existing generic columnar append/trim loop unchanged and letting `charts.js` derive `defrost`/`shutdown` `markArea` bands and direct `operating_state[dataIndex]` tooltips without interval stitching.

## Critical User Journeys (CUJs)

### CUJ 1: 5-Second Daily Health Check on Desktop or Mobile

*   **Given:** The heat pump is running normally (heating, defrosting, standing by, or shut down overnight) and the user opens `http://<host>:8080` on a phone (`375×812`) or desktop (`1440×900`) in light or dark OS theme.
*   **When:** The Overview tab renders from `/api/v1/metadata`, `/api/v1/live`, `/api/v1/telemetry?preset=24h`, and a local-midnight `/api/v1/energy` request.
*   **Then:**
    *   No light-mode FOUC occurs in dark mode; the header displays the current operating state (`Heating`, `Defrost`, `Standby`, or `Shutdown`) alongside the freshness pill.
    *   4 KPI cards above the tabs show `B2 / B1` + `ΔT (K)`, `B8` + inline `°C/h` trend, `B3` (with `"defrost soak"` note during defrost), and instantaneous `W` + today's local-day `kWh`.
    *   At the top of `#panel-overview`, a 6-pill row shows live ON/OFF status for Compressor, Pump CO, Outdoor Fan, 4-Way Valve (`D03`), Crankcase Heater (`D06`), and Chassis Heater (`D05`), while secondary refrigerant and EEV metrics stay collapsed inside `<details>` until expanded.

### CUJ 2: Reviewing Defrosts, Overnight Shutdowns, and `ΔT` Behavior on Synchronized Charts

*   **Given:** The last 24 hours contain heating cruise, modulation, at least one defrost cycle, and an overnight shutdown (`20:00–05:00`), with active 25 s incremental tail polling.
*   **When:** The user inspects the 3 synchronized Overview charts (`Temperatures °C`, `ΔT K`, `Power & Modulation`), zooms into a defrost or morning restart, and waits for subsequent 25 s updates.
*   **Then:**
    *   Chart 1 displays only `B2`, `B1`, `B8`, and `B3` on a single `°C` axis with light blue `Defrost` and neutral gray `Shutdown` background bands (`markArea`) derived from `series.operating_state` (`heating` and `standby` left unshaded; bands split on `gap_capped = true`), with no brown DHW bleed fill.
    *   Chart 2 shows `ΔT (B2 − B1)` on its own `K` axis, distinguishing `~7 K` heating, `~4 K` modulation, `0 K` standby, and `-9 K` defrost drops aligned to the same bands, with active operating state appended in Chart 1 & Chart 2 axis tooltips.
    *   Incremental 25 s tail merges preserve `dataZoom`, inject `gap_capped` breaks, and append/trim `series.operating_state` through the existing columnar merge loop.

### CUJ 3: Engineering Bit-Correlation and Uncontaminated Fouling Trends

*   **Given:** Multi-day telemetry includes defrost cycles with 2–3 minute `B3` thermal-soak recovery tails and `FC02` relay transitions.
*   **When:** The user switches to `Diagnostics & System` to correlate `FC02` bits (`stepped` on `6h`/`24h` or `duty_cycle %` on `7d+`), or switches to `Fouling ΔT` to inspect daily median `ΔT`.
*   **Then:**
    *   The relocated `FC02` relay chart in `Diagnostics & System` displays updated Dec 27 labels (including `FC02@178` and `FC02@183`), updates its mode badge, and responds to the "Hide constant bits" toggle without affecting Overview zoom or other Diagnostics panels on failure.
    *   `GET /api/v1/fouling` excludes defrost rows and all rows within `3 minutes` after each defrost event so `avg_outdoor_temp_c` and `median_delta_t_c` reflect uncontaminated steady-state heating.

---

## Technical Plan (Architecture)

### System Data Flow

```text
config/registers.yaml ──► api/metadata.py ──────────────────────► GET /api/v1/metadata ─────┐
                                                                                            │
TimescaleDB (read-only pool, 15 s timeout)                                                  │
  ├─ latest row + [ts-60m..ts] B8 scan ──► energy/state.py                                  │
  │    (classify_operating_state,          compute_dhw_trend_c_per_h) ──► GET /api/v1/live  ├──► Static Dashboard
  ├─ raw/bucketed telemetry ─────────────► series.operating_state ──────► GET /api/v1/telemetry  (api/static/)
  ├─ local-midnight energy query ────────► query_energy(bucket="raw") ──► GET /api/v1/energy│     ├─ Hero Pill + 4 KPIs
  └─ pre-filtered 3-min post-defrost CTE ► query_fouling_daily() ───────► GET /api/v1/fouling     ├─ 6 Pills + <details>
                                                                                                  ├─ Overview (3 synced ECharts)
                                                                                                  └─ Diagnostics (+ FC02 chart)
```

### Part A — Register Metadata & Engineering Baseline

1. **`config/registers.yaml` updates (poller-compatible):**
   All existing `key` identifiers remain unchanged so historical `telemetry_fast.candidates` JSONB rows and the un-restarted `poller` continue matching without dual-key SQL rewrites. All Dec 27 telemetry-correlated entries retain `verified: false` per `AGENTS.md` (physical wall-panel confirmation required for `verified: true`).

   | Address | Key (Unchanged / New) | Updated Name | Unit | Notes Summary |
   | :--- | :--- | :--- | :--- | :--- |
   | `FC03@207` | `unknown_eev_or_ctrl_207` | Main EEV Position (FC03@207) | `steps` | `0–480` steps; opens to `480` in defrost (Dec 27 telemetry-correlated). |
   | `FC03@208` | `drive_temp_candidate` | Discharge Superheat (FC03@208) | `K` | Dec 27 telemetry-correlated `0.1 K` discharge superheat (`B4 - T_sat(B6)`), not Power+ drive temperature. JSONB key retained for backward compatibility. |
   | `FC03@309` | `unknown_eev_or_ctrl_309` | Secondary / EVI EEV Position (FC03@309) | `steps` | Vapor-injection EEV; `0` in defrost, tracks `B4` in heating. |
   | `FC02@0` | `di1_flow_switch_candidate` | Unit Enabled / Power-ON Status (FC02@0) | — | Flips 25 s before circulation pump; not a flow switch. |
   | `FC02@1` | `di2_linkage_switch_candidate` | Flow Switch NC / Pump-OFF Flag (FC02@1) | — | Exact inverse of `pump_output_pct > 0`. |
   | `FC02@7` | `do3_four_way_valve_candidate` | Four-Way Reversing Valve / Defrost (D03) | — | Active (`1`) during defrost. |
   | `FC02@8` | `do4_pump_candidate` | Circulation Pump Relay (D04) | — | Active (`1`) with circulation pump (`Y3 = 100%`). |
   | `FC02@9` | `do5_chassis_heater_candidate` | Chassis / Basepan Heater (D05) | — | Unit-ON and temperature-gated; `chassis_heater_w` stays `0.0` until clamp-verified. |
   | `FC02@178` | `di_status_178_pump_mirror_candidate` *(new)* | Pump Active / Flow-Confirmed Mirror (FC02@178) | — | Mirrors active circulation pump (`D04`). |
   | `FC02@179` | `di_status_179_run_candidate` | Compressor Run Status (FC02@179) | — | Exact inverse of crankcase heater (`D06`). |
   | `FC02@180` | `di_status_180_run_candidate` | Outdoor Fan / Heating Run Status (FC02@180) | — | Active during heating run with outdoor fan. |
   | `FC02@183` | `di_status_183_power_on_mirror_candidate` *(new)* | Unit Power-ON Status Mirror (FC02@183) | — | Mirrors `FC02@0` unit power-ON state. |

   Adding `FC02@178` and `FC02@183` (`data_type: bool`, `group: states_di`, `poll_tier: fast`, `verified: false`, `source: live-diff-candidate`) increases unverified entries in `config/registers.yaml` from `21` to `23` and lets `api/metadata.py` emit descriptive labels automatically instead of synthetic `FC02@178`/`FC02@183` fallbacks. Because `raw_fc02_status_178_186` already captures `178..186` in the running `poller`, no poller restart is needed.

2. **`docs/STATUS.md` engineering journal update:**
   Update Section 1 branch/status and prepend a Dec 27 14.8 h baseline entry to Section 5 recording:
   *   Circulation Pump Speed 3 (`93 W`) steady-cruise `ΔT` fouling baseline: `7.1 °C` at `60 rps / B3 ≈ 5.5 °C`, `6.7 °C` at `65 rps / B3 ≈ 3.6 °C`, and `4.7 °C` at `< 55 rps` modulated load.
   *   `B3` outdoor probe thermal soak during defrost: spikes to `38.5–40.5 °C` with a `2.1–2.9 min` post-defrost cooling tail.
   *   `D06` crankcase heater `100%` idle duty (`40 W`, `0.45 kWh` overnight) and Dec 27 telemetry-correlated register roles (`FC03@208/207/309`, `FC02@0/1/7/8/9/178/179/180/183`; `verified: false` retained pending physical wall-panel confirmation).

### Part B — Backend State Classification, DHW Trend & Post-Defrost Fouling Filter

1. **Dedicated core module `src/sprsun_monitor/energy/state.py`:**
   Keeps `energy/integrator.py` focused strictly on electrical power/kWh math while staying decoupled from `api/` and `cli/` for Phase 4 `analytics/`.
   *   `OperatingState = Literal["heating", "defrost", "standby", "shutdown"]`
   *   `FC02_D03_DEFROST_BIT = 7` (shared constant imported by both `energy/state.py` and `storage/read_repository.py`, noting physical-panel verification dependency).
   *   `classify_operating_state(comp_act_speed_rps: float | None, fan_rpm: float | None, pump_output_pct: float | None, raw_fc02_0_14_mask: int | None) -> OperatingState`:
       *   Coerces `None` on `comp_act_speed_rps`, `fan_rpm`, and `pump_output_pct` to `0.0`; evaluates `d03_active = bool(raw_fc02_0_14_mask & (1 << FC02_D03_DEFROST_BIT))` when mask is not `None`, else `False`.
       *   Returns `"defrost"` when `comp > 0.0` and (`fan == 0.0` or `d03_active`), `"heating"` when `comp > 0.0` otherwise, `"standby"` when `comp == 0.0` and `pump > 0.0`, and `"shutdown"` when both are `0.0`.
       *   **Compressor-active predicate note:** Intentionally checks `comp_act_speed_rps > 0` (mechanical rotation) rather than `is_compressor_active()`'s `motor_voltage_v > 0` guard, which exists specifically to suppress the `~0.2 A` inverter idle current offset in electrical kWh integration.
   *   `compute_dhw_trend_c_per_h(samples: Sequence[tuple[datetime, float | None, bool]], *, min_span_s: float = 900.0) -> float | None`:
       *   Isolates the latest contiguous tail ending at `latest_ts` by stopping at any `gap_capped = True` discontinuity, drops `None` readings, requires at least 2 points spanning `>= min_span_s` (`15 min`), and returns the Ordinary Least Squares (OLS) linear slope (`°C/h`) to suppress `0.1 °C` NTC endpoint quantization noise.

2. **Storage queries in `src/sprsun_monitor/storage/read_repository.py`:**
   *   Add `fetch_dhw_trend_samples(end_ts: datetime, *, window_minutes: int = 60) -> list[tuple[datetime, float | None, bool]]`: bounded index scan over `[end_ts - 60 min, end_ts]` (~145 rows at 25 s cadence).
   *   Update `query_fouling_daily(...)` to a two-stage CTE using `FC02_D03_DEFROST_BIT`:
       *   `windowed` CTE scans `[start_utc - 3 minutes, end_utc)` pre-filtered by `comp_act_speed_rps > 0 OR (COALESCE(raw_fc02_0_14_mask, 0) & (1 << 7)) <> 0` (skipping overnight shutdown and standby rows before windowing while retaining every defrost and steady-heating row) and evaluates:
           ```sql
           BOOL_OR(
               (COALESCE(raw_fc02_0_14_mask, 0) & (1 << 7)) <> 0
               OR (
                   comp_act_speed_rps > 0
                   AND (
                       CASE
                           WHEN dc_fan2_feedback_rpm IS NOT NULL OR dc_fan1_feedback_rpm IS NOT NULL
                           THEN COALESCE(NULLIF(dc_fan2_feedback_rpm, 0), dc_fan1_feedback_rpm, 0)
                           ELSE COALESCE(fan_output_pct, 0)
                       END
                   ) = 0
               )
           ) OVER (
               ORDER BY ts
               RANGE BETWEEN INTERVAL '3 minutes' PRECEDING AND CURRENT ROW
           ) AS recent_defrost
           ```
       *   `steady` CTE filters `ts >= start_utc AND ts < end_utc AND NOT COALESCE(recent_defrost, FALSE)` plus all existing steady-heating predicates. Triggering on `D03 <> 0` directly prevents compressor-off equalization pauses from shrinking the 3-minute post-defrost mask below the observed `2.1–2.9 min` `B3` cooling tail, and the `CASE` expression matches `resolve_fan_rpm()` `NULL` fallback semantics.

3. **API schema and route extensions (`api/schemas.py`, `api/routes.py`):**
   *   `LiveResponse`: adds `operating_state: OperatingState | None = None` and `dhw_trend_c_per_h: float | None = None` (both `None` when `has_data = False`).
   *   `TelemetrySeriesPayload`: adds `operating_state: list[OperatingState] | None = None`. Populated per-row in `raw` mode via `classify_operating_state(...)`; set to `None` in bucketed modes (`5m`/`15m`/`1h`/`1d`).

### Part C — Dashboard UI Simplification & Native Web Patterns (`api/static/`)

1. **Theme, Layout & Tab Accessibility (`index.html`, `styles.css`, `app.js`):**
   *   Add `<meta name="color-scheme" content="light dark">` in `<head>` to prevent light-mode FOUC on dark OS themes.
   *   Keep the existing `:root { color-scheme: light dark; }` + `@media (prefers-color-scheme: dark)` token block and add only the 4 semantic operating-state token sets (`heating`, `defrost`, `standby`, `shutdown`) and `accent-color` (no duplicate `light-dark()` syntax, no `container-type: inline-size` on full-width `.kpi-strip`/`.panel-header`). Use `clamp()` (`max <= 2.5× min`) for WCAG-zoom-safe KPI numerals.
   *   Upgrade the tab bar (`Overview | Energy | Fouling ΔT | Diagnostics & System`) to a single scrollable horizontal row with forced-colors-safe `[aria-selected="true"]::after` `border-block-end` underlines, initial `hidden` attribute on inactive panels (guarded by `.tab-panel[hidden] { display: none; }`), and ARIA selection-by-activation keyboard navigation (`ArrowLeft`/`ArrowRight`/`Home`/`End` roving `tabindex`; `Enter`/`Space`/click activates and scrolls tab into view) so arrowing across tabs does not trigger unnecessary API requests.

2. **Hero Bar, 4 KPI Cards, 6-Pill Strip & Native `<details>` Drawer:**
   *   **Header Status Cluster:** Displays `operating_state` pill (`Heating`, `Defrost`, `Standby`, `Shutdown`, or `Offline`), freshness pill (`Live • 12s ago` / `Stale • 2m ago`), and timezone pill.
   *   **4 Primary KPI Cards (above `.tabs`):** (1) *Supply / Return & ΔT* (`B2 / B1` °C + `ΔT` K), (2) *DHW Tank (`B8`)* (`B8` °C + signed `dhw_trend_c_per_h` + active-circulation tank-bleed highlight when `pump_output_pct > 0` and `B8 - B2 > 0.5 °C`), (3) *Outdoor (`B3`)* (`B3` °C + `"defrost soak"` note during defrost, else `Coil B9`), and (4) *Power & Today* (instantaneous total `W` + today's local-day `kWh`).
   *   **Local-Day `Today kWh` Fetch (`app.js`, `api.js`):** Queries `/api/v1/energy` with `bucket=raw` (unbucketed single totals row), `start=<local_midnight>`, `model`, and `tz` (omitting `end`, which defaults to server `now_fn()`) on a dedicated `"today-energy"` abort slot. Anchors today's local date in `state.tz` from server `live.ts` when `live?.has_data && !live.is_stale` (falling back to client `new Date()` otherwise) to avoid browser/server clock skew at midnight. Refreshes on load, model toggle, manual refresh, and a 5-minute cadence gated on `!state.paused && document.visibilityState === "visible"` (refreshing on resume if `>= 5 min` elapsed). Displays `0.00 kWh` on HTTP `422` (`start >= end` at exact midnight) and `—` on non-`422` errors without triggering the global error banner.
   *   **6-Pill Live ON/OFF Strip & Native `<details>` Technical Drawer (top of `#panel-overview`):**
       *   6 live pills: `Compressor (<rps> rps)`, `Pump CO (<pump_w> W)`, `Outdoor Fan (<rpm> rpm)`, `4-Way Valve / Defrost (D03)`, `Crankcase Heater (D06)`, and `Chassis Heater (D05)`.
       *   Plain native `<details class="tech-drawer">` (starts closed, plain-text `<summary>` with leading rotating chevron, no experimental `::details-content`/`interpolate-size` clipping risk) displaying `B4`, `B5`, `B6`, `B7`, `B9`, `Evaporation Temp`, `Suction Superheat (FC03@211)`, `Discharge Superheat (FC03@208)` (`K`), `Main EEV (FC03@207)` (`steps`), `Secondary / EVI EEV (FC03@309)` (`steps`), `Unit Status (FC03@217)`, and component power breakdown.

3. **3 Synchronized Overview Charts & Relocated Diagnostics Relay Timeline (`charts.js`, `app.js`):**
   *   **Overview Group (`echarts.connect('telemetry-group')`):** Connects `temps`, `deltaT`, and `power` (detaching `relays`).
   *   **Chart 1 — Temperatures (`°C`, single Y-axis):** 4 default series (`B2`, `B1`, `B8`, `B3`); removes brown `DHW Bleed` fill, pressures, and superheat series; opt-in toggle adds `B9`, `B4`, `B5`, and `Evaporation` on the same `°C` axis. Background `markArea` bands are built in `charts.js` from `series.operating_state` for `"defrost"` (light blue) and `"shutdown"` (neutral gray) only (`"heating"` and `"standby"` unshaded), breaking bands whenever `gap_capped[i] === true`.
   *   **Chart 2 — `ΔT (B2 − B1)` (`K`, dedicated Y-axis):** Single `K` axis with `0 K` reference line, the same `defrost`/`shutdown` `markArea` bands, and `B8 − B2` hidden by default via `legend.selected`. Both Chart 1 and Chart 2 axis `tooltip.formatter` callbacks read `series.operating_state[dataIndex]` directly to display active operating state in the tooltip.
   *   **Chart 3 — Power & Modulation:** Stacked component `W` (left axis) + compressor speed `rps` (right axis), hiding `unit_status_candidate` (raw mode) by default via `legend.selected` keyed by its computed `labelForSeries(...)` name.
   *   **Incremental 25 s Tail Merge:** `mergeTailTelemetry()` reuses its existing generic columnar append/trim loop unchanged for `series.operating_state`, preserving `dataZoom` and synthetic `[ts_ms - 1, null]` `gap_capped` breaks.
   *   **Relocated `FC02` Relay Timeline (`Diagnostics & System`):** Moved into `#panel-diagnostics` with its own independent `dataZoom` slider (isolated from Overview `this._userZoom`), `#toggle-hide-constant` rebound to `charts.renderRelays(...)`, `#relays-mode-badge` updated from `fetchDiagnosticsTab()`, `api.abort("diagnostics-relays")` in `loadActiveTab()`, `state.telemetryCacheKey` keyed on window + resolution + `tz` (excluding `model`), `resolution: "auto"` when explicit `raw` exceeds span caps, and fetch isolation via `.catch()` / `Promise.allSettled` so a relay fetch error never blanks diagnostics, snapshots, or calibration.

---

## Alternatives Considered

### Alternative A: Rename `FC03@208` JSONB Key (`drive_temp_candidate` → `discharge_superheat_k`) with Dual-Key `COALESCE`

*   **Pros:** New `telemetry_fast.candidates` rows would carry a self-describing JSONB key matching its physical meaning.
*   **Cons:** Because the live `poller` container is not restarted (`RestartCount == 0`), it continues writing `drive_temp_candidate` until a future poller rollout, forcing dual-key `COALESCE`/fallback handling across `metadata.py`, `routes.py`, `schemas.py`, `charts.js`, `app.js`, and tests for zero user-visible gain.
*   **Reason for Rejection:** Keeping `key: drive_temp_candidate` stable while updating `name` (`Discharge Superheat (FC03@208)`), `unit: "K"`, and `notes` preserves backward compatibility across historical rows and the running `poller`.

### Alternative B: Compute `dhw_trend_c_per_h` via SQL `REGR_SLOPE` or Simple Two-Point Endpoint Difference

*   **Pros:** PostgreSQL `REGR_SLOPE` aggregates to one scalar row in SQL; a two-point `(last - first) / dt` formula takes minimal arithmetic.
*   **Cons:** Plain `REGR_SLOPE` averages across `gap_capped = TRUE` poller outages unless wrapped in a gaps-and-islands CTE and cannot be executed meaningfully against offline `StubCursor` tests. A two-point difference amplifies `0.1 °C` NTC quantization steps (up to `±0.4 °C/h` error across a 15-minute span).
*   **Reason for Rejection:** Fetching at most ~145 `(ts, hot_water_temp_c, gap_capped)` tuples via an index scan and computing a gap-isolated OLS slope in pure Python enforces contiguous coverage, suppresses quantization noise, and is directly unit-testable offline.

### Alternative C: Embed Today's Local-Day `kWh` Inside `GET /api/v1/live`

*   **Pros:** Eliminates one client HTTP call on initial dashboard load.
*   **Cons:** `/api/v1/live` executes every 25 seconds; adding a full-day `telemetry_fast` energy scan bloats live-poll DB work and couples `/api/v1/live` to local timezone bucketing.
*   **Reason for Rejection:** Keep `/api/v1/live` lightweight and fetch today's `kWh` separately via `/api/v1/energy?start=<local_midnight>&bucket=raw&model=<model>&tz=<tz>` on load, model toggle, manual refresh, and a 5-minute cadence.

### Alternative D: Emit Server Pre-Merged `state_spans` Intervals (or Classify States in Client JS)

*   **Pros:** Server `state_spans` avoids scanning per-row states in `charts.js`; client JS classification avoids adding any field to `TelemetryResponse`.
*   **Cons:** Client JS classification duplicates `classify_operating_state` logic across Python and JavaScript. Server pre-merged `state_spans` introduces an interval data model alongside strictly columnar `TelemetryResponse`, forcing bespoke interval-stitching, synthetic `+25 s` tail-extension undoing, and `cutoffMs` clamping inside `mergeTailTelemetry()` (risking duplicate overlapping `markArea` boxes or bridging `gap_capped` outages).
*   **Reason for Rejection:** Emitting columnar `series.operating_state` in `raw` mode keeps classification 100% server-side, compresses well under `GZipMiddleware`, reuses `mergeTailTelemetry()`'s existing columnar loop unchanged, and lets `charts.js` render `markArea` bands and direct `operating_state[dataIndex]` tooltips cleanly.

### Alternative E: Adopt Polyfilled or Experimental Web UI Features (`focusgroup`, `popover` Polyfills, Duplicate `light-dark()`, Container Queries, `::details-content` Slide)

*   **Pros:** Declarative roving focus (`focusgroup`), find-in-page across inactive tabs (`hidden="until-found"`), and animated `<details>` disclosure.
*   **Cons:** `focusgroup`/`popover` polyfills require external CDNs or a bundler (violating the zero-CDN offline LAN rule); `hidden="until-found"` conflicts with lazy-fetched ECharts `<canvas>` panels; `light-dark()` alongside `@media (prefers-color-scheme: dark)` duplicates every token; `container-type: inline-size` on full-width `.kpi-strip`/`.panel-header` adds layout containment with no variable-width sidebar use case; `::details-content`/`interpolate-size` adds clipping risk where unsupported.
*   **Reason for Rejection:** Adopt only minimal, zero-dependency standards (`<meta name="color-scheme">`, existing `@media` dark tokens, plain native `<details>`, ARIA forced-colors-safe tabs with activation-on-select, `.tab-panel[hidden]`, `clamp()` KPI numerals).

---

## Risks & Mitigations

*   **180-day fouling query latency:** Even after pre-filtering `windowed` to active compressor or `D03` rows (skipping overnight shutdown/standby rows), a 180-day season scans ~250k–350k rows (out of ~622k total rows at 25 s cadence). **Mitigation:** Verify execution plan and runtime against `sprsun_test` / live read-only query via `EXPLAIN ANALYZE` against the `15000 ms` `statement_timeout` target.
*   **Unverified `FC02@7` (`D03`) bit dependency:** `FC02@7` remains `verified: false` pending physical panel confirmation while used in `classify_operating_state` and `query_fouling_daily()`. **Mitigation:** Centralize bit `7` as `FC02_D03_DEFROST_BIT` in `energy/state.py` (imported by `read_repository.py`); defrost detection also triggers on `fan_rpm == 0` when compressor runs, providing redundancy.
*   **Browser/server clock skew at local midnight (`Today kWh`):** A browser clock leading server `now_fn()` yields `start >= end` (`422`). **Mitigation:** Anchor today's local date to server `live.ts` when fresh, display `0.00 kWh` on `422`, and display `—` on `503`/`504`/network failures without showing the global error banner.
*   **Historical pressure (`B6`/`B7`) & superheat (`FC03@208`/`211`) chart removal:** Restricting Overview Chart 1 to `°C` removes historical `bar`/`K` refrigerant plots. **Mitigation:** Keep live values accessible inside `<details class="tech-drawer">` and preserve all columns on `/api/v1/telemetry` so Phase 4 can add a dedicated refrigerant diagnostics view with zero backend changes.
*   **60-minute DHW OLS slope lag & `get_live()` pool checkouts:** A 60-minute OLS window trades ~20–30 min transition lag (e.g., at `19:50` immersion start or `05:00` morning bleed) for immunity to `0.1 °C` NTC quantization jitter; `get_live()` uses 4 short sequential pool checkouts against `pool_max_size = 6` (acceptable for 1–2 LAN users; can consolidate onto one checkout if concurrency grows).

---

## Non-Functional Requirements

### Strict Safety & Compatibility Rules

*   **Zero Schema Migrations:** Do NOT modify `migrations/001_initial_schema.sql` (preserves the applied migration checksum in `schema_migrations`).
*   **Live Container Safety:** `timescaledb` and `poller` are actively collecting live telemetry. NEVER run `docker compose down`, `docker compose restart`, unscoped `docker compose up -d --build`, or any live Modbus command against Elfin-EW11. Deploy ONLY with `docker compose build api; if ($?) { docker compose up -d api }` and confirm `poller` `RestartCount == 0`.
*   **Read-Only Guarantees:** Preserve `GET`-only API routes (`test_api_routes_are_strictly_get_only`), PostgreSQL `default_transaction_read_only = on` on `ReadOnlyStorageRepository`, and zero Modbus writes in `src/` (`tests/test_readonly_guard.py`). Run opt-in integration tests strictly against the isolated `sprsun_test` database.
*   **Poller Compatibility (`poller/service.py` routing):**
    *   `TwoTierPoller.run_fast_cycle()` (`src/sprsun_monitor/poller/service.py`) routes `FC03`/`FC04` registers into `telemetry_fast.candidates` JSONB **only** when `verified: false`; flipping `FC03@207`, `208`, or `309` to `verified: true` without adding typed DB columns would silently drop them on a future `poller` restart. All Dec 27 correlated entries therefore remain `verified: false`.
    *   All existing key names (`drive_temp_candidate`, `do4_pump_candidate`, `do5_chassis_heater_candidate`, etc.) remain unchanged so neither historical rows, the running `poller`, nor future `PowerSample` lookups break.
    *   Adding `FC02@178` and `FC02@183` (`poll_tier: fast`, `verified: false`) falls inside the existing `raw_fc02_status_178_186` (`start: 178, count: 9`) raw block, producing 0 extra Modbus requests and identical `raw_fc02_178_186_mask` bits on any future `poller` restart.

### Performance & Rollout Targets

*   **Performance & Latency Targets:**
    *   `GET /api/v1/live` adds one bounded index scan over `[ts - 60 min, ts]` (~145 rows at 25 s cadence; target `< 5 ms` on SSD/warm cache) and never executes full-day energy aggregation.
    *   `Today kWh` runs on a 5-minute client cadence on a separate abort slot, paused when hidden or paused.
    *   `query_fouling_daily()` pre-filters idle rows before windowing; target well below the `15000 ms` `statement_timeout` over a 180-day season (~250k–350k active rows out of ~622k total), verified via `EXPLAIN ANALYZE`.
*   **Rollout & Rollback:**
    *   Zero SQL schema migrations; `timescaledb` and `poller` stay running with `poller` `RestartCount == 0`.
    *   Deployment is scoped strictly to `docker compose build api` and `docker compose up -d api`.
    *   Rollback checks out the previous commit on `main` and rebuilds/restarts `api`.

---

## Additional Resources

*   [Phase 3 Visualization & Query Layer Design](./phase3_visualization_query_layer.md)
*   [Project Status & Engineering Journal](../STATUS.md)
*   [FW 2325 Register Catalog](../../config/registers.yaml)

## Future Improvements

*   **Phase 4 Calibration, Refrigerant & Analytics Views:** Add a fifth tab (`Calibration / Control`) for interactive `power_calibration` tuning, glycol-adjusted thermal/COP estimation, dedicated historical refrigerant pressure (`B6`/`B7`) & superheat (`FC03@208`/`211`) plots, and automated cycling/defrost/fouling diagnostic reports reusing `energy/state.py`.
*   **Clamp-Meter Verification of `D05`:** Once `FC02@9` (`D05`) basepan heater draw is clamp-verified, update `power_calibration.chassis_heater_w` from `0.0` to measured wattage without modifying historical basis columns.

---

## Detailed Implementation Plan

### Branch Prerequisite

Before Commit 1, verify `main` is at `15ac2c5`, then rename and check out the target branch using explicit two-argument syntax:

```powershell
git branch -m phase-3.1/ui-deslop-and-telemetry-fixe phase-3.1/ui-deslop-and-telemetry-fixes; if ($?) { git checkout phase-3.1/ui-deslop-and-telemetry-fixes }
```

### Target Files to Create/Modify (15 Files Across 4 Atomic Commits)

Every commit must report 0 lint errors and pass all unit tests (`uv run ruff check src tests; if ($?) { uv run pytest -v }`).

#### Commit 1 — `docs(config): update FW 2325 register metadata and Dec 27 baseline`

1. **[registers.yaml](../../config/registers.yaml) (Modify)**
   *   **Type / Scope:** Device Register Catalog (YAML)
   *   **Rationale & Changes:** Align register names, units, and notes with Dec 27 telemetry while keeping existing keys and `verified: false` for backward compatibility with historical TimescaleDB rows without restarting `poller`:
       *   Update `FC03@208` (`key: drive_temp_candidate`): `name: "Discharge Superheat (FC03@208)"`, `unit: "K"`, and `notes` stating it is Dec 27 telemetry-correlated `0.1 K` discharge superheat (`B4 - T_sat(B6)`), not Power+ drive temperature (`verified: false` retained pending physical panel confirmation; JSONB key retained for backward compatibility).
       *   Update `FC03@207` (`unknown_eev_or_ctrl_207`, `unit: "steps"`), `FC03@309` (`unknown_eev_or_ctrl_309`, `unit: "steps"`), `FC02@0` (`di1_flow_switch_candidate`, remove `"flow switch"` wording), `FC02@1` (`di2_linkage_switch_candidate`), `FC02@7` (`do3_four_way_valve_candidate`), `FC02@8` (`do4_pump_candidate`), `FC02@9` (`do5_chassis_heater_candidate`), `FC02@179` (`di_status_179_run_candidate`), and `FC02@180` (`di_status_180_run_candidate`) using the exact `name` and `notes` values in the Part A table.
       *   Add `FC02@178` (`key: di_status_178_pump_mirror_candidate`, `name: "Pump Active / Flow-Confirmed Mirror (FC02@178)"`, `fc: 2`, `address: 178`, `data_type: bool`, `group: states_di`, `poll_tier: fast`, `verified: false`, `source: live-diff-candidate`) and `FC02@183` (`key: di_status_183_power_on_mirror_candidate`, `name: "Unit Power-ON Status Mirror (FC02@183)"`, `fc: 2`, `address: 183`, `data_type: bool`, `group: states_di`, `poll_tier: fast`, `verified: false`, `source: live-diff-candidate`).

2. **[STATUS.md](../STATUS.md) (Modify)**
   *   **Type / Scope:** Engineering Journal & Operational Baseline (Markdown)
   *   **Rationale & Changes:** Update Section 1 active branch/status and prepend a Dec 27 14.8 h baseline entry to Section 5 recording Circulation Pump Speed 3 (`93 W`) steady-cruise `ΔT` points (`7.1 °C` at `60 rps / B3 ≈ 5.5 °C`, `6.7 °C` at `65 rps / B3 ≈ 3.6 °C`, `4.7 °C` at `< 55 rps`), `B3` defrost thermal soak (`38.5–40.5 °C`, `2.1–2.9 min` decay), `D06` 100% idle duty (`40 W`, `0.45 kWh` overnight), and Dec 27 telemetry-correlated register roles (`verified: false` pending panel confirmation).

3. **[test_schema_and_importer.py](../../tests/test_schema_and_importer.py) (Modify)**
   *   **Type / Scope:** Offline Register Schema Validation Test
   *   **Rationale & Changes:** Update `len(unverified)` from `21` to `23` and add exact assertions: `FC03@208` has `unit == "K"`, `FC02@0` `name.lower()` does not contain `"flow switch"`, and `FC02@178` / `FC02@183` load with `poll_tier == PollTier.FAST`, `verified is False`, `data_type == DataType.BOOL`, and non-empty `name`.

#### Commit 2 — `feat(api): add operating state, DHW trend, and post-defrost fouling filter`

4. **[state.py](../../src/sprsun_monitor/energy/state.py) (Create)**
   *   **Type / Scope:** Core Telemetry State & Trend Module (Python)
   *   **Rationale & Changes:** Keep `energy/integrator.py` focused strictly on electrical power/kWh math while providing decoupled core helpers for `api/` and Phase 4 `analytics/`:
       *   Define `OperatingState = Literal["heating", "defrost", "standby", "shutdown"]` and `FC02_D03_DEFROST_BIT = 7`.
       *   Implement `classify_operating_state(comp_act_speed_rps: float | None, fan_rpm: float | None, pump_output_pct: float | None, raw_fc02_0_14_mask: int | None) -> OperatingState`, coercing `None` to `0.0` on all three numeric parameters (`comp_act_speed_rps`, `fan_rpm`, `pump_output_pct`).
       *   Implement `compute_dhw_trend_c_per_h(samples: Sequence[tuple[datetime, float | None, bool]], *, min_span_s: float = 900.0) -> float | None`: walk backward from the latest sample, stopping once a row with `gap_capped = True` is included as the contiguous run start; filter out `None` temperatures; require `>= 2` points spanning `>= min_span_s`; return OLS slope (`°C/h`) rounded to 2 decimals.

5. **[read_repository.py](../../src/sprsun_monitor/storage/read_repository.py) (Modify)**
   *   **Type / Scope:** Read-Only TimescaleDB Repository (Python / SQL)
   *   **Rationale & Changes:**
       *   Import `FC02_D03_DEFROST_BIT` from `sprsun_monitor.energy.state`.
       *   Add `fetch_dhw_trend_samples(end_ts: datetime, *, window_minutes: int = 60) -> list[tuple[datetime, float | None, bool]]` running `SELECT ts, hot_water_temp_c, gap_capped FROM telemetry_fast WHERE ts >= %s AND ts <= %s ORDER BY ts ASC`.
       *   Refactor `query_fouling_daily()` into two CTEs:
           *   `windowed` scans `[start_utc - 3 minutes, end_utc)` pre-filtered by `comp_act_speed_rps > 0 OR (COALESCE(raw_fc02_0_14_mask, 0) & (1 << 7)) <> 0` and computes `recent_defrost` via `BOOL_OR(...) OVER (ORDER BY ts RANGE BETWEEN INTERVAL '3 minutes' PRECEDING AND CURRENT ROW)` using the `D03 <> 0 OR (comp > 0 AND resolved_fan = 0)` predicate from Part B.2.
           *   `steady` filters `ts >= start_utc AND ts < end_utc AND NOT COALESCE(recent_defrost, FALSE)` plus existing steady-heating predicates.

6. **[schemas.py](../../src/sprsun_monitor/api/schemas.py) (Modify)**
   *   **Type / Scope:** FastAPI Pydantic v2 Response Contracts (Python)
   *   **Rationale & Changes:**
       *   Import `OperatingState` from `sprsun_monitor.energy.state`.
       *   Add `operating_state: OperatingState | None = None` and `dhw_trend_c_per_h: float | None = None` to `LiveResponse`.
       *   Add `operating_state: list[OperatingState] | None = None` to `TelemetrySeriesPayload`.

7. **[routes.py](../../src/sprsun_monitor/api/routes.py) (Modify)**
   *   **Type / Scope:** Read-Only GET Route Handlers (Python)
   *   **Rationale & Changes:**
       *   In `get_live()`: compute `operating_state` via `classify_operating_state(row.comp_act_speed_rps, fan_rpm, row.pump_output_pct, row.raw_fc02_0_14_mask)` and `dhw_trend_c_per_h` via `compute_dhw_trend_c_per_h(repo.fetch_dhw_trend_samples(row.ts))` (both `None` when `has_data = False`).
       *   In `get_telemetry()`: compute columnar `operating_state` list per row in `raw` mode (reusing `resolve_fan_rpm(sample)` and `classify_operating_state(...)`); pass `operating_state=None` in bucketed modes. Reuse `getattr(request.app.state, "fast_interval_s", 25.0)` if needed for interval metadata.

#### Commit 3 — `feat(ui): simplify Overview dashboard, add state bands, ΔT chart, and move FC02 to Diagnostics`

8. **[index.html](../../src/sprsun_monitor/api/static/index.html) (Modify)**
   *   **Type / Scope:** Static Dashboard Markup (HTML)
   *   **Rationale & Changes:**
       *   Add `<meta name="color-scheme" content="light dark">` in `<head>`.
       *   Add `id="operating-state-pill"` in `.status-cluster` beside the freshness and timezone pills.
       *   Replace the 6 KPI cards above `.tabs` with 4 primary KPI cards (`Supply / Return & ΔT`, `DHW Tank (B8)` + trend, `Outdoor (B3)` + defrost soak note, `Power & Today` + local-day `kWh`).
       *   Add `tabindex="0"` on `#tab-overview` and `tabindex="-1"` on inactive `.tab-btn` elements; switch inactive `.tab-panel` elements from `.is-hidden` to the HTML `hidden` attribute.
       *   At the top of `#panel-overview`, add the 6-pill live ON/OFF strip (`Compressor`, `Pump CO`, `Outdoor Fan`, `4-Way Valve / Defrost (D03)`, `Crankcase Heater (D06)`, `Chassis Heater (D05)`) and native `<details class="tech-drawer">` (plain-text `<summary>`, `<dl>` readouts grid).
       *   Update `#panel-overview` charts to `chart-temps` (single `°C` axis, opt-in `B9 & Refrigerant` checkbox), compact `chart-delta-t` (`K`), and `chart-power` (`W` + `rps`); relocate the `chart-relays` panel card (`relays-mode-badge`, `toggle-hide-constant`) into `#panel-diagnostics`.

9. **[styles.css](../../src/sprsun_monitor/api/static/styles.css) (Modify)**
   *   **Type / Scope:** Dashboard Stylesheet (CSS)
   *   **Rationale & Changes:**
       *   Keep the existing `:root` + `@media (prefers-color-scheme: dark)` token architecture and add 4 semantic operating-state pill token sets (`heating`, `defrost`, `standby`, `shutdown`), ON/OFF digital pill tokens, and `accent-color`.
       *   Update `.kpi-strip` to a 4-column desktop / 2-column tablet / 1-column mobile grid with WCAG-zoom-safe `clamp()` KPI numerals (`max <= 2.5× min`).
       *   Style `.tab-panel[hidden] { display: none; }`, single-row scrollable `.tabs` (`flex: none`, `scroll-snap-type: inline proximity`), and forced-colors-safe `[aria-selected="true"]::after` `border-block-end` underline.
       *   Style plain native `<details class="tech-drawer">` (`summary` with `list-style: none`, `::-webkit-details-marker { display: none }`, leading inline rotating chevron `::before` under `prefers-reduced-motion: no-preference`, `<dl>` responsive grid) and `.chart-compact` (`210px` desktop / `190px` mobile) for `ΔT (K)`.

10. **[api.js](../../src/sprsun_monitor/api/static/api.js) (Modify)**
    *   **Type / Scope:** Frontend Fetch Client (JS)
    *   **Rationale & Changes:** Add optional `slot = "energy"` parameter to `getEnergy(params = {}, slot = "energy")` so `Today kWh` uses `"today-energy"` without cancelling the Energy tab.

11. **[charts.js](../../src/sprsun_monitor/api/static/charts.js) (Modify)**
    *   **Type / Scope:** Apache ECharts `5.6.0` Chart Builders (JS)
    *   **Rationale & Changes:**
        *   Update `OVERVIEW_GROUP = "telemetry-group"` connection condition to connect `temps`, `deltaT`, and `power` (detaching `relays`).
        *   Remove dead export `buildActiveBleedSeries` and remove `drive_temp_candidate`, `suction_superheat_k`, and `B6`/`B7` pressure series from `_renderTempsChart`.
        *   Add helper `buildOperatingStateMarkArea(tsMs, states, gapCapped)` scanning columnar `series.operating_state` to build `markArea` intervals for `"defrost"` (`rgba(59, 130, 246, 0.14)`) and `"shutdown"` (`rgba(148, 163, 184, 0.16)`) only (`"heating"` and `"standby"` unshaded), breaking intervals whenever `gapCapped[i] === true` and padding isolated single-sample runs by `25_000 ms`.
        *   Refactor `_renderTempsChart` to a single `°C` Y-axis with 4 default series (`B2`, `B1`, `B8`, `B3`), remove the DHW Bleed shaded area/fill, apply `buildOperatingStateMarkArea`, and toggle `B9`/`B4`/`B5`/`Evaporation` via `showRefrigerant`.
        *   Add `_renderDeltaTChart` (`K` Y-axis, dashed `0 K` `markLine`, `buildOperatingStateMarkArea`, `ΔT (B2 − B1)` visible, `B8 − B2` hidden by default via `legend.selected`).
        *   Append active operating state inside Chart 1 & Chart 2 axis `tooltip.formatter` by reading `series.operating_state[dataIndex]` directly (keeping `markArea.label` off the plot).
        *   In `_renderPowerChart`, hide `unit_status_candidate` by default via `legend.selected` keyed by its computed `labelForSeries(...)` string.
        *   Expose `renderRelays(telemetry, metadata, options)` for the Diagnostics tab with its own independent `dataZoom` slider (never reading `this._userZoom` or attaching `_captureOverviewZoom`).

12. **[app.js](../../src/sprsun_monitor/api/static/app.js) (Modify)**
    *   **Type / Scope:** Dashboard State Controller (JS)
    *   **Rationale & Changes:**
        *   Render `operating-state-pill`, 4 primary KPIs, inline signed `dhw_trend_c_per_h`, `"defrost soak"` note on `B3` during defrost, 6-pill live ON/OFF strip, and `<details>` technical drawer values (`Discharge Superheat (FC03@208)` in `K`, EEV `207`/`309` in `steps`).
        *   Add `fetchTodayEnergy()` anchoring today's local date in `state.tz` from `state.lastLiveTs` (when fresh, else `new Date()`) via `Intl.DateTimeFormat("en-CA", { timeZone: state.tz, year: "numeric", month: "2-digit", day: "2-digit" })` + `T00:00:00` on `"today-energy"`, invoked on bootstrap, model switch, manual refresh, and a 5-minute cadence gated on `!state.paused && document.visibilityState === "visible"` (`422` → `0.00 kWh`; other errors → `—` without banner).
        *   Leave `mergeTailTelemetry()`'s generic columnar array append/trim loop unchanged so `series.operating_state` merges and trims automatically alongside all other series.
        *   Implement ARIA selection-by-activation tab navigation (`ArrowLeft`/`ArrowRight`/`Home`/`End` roving `tabindex`, `Enter`/`Space`/click calls `setActiveTab`, toggles `panel.hidden` + `tabindex`, and calls `scrollIntoView({ block: 'nearest', inline: 'nearest' })`).
        *   Wire relocated Diagnostics `chart-relays`: add `state.telemetryCacheKey` (keyed on window + resolution + `tz`, excluding `model`), add `api.abort("diagnostics-relays")` in `loadActiveTab()`, rebind `#toggle-hide-constant` to `charts.renderRelays(...)`, update `#relays-mode-badge` from `fetchDiagnosticsTab()`, pass `resolution: "auto"` when explicit `raw` exceeds span caps, isolate the `diagnostics-relays` fetch via `.catch()` / `Promise.allSettled`, and on OS dark-mode `change` re-render cached Overview or call `loadActiveTab({ resetZoom: false })` on non-Overview tabs.

#### Commit 4 — `test: cover operating state, DHW trend, and 3-min post-defrost fouling exclusion`

13. **[test_storage_offline.py](../../tests/test_storage_offline.py) (Modify)**
    *   **Type / Scope:** Offline Repository Unit Tests (Python / pytest)
    *   **Rationale & Changes:** Test `ReadOnlyStorageRepository.fetch_dhw_trend_samples` SQL bounds and parsing, and assert `query_fouling_daily()` SQL emits the pre-filtered `windowed` CTE (`comp_act_speed_rps > 0 OR ...`), `INTERVAL '3 minutes' PRECEDING AND CURRENT ROW`, `COALESCE(raw_fc02_0_14_mask, 0) & (1 << 7)`, `CASE` fan-RPM `NULL` fallback, and `NOT COALESCE(recent_defrost, FALSE)`.

14. **[test_api.py](../../tests/test_api.py) (Modify)**
    *   **Type / Scope:** Offline API & Domain Logic Unit Tests (Python / pytest)
    *   **Rationale & Changes:**
        *   Unit-test `classify_operating_state` across all 4 states (`heating`, `defrost` via `fan == 0`, `defrost` via `D03 == 1` with `fan > 0`, `standby`, `shutdown`, and `None` inputs on `comp_act_speed_rps`, `fan_rpm`, `pump_output_pct`, `raw_fc02_0_14_mask`).
        *   Unit-test `compute_dhw_trend_c_per_h` (positive/negative slope, `< 15 min` span returns `None`, `gap_capped=True` truncates pre-outage points, `None` `B8` values skipped).
        *   Extend `FakeReadRepository` with `fetch_dhw_trend_samples` and test `/api/v1/live` (`operating_state`, `dhw_trend_c_per_h`, empty DB nulls) and `/api/v1/telemetry` (`series.operating_state` populated in `raw` mode vs `None` in bucketed mode).
        *   Add a standalone test loading `config/registers.yaml` directly (keeping `tests/conftest.py` untouched) to verify `/api/v1/metadata` emits updated Dec 27 labels (`Discharge Superheat (FC03@208)`, `unit == "K"`, `FC02@0/1/178/183`).

15. **[test_timescaledb_integration.py](../../tests/test_timescaledb_integration.py) (Modify)**
    *   **Type / Scope:** Opt-In TimescaleDB Integration Test (`sprsun_test` only)
    *   **Rationale & Changes:** Extend `test_phase3_readonly_pool_dst_fc02_fouling_and_api_end_to_end` with 2 post-defrost soak rows at `+60 s` and `+150 s` after the last defrost row (`outdoor_temp_c = 38.0`, `ΔT = 9.0` — excluded) and `N = 2` steady mid-band rows at `+240 s` and `+265 s` (`outdoor_temp_c = 1.0`, `ΔT = 5.0` — included). Update `sample_count` assertion from `12` to `14`, verify `median_delta_t_c == pytest.approx(5.0)` and `avg_outdoor_temp_c == pytest.approx((14 * 1.0 + 2 * 2.0) / 16)` (accounting for the 2 `low`-band rows at `2.0 °C`), verifying that soak rows are excluded from `sample_count`, `median_delta_t_c`, and `avg_outdoor_temp_c`. Also verify `fetch_dhw_trend_samples` against `sprsun_test`.

### Verification Plan

*   **Per-Commit Static Analysis & Offline Unit Tests (PowerShell 5.1):**
    ```powershell
    uv run ruff check src tests; if ($?) { uv run pytest -v }
    ```
    Must report 0 lint errors and pass all unit tests (including `tests/test_readonly_guard.py` and `test_api_routes_are_strictly_get_only`) before each of the 4 commits.
*   **Opt-In TimescaleDB Integration Tests & SQL Plan Check (strictly against `sprsun_test`):**
    ```powershell
    $env:SPRSUN_TEST_DB_URL = "postgresql://sprsun:<pw>@127.0.0.1:5432/sprsun_test"
    uv run pytest -m integration -v
    ```
    Run `EXPLAIN ANALYZE` on `query_fouling_daily()` to confirm the pre-filtered `windowed` CTE stays well below the `15000 ms` timeout target.
*   **Scoped Container Build & Live Endpoint Verification (DO NOT touch `poller` or `timescaledb`):**
    ```powershell
    docker compose build api; if ($?) { docker compose up -d api }
    ```
    *   Verify `GET /health` returns HTTP `200` (`status: "ok"`).
    *   Verify `GET /api/v1/live` returns HTTP `200` with `operating_state` in `{"heating", "defrost", "standby", "shutdown"}` and `dhw_trend_c_per_h` as `float | null`.
    *   Verify `GET /api/v1/telemetry?preset=24h` returns HTTP `200` with columnar `series.operating_state` matching `len(ts)`.
    *   Verify `docker inspect -f '{{.RestartCount}}' <poller_container>` equals `0`.
*   **Visual & Network Hygiene Check (`1440×900` desktop & `375×812` mobile):**
    *   Zero horizontal page overflow, zero overlapping axis/legend labels or clipped controls, `ΔT (K)` chart and `defrost`/`shutdown` bands visible on Overview, relocated `FC02` chart functional in Diagnostics, 0 console errors, and 0 external CDN requests.

---

*Drafted with EGM*
