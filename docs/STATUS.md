# Project Status & Engineering Journal (`sprsun-dashboard`)

## 1. Current Snapshot

- **Active branch:** `phase-2/core-pipeline`
- **Current phase:** Phase 2 — Core Pipeline (Live Verification / Pending Merge)
- **Operational status:** `timescaledb` + `poller` healthy and ingesting live data on `2026-12-26`
- **Last updated:** `2026-12-26`

## 2. Project Roadmap (Phases 0–4)

| Phase | Scope | Status | Key Artifacts / Exit Criteria |
| :--- | :--- | :--- | :--- |
| **Phase 0 — Hardware, Gateway & Network Prep** | Elfin-EW11 switched to local Modbus TCP (`192.168.0.207:502`, `19200 8N2 Half-Duplex`, Unit ID `1`); OEM `netp` cloud channel removed (eliminating 1 Hz RS485 polling contention). | **Done** *(network hardening open)* | Local Modbus TCP stable; pending EW11 Telnet (port 23) disable, default `admin/admin` password change, and router WAN egress block on EW11 MAC. |
| **Phase 1 — Read-Only Discovery & Register Mapping** | `sprsun_monitor` CLI (`scan`, `diff`, `read`, `record`, `replay`, `compare`, `validate`, `import-csv`), AST zero-write guard, verified Carel FW 2325 register map. | **Done** | `src/sprsun_monitor/{modbus,registers,recording,discovery,cli}/`, `tests/test_readonly_guard.py`, `config/registers.yaml`. |
| **Phase 2 — Core Pipeline (Poller, TimescaleDB & Virtual Energy Model)** | Two-tier poller (`25 s` fast / `900 s` slow), transactional SQL migrations (`001_initial_schema.sql`), `telemetry_fast` hypertable with linear trapezoidal basis integrals (`max_gap_s = 300 s`), `poll_diagnostics`, `config_snapshots`, `power_calibration`, Docker Compose stack, `sprsun poll` / `db` / `energy` CLI. | **In Progress** *(Live Verification / Pending Merge)* | `docs/designs/phase2_core_pipeline.md`, `src/sprsun_monitor/{energy,poller,storage}/`, `migrations/001_initial_schema.sql`, `Dockerfile`, `docker-compose.yml`, `tests/test_integration_db.py`. Exit: pass `@pytest.mark.integration` and merge `phase-2/core-pipeline` into `main`. |
| **Phase 3 — Visualization & Query Layer** | Lightweight **FastAPI** HTTP/JSON API importing `StorageRepository` and `energy/integrator.py` directly (zero SQL power/energy formula duplication), serving a **single-file HTML/JS dashboard** (**ECharts** or **uPlot**, zero Node/React build toolchain) on `sprsun_net`. Covers live telemetry (`B1–B9`, instantaneous power, compressor/fan/pump status), `B8 - B2` morning DHW-to-CO transient tracking, unpacked `FC02` relay timelines, `15m`/`1h`/`1d` kWh breakdowns, and poller/EW11 link diagnostics. Keeps direct TimescaleDB aggregation over `telemetry_fast` unless future data volume justifies Continuous Aggregates. | **Planned** | `api/` FastAPI service, single-file HTML dashboard, Docker Compose service on `sprsun_net`. |
| **Phase 4 — Analytics & AI Diagnostics** | Cycling/defrost/efficiency analysis, interactive `power_calibration` tuning / what-if previews hosted in the FastAPI web app, AI diagnostic reports & recommendations, and optional lightweight Python webhook alerts (with optional future thermal/COP modeling or physical DIN meter / smart-plug integration via `ext_power_w` / `ext_energy_kwh`). | **Planned** | `analytics/` package, FastAPI calibration/diagnostic endpoints & views, calibrated `power_calibration` constants, optional webhook alerting. |

## 3. Physical System & Ground-Truth Topology

- **Unit & Gateway:**
  - **Heat pump:** Sprsun Select CGK-025V3L (3-phase, R32, Carel controller, Code `1 3 2`, FW `2325 00`).
  - **Gateway:** Elfin-EW11 (`192.168.0.207:502`, Unit ID `1`, `19200 8N2 Half-Duplex`).
  - **Single-client RS485 bus rule:** Do not run live Phase 1 CLI discovery/reads concurrently with the `poller` container (`docker compose stop poller` first).
