# Project Status & Engineering Journal (`sprsun-dashboard`)

## 1. Current Snapshot

- **Active branch:** `phase-3.1/ui-deslop-and-telemetry-fixes`
- **Current phase:** Phase 3.1 — UI Simplification, Operating-State Rendering & Telemetry Fixes (Implemented & Live-Verified)
- **Operational status:** `timescaledb`, `poller` (`RestartCount: 0`), and `api` (`0.0.0.0:8080`) all healthy and serving live telemetry on `2026-12-27`
- **Last updated:** `2026-12-27`

## 2. Project Roadmap (Phases 0–4)

| Phase | Scope | Status | Key Artifacts / Exit Criteria |
| :--- | :--- | :--- | :--- |
| **Phase 0 — Hardware, Gateway & Network Prep** | Elfin-EW11 switched to local Modbus TCP (`192.168.0.207:502`, `19200 8N2 Half-Duplex`, Unit ID `1`); OEM `netp` cloud channel removed (eliminating 1 Hz RS485 polling contention). | **Done** *(network hardening open)* | Local Modbus TCP stable; pending EW11 Telnet (port 23) disable, default `admin/admin` password change, and router WAN egress block on EW11 MAC. |
| **Phase 1 — Read-Only Discovery & Register Mapping** | `sprsun_monitor` CLI (`scan`, `diff`, `read`, `record`, `replay`, `compare`, `validate`, `import-csv`), AST zero-write guard, verified Carel FW 2325 register map. | **Done** | `src/sprsun_monitor/{modbus,registers,recording,discovery,cli}/`, `tests/test_readonly_guard.py`, `config/registers.yaml`. |
| **Phase 2 — Core Pipeline (Poller, TimescaleDB & Virtual Energy Model)** | Two-tier poller (`25 s` fast / `900 s` slow), transactional SQL migrations (`001_initial_schema.sql`), `telemetry_fast` hypertable with linear trapezoidal basis integrals (`max_gap_s = 300 s`), `poll_diagnostics`, `config_snapshots`, `power_calibration`, Docker Compose stack, `sprsun poll` / `db` / `energy` CLI. | **Done** | `docs/designs/phase2_core_pipeline.md`, `src/sprsun_monitor/{energy,poller,storage}/`, `migrations/001_initial_schema.sql`, `Dockerfile`, `docker-compose.yml`, `tests/test_timescaledb_integration.py` (merged via PR #2). |
| **Phase 3 — Visualization & Query Layer** | Read-only **FastAPI** HTTP/JSON service (`api` container on `0.0.0.0:8080`) reusing `energy/integrator.py` and a pooled `ReadOnlyStorageRepository` (`default_transaction_read_only = on`, `15000 ms` timeout), serving a zero-build static **Apache ECharts 5.6.0** dashboard (`api/static/`). Covers live KPIs, synchronized telemetry with active-circulation `B8 - B2` DHW bleed highlights, stepped/duty-cycle `FC02` relay timelines, DST-safe local-time (`Europe/Warsaw`) daily kWh rollups, seasonal ΔT fouling load-band tracking, poller/EW11 diagnostics, `config_snapshots` diffs, and read-only calibration view. | **Done** *(Live-Verified / PR #3)* | `docs/designs/phase3_visualization_query_layer.md`, `src/sprsun_monitor/api/`, `src/sprsun_monitor/storage/read_repository.py`, `tests/test_api.py`, `docker-compose.yml` (`api` service). |
| **Phase 4 — Analytics & AI Diagnostics** | Cycling/defrost/efficiency analysis, interactive `power_calibration` tuning / what-if previews hosted in the FastAPI web app, AI diagnostic reports & recommendations, and optional lightweight Python webhook alerts (with optional future thermal/COP modeling or physical DIN meter / smart-plug integration via `ext_power_w` / `ext_energy_kwh`). | **Planned** | `analytics/` package, FastAPI calibration/diagnostic endpoints & views, calibrated `power_calibration` constants, optional webhook alerting. |

## 3. Physical System & Ground-Truth Topology

- **Unit & Gateway:**
  - **Heat pump:** Sprsun Select CGK-025V3L (3-phase, R32, Carel controller, Code `1 3 2`, FW `2325 00`).
  - **Gateway:** Elfin-EW11 (`192.168.0.207:502`, Unit ID `1`, `19200 8N2 Half-Duplex`).
  - **Single-client RS485 bus rule:** Do not run live Phase 1 CLI discovery/reads concurrently with the `poller` container (`docker compose stop poller` first).
- **Building & Heating System:**
  - ~20-year-old `160 m²` house with mixed distribution (large underfloor heating share + oversized radiators), **no buffer tank** (building thermal mass + `300 L` series DHW tank act as the thermal buffer).
  - Installed and operating since November 2024 (historical defrost share `~2.86%`; Dec 23 → Dec 26 counters: Pump `4487 → 4523 h`, Comp `4189 → 4216 h`, Fan `4069 → 4095 h`).
- **Working Fluid:**
  - Entire CO loop and upper DHW coil are filled with a **glycol-water solution** (not pure water).
  - **Phase 4 implications:** (1) thermal power / COP formulas ($Q = \dot{V} \rho c_p \Delta T$) must use glycol-adjusted specific heat (~10–15% lower than pure water), and (2) overnight pump shutdowns do not require active freeze protection.
- **Hydraulic & Electrical Topology:**
  - **Exact Hydraulic Loop Order (series, no 3-way valve `D07` switching):**
    `Outdoor Unit Outlet (B2 / outlet_temp) -> Circulation Pump -> DHW Tank Upper Coil (B8 / hot_water_temp) -> Space Heating (CO) Circuit -> Outdoor Unit Inlet (B1 / inlet_temp)`
  - **Circulation Pump (Boiler Room):** **Fixed 3-speed AC pump** (NOT a PWM/ECM variable-speed pump; Carel `Pump auto = Disable`, `Pump work = Normal`). Nameplate wattage: Speed 1 = `46 W` (`H = 2.8 m`); currently set to **Speed 3 = `93 W`**. Actual draw is constant whenever active, so `power_calibration` should treat it as a flat load (`pump_min_w = 93.0`, `pump_var_w = 0.0`) rather than a cubic ECM curve.
  - **DHW Tank (`300 L`), Immersion Heater (`2 kW`), & Solar Thermal:**
    - Upper coil is wired in series upstream of CO (see loop order above).
    - **Lower coil is connected to solar thermal collectors.** On sunny winter days solar can heat the tank to `~38 °C`, causing the upper coil to transfer free solar heat into the CO loop while the compressor remains idle (`B8` rising or `B8 > B2` during daytime idle is normal solar contribution, not a sensor fault or unmapped heater).
    - Independent **2 kW immersion heater** on a standalone programmable socket runs **`19:50–21:00` local time** (max `~2.33 kWh/day`, heating mostly the upper `~150–200 L`) — it is **NOT** wired to the Carel controller, will not appear in Modbus `FC02` relays, and is only observable indirectly via `hot_water_temp_c` (`B8`, `FC03@195`).
    - Top-port DHW recirculation loop is unused / pump off (shutoff valve recommended closed to avoid thermosiphoning).
  - **Operational & Analytical Implications (Phases 3–4):**
    - Because the DHW upper coil sits directly upstream of the CO circuit, it receives the warmest supply water during daytime heating (explaining `B2 > B8 > B1` at steady state) and requires no 3-way valve (`D07`) switching.
    - If `hot_water_temp_c (B8) > outlet_temp_c (B2)` when the circulation pump restarts after the overnight shutdown (or during sunny daytime idle with solar input), heat flows **out of the DHW tank into the CO loop** (bleeding COP=1.0 electric heat or free solar heat into space heating and temporarily elevating `inlet_temp_c` / narrowing `B2 - B1`). The Phase 3 FastAPI + zero-build static ECharts dashboard and Phase 4 diagnostics track `B8 - B2` on morning startup (highlighting only when `pump_output_pct > 0`) to avoid misinterpreting that transient as reduced heat pump output.
- **Control Strategy & Schedules:**
  - `Heat`-only mode, controlled by **return temperature (`B1 / inlet_temp`)**, `Fan mode = EcoMode`, `Kp = 5.0`, `Stop temp diff = 2.5 °C`, `Temp diff = 5.0 °C` (evaluating `3.5–4.0 °C`).
  - **4-point return curve:** `-9.9 °C → 30.6 °C`, `-2.5 °C → 29.8 °C`, `+2.6 °C → 28.8 °C`, `+9.6 °C → 26.8 °C`.
  - **Seasonal `Timer OFF` window:** `20:00–05:00` local time during mild weather (`> 0 °C` overnight); shortened to `20:00–21:30` during freezes (`< -2..-3 °C`), where remaining DHW heater surplus bleeds into CO within `~30 min` after the `21:30` restart.
- **Maintenance & Diagnostic Watchpoint:**
  - **No mesh strainer or magnetic separator** is installed before the monoblock. Track long-term upward drift in `outlet_temp - inlet_temp` ($\Delta T$) at constant Speed 3 and comparable compressor power in Phases 3–4 as an early indicator of plate heat exchanger fouling.
- **Isolated Backup Sources & Economics:**
  - Backup gas boiler (`Termet GCO-DZ-21-03 MiniMax Turbo`) and water-jacket fireplace (via plate heat exchanger) are isolated by shutoff valves during heat pump operation; the underfloor manifold mixing pump is off while the heat pump runs.
  - Rooftop PV operates under legacy Polish **net-metering (`0.8` credit ratio)** — daytime heating optimization targets higher outdoor COP and avoiding the 20% grid credit loss rather than strict net-billing midday-only compression.
  - Potential future hardware upgrade: adding a single 3-way diverting valve on supply (reusing the already-wired `B8` tank NTC sensor) to enable `D07` and `Heat + Hot Water` mode.
- **Verified Modbus & Modeling Caveats:**
  - `FC03 182..187` stays frozen (not an advancing RTC); host UTC timestamps are authoritative.
  - `FC04` is completely unused (all zeros).
  - `FC03@333..335` report BLDC inverter motor output (`motor_power_kw` in `0.1 kW` steps, `motor_voltage_v`, `motor_current_a` with ~0.2 A idle offset zeroed when `comp_act_speed_rps == 0` or `motor_voltage_v == 0`).
  - `chassis_heater_w` defaults to `0.0` until `D05` (`FC02@9`) is physically verified; `D08` (terminal pump) and `D09` (backup electric heater) remain unmapped in `raw_fc02_0_14_mask` / `raw_fc02_178_186_mask`.

## 4. Open Items & Next Actions

- [x] *DONE* Run `@pytest.mark.integration` against running Docker `timescaledb` and merge `phase-2/core-pipeline` into `main`.
- [ ] Verify EW11 network hardening (disable Telnet port 23, change default `admin/admin`, block EW11 MAC WAN egress on router).
- [ ] Collect 24–48 h of continuous `telemetry_fast` data to correlate `unit_status_candidate` (`FC03@217`, observed `1` active vs `6` overnight idle), `FC02` transitions (already observed overnight idle drops on bits `0`, `8`, `9`, `178`, `183` and `0->1` on bit `1`), and verify `D05` (`FC02@9`).
- [x] *DONE* Update active `power_calibration` row in TimescaleDB to `pump_min_w = 93.0, pump_var_w = 0.0` to match the confirmed Speed 3 fixed-speed AC circulation pump wattage (decide whether to leave `001_initial_schema.sql` untouched or align defaults in a future migration/seed).
- [ ] Calibrate remaining `power_calibration` constants against physical clamp-meter / utility measurements when available.

## 5. Implementation Journal

### 2026-12-27 — Phase 3.1 Baseline Telemetry Analysis (14.8 h Live Run)

- **Completed:** Built and deployed Phase 3.1 on `phase-3.1/ui-deslop-and-telemetry-fixes`: updated FW 2325 register metadata in `config/registers.yaml` (`FC03@207/208/309`, `FC02@0/1/7/8/9/178/179/180/183`, keeping `verified: false` and existing JSONB keys), added `energy/state.py` (`classify_operating_state`, `compute_dhw_trend_c_per_h`, `FC02_D03_DEFROST_BIT = 7`), added `fetch_dhw_trend_samples()` and the pre-filtered 3-minute post-defrost exclusion CTE in `query_fouling_daily()`, exposed `operating_state` and `dhw_trend_c_per_h` on `/api/v1/live` plus columnar `series.operating_state` on raw `/api/v1/telemetry`, and simplified the Overview UI (4 KPI cards, 6-pill live actuator strip, native `<details>` technical drawer, 3 synchronized charts with `defrost`/`shutdown` bands and dedicated `ΔT (K)` chart, ARIA activation-on-select tabs, and relocated `FC02` relay timeline in `Diagnostics & System`).
- **Verified / Live Observations:** `uv run ruff check src tests` (0 errors), offline `uv run pytest -v` (69 passed, including AST zero-write guard and `GET`-only route guard), and both `@pytest.mark.integration` tests passed against isolated `sprsun_test` DB. Read-only `EXPLAIN ANALYZE` on 180-day `query_fouling_daily()` executed in `9.24 ms` (well below `15000 ms` timeout, pre-filtering `1774` idle rows before `WindowAgg`). Scoped `docker compose build api` + `up -d api` left `poller` `RestartCount = 0` and all 3 containers healthy. Live `/health` returned `ok` (`sample_age_s: 3.1`), `/api/v1/live` returned `state=heating, dhw_trend=0.53`, and raw `/api/v1/telemetry?preset=24h` returned aligned `2477` `operating_state` entries. Browser verification at `1440×900` and `375×812` confirmed 0 console errors, 17/17 HTTP 200 local requests (0 external CDN), 0 horizontal overflow, expanded `<details>` labels (`35.9 K`, `276 steps`, `122 steps`), and working Diagnostics `FC02` chart + hide-constant toggle.
- **Minor Follow-Up Noted:** Browser check observed slight clipping of the rightmost desktop x-axis tick (`27/12, 14:00`) and crowded mobile x-axis timestamps on the narrow `304px` chart width.

- **Baseline ΔT (Circulation Pump Speed 3 = 93 W):** Steady-cruise fouling reference points: `7.1 °C` at `60 rps / B3 ≈ 5.5 °C`, `6.7 °C` at `65 rps / B3 ≈ 3.6 °C`, and `4.7 °C` at `< 55 rps` modulated load.
- **Defrost & Thermal-Soak Observations:** Outdoor probe `B3` spikes to `38.5–40.5 °C` during defrost cycles with a `2.1–2.9 min` post-defrost cooling tail before returning to ambient (motivating the `3 min` post-defrost exclusion window in `query_fouling_daily()`). Crankcase heater `D06` (`FC02@10`) ran at `100%` idle duty (`40 W`, `0.45 kWh` overnight).
- **Register Metadata Correlations (Dec 27):** Updated `config/registers.yaml` metadata (keeping all existing JSONB keys and `verified: false` pending physical wall-panel confirmation; `chassis_heater_w` remains `0.0` until clamp-verified): `FC03@208` (`drive_temp_candidate`, `unit: K` discharge superheat `B4 - T_sat(B6)`), `FC03@207` (Main EEV, `steps`), `FC03@309` (Secondary / EVI EEV, `steps`), `FC02@0` (Unit Power-ON, not a flow switch), `FC02@1` (Flow Switch NC / Pump-OFF inverse), `FC02@7` (`D03` 4-way reversing valve / defrost), `FC02@8` (`D04` pump relay), `FC02@9` (`D05` chassis/basepan heater), `FC02@178` (pump mirror), `FC02@179` (compressor run / inverse of `D06`), `FC02@180` (outdoor fan / heating run), and `FC02@183` (unit power-ON mirror).

### 2026-12-27 — Phase 3 Visualization & Query Layer Build & Live Verification

- **Completed:** Implemented Stages 3.1–3.5 on `phase-3/visualization-query-layer`: added FastAPI/Uvicorn/`psycopg-pool`/`tzdata` dependencies, `ApiConfig` & `FoulingBand` with `validate_iana_timezone()`, `evaluate_instantaneous_power()` & `invert_comp_power_band_kw()` in `energy/integrator.py`, shared `VERIFIED_*_FIELDS` & `StorageTimeoutError(StorageUnavailableError)` hierarchy in `storage/models.py`, DST-safe `Europe/Warsaw` local-time `query_energy()` in `storage/repository.py`, pooled `ReadOnlyStorageRepository` in `storage/read_repository.py`, `GET`-only FastAPI service (`api/{metadata,schemas,routes,app}.py`) with explicit per-resolution/bucket span caps, `sprsun serve` and `sprsun energy --tz` CLI commands, zero-build static dashboard with locally vendored Apache ECharts `5.6.0` (`api/static/`), `api` Docker Compose service on `sprsun_net`, and isolated `sprsun_test` TimescaleDB integration tests.
- **Verified / Live Observations:** `uv run ruff check src tests` (0 errors) and offline `uv run pytest -v` (66 passed, including AST zero-write guard, `GET`-only route guard, and wheel static-asset check). Built and started scoped `api` container (`docker compose build api` + `up -d api`): all three containers (`timescaledb`, `poller`, `api`) healthy with `poller` `RestartCount = 0`. Verified HTTP `200` and `Cache-Control` headers across `/`, `/static/vendor/echarts.min.js?v=5.6.0`, `/health`, and all `/api/v1/*` endpoints against live data. Passed both `@pytest.mark.integration` tests against isolated `sprsun_test` DB. Verified desktop (`1440×900`) and mobile (`375×812`) browser views with 0 console errors, 0 failed requests, 0 external network requests, confirmed active-circulation DHW bleed gating (overnight `B8 - B2 = 17.9 °C` with `Pump OFF` did not trigger false bleed warning), and polished ECharts grid spacing to prevent legend/axis overlap.
- **Decisions / Caveats:** Preserved `001_initial_schema.sql` untouched (zero schema migrations). Guarded `tests/test_timescaledb_integration.py` against targeting the live `sprsun` DB (`SPRSUN_TEST_DB_URL` must point to `sprsun_test` unless `SPRSUN_ALLOW_LIVE_DB_TEST=1`). Normalized Starlette `StaticFiles` paths on Windows (`\` → `/`) so `/static/vendor/*` always emits `Cache-Control: public, max-age=31536000, immutable`.

### 2026-12-26 — Phase 2 Core Pipeline Build & Live Docker Startup

- **Completed:** Built the Phase 2 core pipeline on `phase-2/core-pipeline` (`27c9033`..`e01cbf0`): unified `raw_blocks` schema and FW 2325 poll tiers in `config/registers.yaml` (`27c9033`, merged via PR #1), virtual power model & gap-capped trapezoidal basis integrator (`9ce004e`), unified tier batch planner, FW 2325 mock, slow differ & `TwoTierPoller` (`6942a63`), TimescaleDB transactional migration runner (`001_initial_schema.sql`) & repository (`3c0700d`), `sprsun poll` / `db` / `energy` CLI (`0d0d4bc`), `Dockerfile` + `docker-compose.yml` (`f29b13f`), opt-in `@pytest.mark.integration` suite (`8e7a6ad`), and `psycopg` autocommit fix for top-level transaction commits (`e01cbf0`).
- **Verified / Live Observations:** Brought up Docker Compose (`timescaledb` + `poller`); `001_initial_schema.sql` applied cleanly and both containers reported healthy. Live 5-request fast cycles measured ~1342 ms RTT with 0 retries. Captured first overnight shutdown at `20:00 UTC` (`21:00 CET`): `pump_output_pct=0`, `hot_water_temp_c=42.2 °C`, `unit_status_candidate=6` (vs `1` active), `drive_temp_candidate=23.1 °C`, with `FC02` drops on bits `0`, `8`, `9`, `178`, `183` and `0->1` on bit `1`.
- **Decisions / Caveats:** Deferred Continuous Aggregates (`15m`/`1h`/`1d`) from Phase 2; persisting linear basis columns in `telemetry_fast` allows retroactive `power_calibration` updates without rewriting history. Enabled `autocommit=True` on `psycopg` connections (`e01cbf0`) so explicit transaction blocks commit top-level rather than opening nested savepoints.
- **Architectural Decision (Phase 3 Pivot):** Replaced Grafana with a lightweight **FastAPI backend + single-file HTML frontend (ECharts or uPlot)** served directly by FastAPI (no Node/React build step). Rationale: eliminates duplicating virtual power/calibration formulas in PostgreSQL views (reuses `StorageRepository` and `energy/integrator.py` directly), avoids Grafana container/auth/JSON-provisioning overhead while staying fast and lightweight on a mini-server and mobile browsers, and provides a clean REST API and interactive UI foundation for Phase 4 calibration controls and AI diagnostic reports.
- **Physical Ground Truth Documented:** Recorded confirmed system parameters in Section 3—glycol-water working fluid, fixed 3-speed AC circulation pump at `93 W` (Speed 3), `300 L` DHW tank with lower-coil solar thermal collectors and `2 kW` standalone immersion heater (`19:50–21:00`), absence of strainer/magnetic filter (fouling $\Delta T$ watchpoint), return-temp control curve and seasonal `Timer OFF` schedules, and net-metering (`0.8`) PV economics—to guide `power_calibration` and Phase 3–4 diagnostics.

### 2026-12-26 — Phase 0 Gateway Cutover & Phase 1 Read-Only Discovery

- **Completed:** Switched Elfin-EW11 to local Modbus TCP (`192.168.0.207:502`, `19200 8N2 Half-Duplex`, Unit ID `1`) and removed the OEM `netp` cloud channel to eliminate 1 Hz RS485 contention. Implemented Phase 1 `sprsun_monitor` (`83a3bc2`..`f900ac2`): strictly read-only `ReadOnlyModbusClient`, AST zero-write guard (`tests/test_readonly_guard.py`), JSONL frame recorder/replay, adaptive scanner, live-diff & offline `compare` engines, coalesced block reader, and Carel FW 2325 register catalog in `config/registers.yaml`.
- **Verified / Live Observations:** Verified `FC03 188..206`, `211`, `325..329`, `333..335` and `FC02@6` (`D02`), `FC02@10` (`D06`) against the physical panel (`Code 1 3 2`, `FW 2325 00`). Confirmed `FC04` is all zeros, `FC03 182..187` stays frozen, and `motor_current_a` (`FC03@335`) has a ~0.2 A idle offset. Raised default `timeout_ms` to `2500` (`163a7a6`) to absorb Wi-Fi latency spikes.
- **Decisions / Caveats:** Kept unconfirmed `FC02`/`FC03` addresses as `verified: false` candidates until observed across multi-day transitions; EW11 Telnet disable, password rotation, and router WAN block remain tracked in Open Items.

<!-- Journal entry template (prepend newest entry at top of Section 5):
### YYYY-MM-DD — <Short Title>
- **Completed:** ...
- **Verified / Live Observations:** ...
- **Decisions / Caveats:** ...
-->