- **Hydraulic & Electrical Topology:**
  - **Exact Hydraulic Loop Order (series, no 3-way valve `D07` switching):**
    `Outdoor Unit Outlet (B2 / outlet_temp) -> Circulation Pump -> DHW Tank Coil Inlet/Outlet (B8 / hot_water_temp) -> Space Heating (CO) Circuit -> Outdoor Unit Inlet (B1 / inlet_temp)`
  - The heat pump is turned off overnight.
  - Starting at `19:50` local time, an **independent DHW immersion heater on a standalone programmable socket** heats the DHW tank for bathing — it is **NOT** wired to the Carel controller, will not appear in Modbus `FC02` relays, and is only observable indirectly via `hot_water_temp_c` (`B8`, `FC03@195`) rising while `pump_output_pct == 0`.
  - **Operational & Analytical Implications (Phases 3–4):**
    - Because the DHW coil sits directly upstream of the CO circuit, it receives the warmest supply water during daytime heating (explaining `B2 > B8 > B1` at steady state) and requires no 3-way valve (`D07`) switching.
    - If `hot_water_temp_c (B8) > outlet_temp_c (B2)` when the circulation pump restarts in the morning, heat flows **out of the DHW tank into the CO loop** (bleeding COP=1.0 electric heat into space heating and temporarily elevating `inlet_temp_c` / narrowing `B2 - B1`). The Phase 3 FastAPI + single-file HTML dashboard and Phase 4 diagnostics should track `B8 - B2` on morning startup and avoid misinterpreting that transient as reduced heat pump output.
- **Verified Modbus & Modeling Caveats:**
  - `FC03 182..187` stays frozen (not an advancing RTC); host UTC timestamps are authoritative.
  - `FC04` is completely unused (all zeros).
  - `FC03@333..335` report BLDC inverter motor output (`motor_power_kw` in `0.1 kW` steps, `motor_voltage_v`, `motor_current_a` with ~0.2 A idle offset zeroed when `comp_act_speed_rps == 0` or `motor_voltage_v == 0`).
  - `chassis_heater_w` defaults to `0.0` until `D05` (`FC02@9`) is physically verified; `D08` (terminal pump) and `D09` (backup electric heater) remain unmapped in `raw_fc02_0_14_mask` / `raw_fc02_178_186_mask`.

## 4. Open Items & Next Actions

- [ ] Run `@pytest.mark.integration` against running Docker `timescaledb` and merge `phase-2/core-pipeline` into `main`.
- [ ] Verify EW11 network hardening (disable Telnet port 23, change default `admin/admin`, block EW11 MAC WAN egress on router).
- [ ] Collect 24–48 h of continuous `telemetry_fast` data to correlate `unit_status_candidate` (`FC03@217`, observed `1` active vs `6` overnight idle), `FC02` transitions (already observed overnight idle drops on bits `0`, `8`, `9`, `178`, `183` and `0->1` on bit `1`), and verify `D05` (`FC02@9`).
- [ ] Calibrate `power_calibration` constants against physical clamp-meter / utility measurements when available.

## 5. Implementation Journal

### 2026-12-26 — Phase 2 Core Pipeline Build & Live Docker Startup

- **Completed:** Built the Phase 2 core pipeline on `phase-2/core-pipeline` (`27c9033`..`e01cbf0`): unified `raw_blocks` schema and FW 2325 poll tiers in `config/registers.yaml` (`27c9033`, merged via PR #1), virtual power model & gap-capped trapezoidal basis integrator (`9ce004e`), unified tier batch planner, FW 2325 mock, slow differ & `TwoTierPoller` (`6942a63`), TimescaleDB transactional migration runner (`001_initial_schema.sql`) & repository (`3c0700d`), `sprsun poll` / `db` / `energy` CLI (`0d0d4bc`), `Dockerfile` + `docker-compose.yml` (`f29b13f`), opt-in `@pytest.mark.integration` suite (`8e7a6ad`), and `psycopg` autocommit fix for top-level transaction commits (`e01cbf0`).
- **Verified / Live Observations:** Brought up Docker Compose (`timescaledb` + `poller`); `001_initial_schema.sql` applied cleanly and both containers reported healthy. Live 5-request fast cycles measured ~1342 ms RTT with 0 retries. Captured first overnight shutdown at `20:00 UTC` (`21:00 CET`): `pump_output_pct=0`, `hot_water_temp_c=42.2 °C`, `unit_status_candidate=6` (vs `1` active), `drive_temp_candidate=23.1 °C`, with `FC02` drops on bits `0`, `8`, `9`, `178`, `183` and `0->1` on bit `1`.
- **Decisions / Caveats:** Deferred Continuous Aggregates (`15m`/`1h`/`1d`) from Phase 2; persisting linear basis columns in `telemetry_fast` allows retroactive `power_calibration` updates without rewriting history. Enabled `autocommit=True` on `psycopg` connections (`e01cbf0`) so explicit transaction blocks commit top-level rather than opening nested savepoints.
- **Architectural Decision (Phase 3 Pivot):** Replaced Grafana with a lightweight **FastAPI backend + single-file HTML frontend (ECharts or uPlot)** served directly by FastAPI (no Node/React build step). Rationale: eliminates duplicating virtual power/calibration formulas in PostgreSQL views (reuses `StorageRepository` and `energy/integrator.py` directly), avoids Grafana container/auth/JSON-provisioning overhead while staying fast and lightweight on a mini-server and mobile browsers, and provides a clean REST API and interactive UI foundation for Phase 4 calibration controls and AI diagnostic reports.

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
