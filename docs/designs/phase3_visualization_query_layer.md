# Phase 3: Visualization & Query Layer — Read-Only FastAPI Service & Static ECharts Dashboard

*   **Author:** mgt323
*   **Status:** Proposed
*   **Date:** 2026-12-26

--------------------------------------------------------------------------------

## Overview

Phase 2 established a continuous, read-only data collection pipeline for the **Sprsun Select CGK-025V3L** heat pump (Carel controller, firmware `2325`) via the **Elfin-EW11** RS485-to-Modbus-TCP gateway, storing 25 s telemetry, raw `FC02` bitmasks, pre-integrated trapezoidal energy basis columns, poller diagnostics, and slow-tier configuration snapshots in TimescaleDB. Currently, inspecting that data requires running CLI commands (`sprsun energy`, `sprsun db status`) or writing manual SQL queries.

Phase 3 adds a read-only **FastAPI** HTTP/JSON service running in its own Docker Compose container (`0.0.0.0:8080` on the home LAN, later reachable remotely over Tailscale). The service imports `storage/` and `energy/integrator.py` directly so electrical power and kWh formulas remain in one place, exposes register and relay metadata directly from `config/registers.yaml`, and serves a zero-build static web dashboard (plain HTML, CSS, JavaScript, and a locally vendored copy of **Apache ECharts 5.6.0**) designed for desktop and mobile browsers without internet CDN dependencies.

## Domain & Phase 2 Terminology

For full Phase 2 schema and integration details, see [phase2_core_pipeline.md](./phase2_core_pipeline.md) and [registers.yaml](../../config/registers.yaml).

| Term | Definition in This System |
| :--- | :--- |
| **DHW / CO** | Domestic Hot Water (`300 L` tank, upper coil in series upstream of space heating, lower coil on solar thermal, independent `2 kW` immersion heater running `19:50–21:00` local time) and Central Heating / space heating (`CO`) loop. |
| **Probes `B1–B9` & derived columns** | Carel analog probes: temperatures `B1` (`inlet_temp_c`), `B2` (`outlet_temp_c`), `B3` (`outdoor_temp_c`), `B4` (`discharge_gas_temp_c`), `B5` (`suction_gas_temp_c`), `B8` (`hot_water_temp_c`), `B9` (`coil_temp_c`); refrigerant pressures `B6` (`discharge_pressure_bar`), `B7` (`suction_pressure_bar`). `telemetry_fast` also stores Phase 2 controller-derived columns `evaporation_temp_c` (`FC03@206`) and `suction_superheat_k` (`FC03@211`). |
| **Virtual power & `VI` vs. `Direct`** | Software-estimated AC electrical draw (no physical DIN sub-meter installed yet). `Direct` scales inverter motor power (`FC03@333`, `0.1 kW` steps) by inverter efficiency plus active overhead; `VI` computes smoother 3-phase power $\sqrt{3} \cdot U \cdot I \cdot \cos\varphi$ from `motor_voltage_v` (`FC03@334`) and `motor_current_a` (`FC03@335`, zeroed at idle to remove a `~0.2 A` offset). |
| **Pre-integrated basis columns (`BasisIntegrals`)** | Per-interval trapezoidal deltas persisted on each `telemetry_fast` row (`valid_hours`, `compressor_run_hours`, `motor_kwh_raw`, `motor_vi_kvah`, `fan_on_hours`, `fan_cubic_hours` normalized to a fixed `1000 RPM` base so the `power_calibration.fan_ref_rpm` constant stays retroactively calibratable, `pump_on_hours`, `pump_cubic_hours`, and heater hours). Summing them in SQL and evaluating `energy/integrator.py` against `power_calibration` yields retroactive kWh without rewriting history. |
| **`gap_capped` / `gap_capped_count`** | Flag set to `true` on `telemetry_fast` when the time delta since the previous valid sample exceeds `max_gap_s` (`300 s`, or on the first sample after restart). Capped intervals contribute `0.0` to all basis integrals and `valid_hours` so outages do not fabricate kWh. |
| **Fixed-speed pump (`Speed 3`)** | The circulation pump is a fixed 3-speed AC pump running at Speed 3 (`93 W`). Carel still reports `pump_output_pct` (`100%` active / `0%` off), while `power_calibration` sets `pump_min_w = 93.0, pump_var_w = 0.0` to model constant draw when active. |
| **`FC01`–`FC04` & Carel `FC02` outputs** | Read-only Modbus function codes (`FC01` Coils, `FC02` Discrete Inputs, `FC03` Holding Registers, `FC04` Input Registers). On Carel FW 2325, digital inputs (`Id1–Id5` at `0..4`) and digital outputs (`D02–D07` at `6..11`, plus status bits `178..186`) are all exposed via `FC02` and captured in `raw_fc02_0_14_mask` (bits `0..14`) and `raw_fc02_178_186_mask` (bits `0..8` for addresses `178..186`). |
| **`config_snapshots`** | Slow-tier (`900 s`) reads of `FC03 0..50`, `FC03 325..329`, and `FC01 0..59`. Persisted only on `startup`, `changed` (storing `fc{fc}:{addr}` old/new diffs), or periodic `audit` (`86400 s`). |

## The Problem

Operating and tuning the heat pump using only Phase 2's CLI and raw SQL tables leaves five practical gaps:

1.  **No live browser view on desktop or phone:** Checking temperatures (`B1–B5`, `B8–B9`), pressures (`B6–B7`), compressor speed, fan and pump activity, and instantaneous electrical draw requires running terminal queries rather than opening a browser dashboard with live refresh.
2.  **Slow correlation of unmapped `FC02` relays and candidate registers:** Unverified `FC02` bits (`0..14` and `178..186`, including `D05` chassis heater and defrost/run indicators) and unverified holding registers (`unit_status_candidate` at `FC03@217`, `drive_temp_candidate` at `FC03@208`) are persisted as integer bitmasks and JSONB. Correlating which bit toggled during a defrost or overnight shutdown against temperatures and compressor speed is tedious without synchronized multi-panel timelines.
3.  **Site-specific hydraulic and maintenance blind spots:**
    *   Because the `300 L` DHW tank upper coil sits in series upstream of the CO loop—with an independent `2 kW` immersion heater running `19:50–21:00` local time and lower-coil solar thermal input—morning restarts after overnight shutdown and sunny daytime idle periods can bleed tank heat into the CO circuit (`B8 > B2`), temporarily narrowing `B2 - B1`. Without dedicated `B8 - B2` tracking, that transient looks like weak heat pump output.
    *   Because no mesh strainer or magnetic separator is installed before the monoblock, long-term upward drift in steady-state `B2 - B1` (ΔT) at constant Speed 3 circulation pump flow is the primary early warning of plate heat exchanger fouling. Raw `B2 - B1` cannot be read directly over a season because defrosts, morning tank bleeds, and winter-vs-autumn compressor load differences mask gradual drift.
4.  **UTC-aligned daily rollups and opaque link/config health:** `StorageRepository.query_energy()` currently calls `time_bucket('1 day', ts)` in UTC, splitting Polish local heating days (`Europe/Warsaw`, including the `19:50–21:00` immersion heater and `20:00–05:00` shutdown) across two calendar dates. Meanwhile, Elfin-EW11 Wi-Fi latency spikes, retries, coverage gaps (`gap_capped`), manual wall-panel changes in `config_snapshots`, and active `power_calibration` constants have no quick visual inspection view.
5.  **Formula duplication and operational overhead of generic BI stacks:** Deploying Grafana directly over PostgreSQL would require duplicating `energy/integrator.py`'s virtual power equations in SQL views, maintaining provisioned dashboard JSON and Grafana auth/containers, and working around Grafana's limits when Phase 4 introduces interactive `power_calibration` tuning and AI diagnostic views.

## Goals

*   **Maintain read-only safety across Modbus, HTTP, and PostgreSQL:**
    *   Preserve the AST zero-write Modbus guard (`tests/test_readonly_guard.py`).
    *   Expose read-only `GET` API endpoints (no `POST`, `PUT`, `PATCH`, or `DELETE` routes; verified by a Phase 3 route-method unit test).
    *   Set PostgreSQL `default_transaction_read_only = on` on the API's connection pool as an accidental-write guardrail at the database session level.
    *   Run the API in a dedicated Docker Compose container (`api`) on `sprsun_net`, bound to `0.0.0.0:8080`, isolating web traffic, crashes, and slow queries from the 25 s RS485 `poller` container.
*   **Keep one source of truth for power math and register metadata:**
    *   Import `energy/integrator.py` and shared storage query helpers directly in the API service; avoid duplicating `power_calibration` equations in SQL views or JavaScript.
    *   Serve register names, `series_key` mappings, units, `verified` flags, and `FC02` bit definitions from `config/registers.yaml` via `/api/v1/metadata` so the frontend contains no hardcoded Modbus addresses, bit positions, or key translation tables.
*   **Deliver a zero-build, offline-capable static dashboard using locally vendored Apache ECharts 5.6.0:**
    *   Serve plain static HTML, CSS, and JavaScript files directly from FastAPI with no Node.js/npm build toolchain and no runtime requests to external CDNs.
    *   Support synchronized crosshairs (`echarts.connect`) across temperature, power, and relay panels, touch zoom/pan on mobile screens, and a `VI` vs. `Direct` compressor power model toggle (defaulting to `power_calibration.default_comp_model`).
*   **Support adaptive multi-horizon time windows with local-time daily buckets:**
    *   `6h` and `24h` presets: raw 25 s samples with 25 s incremental tail refresh and a pause button.
    *   `7d` preset: `15m` downsampled buckets (with `5m` selectable).
    *   `30d` preset: `1h` downsampled buckets.
    *   `90d`, `Season` (`180 d`), and custom presets: `1d` buckets aligned to a configurable `display_timezone` (default `Europe/Warsaw`) via TimescaleDB `time_bucket('1 day', ts, display_timezone)`, while keeping all JSON wire timestamps in ISO-8601 UTC.
*   **Provide targeted operational and diagnostic views:**
    *   **Live overview:** Current temperatures (`B1–B5`, `B8–B9`), pressures (`B6–B7`), instantaneous component power breakdown (compressor, fan, pump, heaters, standby), actuator status, and data freshness/staleness indicator.
    *   **Hydraulic & transient tracking:** `B8 - B2` morning DHW-to-CO transient series and `B2 - B1` (ΔT) series.
    *   **`FC02` relay timelines:** Stepped raw bit waveforms on `6h`/`24h`, switching to per-bucket duty-cycle percentage (`%`) plus an `any_active` boolean flag on `7d`/`30d`/`90d`/`Season` so brief events (such as 3-minute defrost cycles) remain visible without `LAG()` duration window queries.
    *   **Energy breakdowns:** Stacked `15m`/`1h`/`1d` kWh charts by component (compressor, fan, pump, crank/chassis/backup heaters, standby) with valid-hours coverage percentage and `gap_capped` counts.
    *   **Season fouling watchpoint:** Dedicated daily median ΔT (`B2 - B1`) chart filtered to steady-state heating (`comp_act_speed_rps > 0`, `motor_voltage_v > 0`, `pump_output_pct > 0`, active outdoor fan to exclude defrosts, `outlet_temp_c > inlet_temp_c`, and `outlet_temp_c >= hot_water_temp_c - 0.5` to exclude morning `B8 > B2` tank bleeds), segmented across 3 narrow compressor load bands (`low`, `mid`, `high`) with `outdoor_temp_c` on a secondary axis.
    *   **Link diagnostics & read-only system state:** Poller/EW11 latency, retry, and error trends from `poll_diagnostics`; recent `config_snapshots` change diffs; and a read-only table of the active `power_calibration` row.
*   **Meet latency budgets via direct TimescaleDB queries without Continuous Aggregates or an in-memory cache:**
    *   Target an x86-64 mini-PC (i5-8500T class, 8–16 GB RAM, SSD) where a ~600k-row heating season is expected to stay warm in PostgreSQL shared buffers / OS page cache (see latency targets in `Non-Functional Requirements`).
    *   Use a dedicated pooled `ReadOnlyStorageRepository` (`psycopg_pool.ConnectionPool`, `max_size=6`) with an API-specific `statement_timeout_ms` (`15000 ms`, leaving the poller's `5000 ms` timeout untouched) and single calibration lookup per request.
*   **Maintain hermetic offline testability:**
    *   Keep default `uv run pytest -v` offline (API unit tests using FastAPI `TestClient` with fake/in-memory repositories, plus YAML metadata, instantaneous-power, and fouling band-inversion tests) alongside opt-in `@pytest.mark.integration` tests against Docker TimescaleDB.

## Non-Goals

*   **No Modbus writes or wall-panel control:** Phase 3 never talks to the Elfin-EW11 gateway; it reads only from TimescaleDB and `config/registers.yaml`.
*   **No application-layer authentication or HTTPS termination:** Binding `0.0.0.0:8080` assumes a trusted home LAN; remote access is provided externally via Tailscale VPN.
*   **No `power_calibration` editing or interactive what-if simulation:** Mutating calibration rows or previewing hypothetical constants in the UI belongs to Phase 4.
*   **No TimescaleDB Continuous Aggregates, Grafana, or in-memory response caching:** Direct queries over `telemetry_fast` avoid cache-invalidation complexity and CAGG migration overhead unless future measured latency justifies them.
*   **No multivariate COP/thermal modeling, AI diagnostics, or webhook alerting:** Full regression models of ΔT(P_el, T_out, T_in), glycol-adjusted COP, automated anomaly reports, and alerting belong to Phase 4.
*   **No Node.js, npm, TypeScript, or bundler step:** All frontend code is authored directly as plain static assets.
*   **No physical DIN energy meter ingestion driver:** Phase 3 does not collect external meter data (though nullable `ext_power_w` / `ext_energy_kwh` columns remain compatible for future display).

## Resolved Design Decisions

*   **Zero-build static frontend with locally vendored Apache ECharts 5.6.0:** Serve plain static `.html`, `.css`, and `.js` files plus a locally vendored `echarts.min.js` (`5.6.0`) directly from FastAPI (`GZipMiddleware` enabled). No Node.js/npm build step and no external CDN requests at runtime.
*   **Container isolation and dedicated pooled read-only repository:** Run the API in its own Docker Compose container (`api`, bound to `0.0.0.0:8080` on LAN, later accessible via Tailscale). Keep `StorageRepository` (`storage/repository.py`) focused on Phase 2 single-connection poller/CLI usage, and isolate API queries in `ReadOnlyStorageRepository` (`storage/read_repository.py`) backed by a single `psycopg_pool.ConnectionPool` (`min_size=1, max_size=6`) configured with `-c default_transaction_read_only=on` (accidental-write guardrail) and `-c statement_timeout=15000` (leaving the poller's `5000 ms` timeout untouched).
*   **No in-memory response cache in Phase 3:** Do not include an in-memory cache module or cache configuration knobs. For 1–2 LAN users on an x86-64 SSD host (8–16 GB RAM), direct PostgreSQL reads avoid cache-stampede risks, untriggered `power_calibration.updated_at` staleness, and stale `/api/v1/live` readings. Keep `ORDER BY is_active DESC, id DESC LIMIT 1` in `get_active_calibration()` so an accidental `is_active = FALSE` SQL update falls back safely rather than breaking energy queries, and execute calibration lookup and energy SQL on the same checked-out connection inside `query_energy()`.
*   **Local-time daily buckets with UTC wire timestamps:** Pass configurable `display_timezone` (default `Europe/Warsaw`) into TimescaleDB `time_bucket('1 day', ts, tz)` and compute calendar-day `bucket_end` using `zoneinfo.ZoneInfo(tz)` so 23 h and 25 h CET/CEST daylight-saving transitions compute accurate coverage percentages while returning ISO-8601 UTC timestamps in JSON.
*   **Adaptive `FC02` relay representation:** Render stepped raw 0/1 waveforms on `6h`/`24h` and switch to per-bucket duty-cycle `%` bar charts plus `any_active` boolean flags on `7d`/`30d`/`90d`/`Season` (computed in a single SQL pass via bitwise masks, without `LAG()` duration window functions).
*   **Season ΔT fouling load-band segmentation:** Invert active `PowerCalibration` kW band bounds in Python (`energy/integrator.py`) into raw SQL thresholds (`motor_power_kw` for `direct`, `motor_voltage_v * motor_current_a` for `vi`) before querying `telemetry_fast`, generating band `FILTER` clauses dynamically from `fouling_bands_kw` and masking `median_delta_t_c` to `None` whenever `sample_count < min_samples`. Even prior to clamp-meter calibration, tracking relative ΔT drift within constant `vi` bands provides early fouling visibility given the lack of a strainer or magnetic separator.
*   **Defrost-exclusion fan predicate parity:** Use `COALESCE(NULLIF(dc_fan2_feedback_rpm, 0), dc_fan1_feedback_rpm, 0) > 0` in the Season steady-state filter to match `energy/integrator.py`'s `resolve_fan_rpm()` precedence (`dc_fan2_feedback_rpm` is the primary active feedback channel on FW 2325, falling back to `dc_fan1_feedback_rpm`) while excluding defrost cycles when outdoor fans stop.

## Critical User Journeys (CUJs)

### CUJ 1: Live Operational Check and Morning DHW-to-CO Transient Inspection

*   **Given:** The Docker Compose stack (`timescaledb`, `poller`, `api`) is running on the mini-PC, collecting 25 s telemetry, and the user opens `http://<host>:8080` on a phone or desktop browser over LAN or Tailscale.
*   **When:** The dashboard loads the default `24h` view (with `6h` one click away), fetching incremental tail updates every 25 s, and the user zooms into the `05:00–07:00` local-time restart window after the overnight shutdown and hovers across the temperature and power charts.
*   **Then:**
    *   The live KPI bar displays current temperatures (`B1–B5`, `B8–B9`), pressures (`B6–B7`), instantaneous component power (W) evaluated via `energy/integrator.py`, compressor/fan/pump/heater states, and sample age.
    *   Synchronized crosshairs move together across temperatures (`B1`, `B2`, `B3`, `B8`, `B8 - B2`, `B2 - B1`), instantaneous power, and `FC02` relay timelines.
    *   When `B8 > B2 + 0.5 °C` right after pump restart, the `B8 - B2` trace highlights heat bleeding from the DHW tank into the CO loop so the user distinguishes tank bleed from reduced compressor output.
    *   Incremental 25 s tail appends preserve the active zoom window, and clicking the pause toggle suspends auto-refresh.

### CUJ 2: Correlating Unverified `FC02` Relays and Short Defrost Events

*   **Given:** Multi-day telemetry with raw `FC02 0..14` and `178..186` bitmasks and candidate registers (`unit_status_candidate`, `drive_temp_candidate`) exists in `telemetry_fast`, and bit descriptions are defined in `config/registers.yaml`.
*   **When:** The user inspects the `24h` view to observe an overnight shutdown or defrost transition, and then switches to `7d` and `30d` to check how often defrosts and heaters ran.
*   **Then:**
    *   All relay labels and `verified` badges are populated from `/api/v1/metadata` (no hardcoded bit numbers in JS).
    *   On `6h`/`24h`, each relay renders as a stepped 0/1 timeline synchronized with `B9` (`coil_temp_c`), `comp_act_speed_rps`, and `unit_status_candidate`.
    *   On `7d`/`30d`/`90d`/`Season`, each relay switches to a bucket duty-cycle percentage (`%`) bar chart with an `any_active` tooltip indicator so a 3-minute defrost or brief heater pulse remains visible instead of vanishing into downsampling.

### CUJ 3: Reviewing Local-Time Daily Energy Breakdown and Toggling Power Models

*   **Given:** Continuous telemetry and pre-integrated basis columns exist across multiple days, and `display_timezone` is configured to `Europe/Warsaw`.
*   **When:** The user opens the Energy panel on `24h` (`1h` bars), `7d` (`1h` bars, with `1d` selectable), or `30d` (`1d` bars), and toggles the power model selector from `VI` to `Direct`.
*   **Then:**
    *   Daily (`1d`) bars align to local `Europe/Warsaw` midnight (preserving 23 h and 25 h DST day boundaries) so each bar contains one complete Polish heating day including evening immersion/shutdown behavior.
    *   Stacked bars show kWh broken down by compressor, fan, pump, heaters, and standby, alongside coverage `%` and `gap_capped` counts.
    *   Toggling `VI` vs. `Direct` recalculates compressor and total kWh using `energy/integrator.py` and the active `power_calibration` row without altering database state.

### CUJ 4: Monitoring Seasonal Plate Heat Exchanger Fouling (ΔT Trend)

*   **Given:** Weeks or months of heating-season data exist in `telemetry_fast` at constant Speed 3 circulation pump operation.
*   **When:** The user selects the `Season` (or `90d` / custom multi-month) preset and inspects the dedicated ΔT fouling trend graph.
*   **Then:**
    *   Defrost cycles, idle periods, and morning `B8 > B2` tank bleeds are excluded by the deterministic steady-state SQL filter, and day-bands with fewer than `min_samples` samples are masked to `null`.
    *   The chart plots daily median `B2 - B1` (ΔT) separately across 3 narrow compressor load bands (`low`, `mid`, `high`) with `outdoor_temp_c` on the secondary axis, allowing apples-to-apples comparison over months to spot gradual upward fouling drift.

### CUJ 5: Triaging Poller/EW11 Link Health, Config Changes, and Active Calibration

*   **Given:** `poll_diagnostics`, `config_snapshots`, and `power_calibration` contain live records from the running `poller` container.
*   **When:** The user opens the Diagnostics & System tab after noticing a data gap or after someone adjusted a setting on the Carel wall panel.
*   **Then:**
    *   The diagnostics view displays fast and slow poll success rates, latency percentiles/trends, retries, and recent error records.
    *   The `config_snapshots` table lists recent `startup`/`changed`/`audit` snapshots with structured diffs of modified addresses labeled from `config/registers.yaml` (falling back to raw `FC03@<addr>` / `FC01@<addr>` for unmapped settings).
    *   The `power_calibration` panel displays the currently active calibration constants and `updated_at` timestamp in read-only format.

## Technical Plan (Architecture)

### 1. System Topology & Process Isolation

Phase 3 adds a third container (`api`) to `docker-compose.yml` on the existing `sprsun_net` bridge network, built from the same `Dockerfile` as `poller` with `command: ["serve"]`. The `api` process never imports or touches Modbus transports; it reads exclusively from TimescaleDB (via a read-only PostgreSQL connection pool) and the read-only mounted `config/registers.yaml`.

```mermaid
flowchart LR
    subgraph "Home LAN / Tailscale VPN"
        BR["Desktop & Mobile Browser\n(Plain HTML/CSS/JS + Vendored ECharts 5.6.0)"]
    end

    subgraph "Docker Compose Stack (sprsun_net)"
        API["api Container\nFastAPI + Uvicorn (0.0.0.0:8080)\nSync Threadpool"]
        PL["poller Container\n25 s Fast / 900 s Slow RS485 Poller\n(5000 ms DB Timeout)"]
        TS[("timescaledb Container\nPostgreSQL 17 + TimescaleDB 2.18")]
        YAML["config/registers.yaml\n(Mounted :ro)"]
    end

    EW["Elfin-EW11\n192.168.0.207:502"]

    BR <-->|"HTTP GET / JSON + GZip\n(25 s Tail Poll + History)"| API
    YAML -->|"Register & FC02 Metadata"| API
    YAML -->|"Poll Tier Definitions"| PL
    API -->|"psycopg_pool (max=6)\ndefault_transaction_read_only=on\nstatement_timeout=15000 ms"| TS
    PL -->|"Batch INSERT"| TS
    EW -->|"FC01-FC04 Read-Only"| PL
```

Separating `api` from `poller` ensures that an expensive Season query, a burst of mobile refreshes, or an API restart cannot stall or interrupt the 25 s RS485 polling schedule.

### 2. Package Boundaries & Reuse of Phase 2 Core

Phase 3 extends `src/sprsun_monitor/` while preserving the separation between core libraries (`energy/`, `storage/`, `registers/`, `config.py`) and delivery layers (`cli/`, `api/`):

*   `src/sprsun_monitor/energy/` — Add two pure helpers alongside `evaluate_basis_energy()`:
    *   `evaluate_instantaneous_power(sample: PowerSample, cal: PowerCalibration) -> ComponentPower` (delegates directly to `evaluate_basis_energy()`, zero duplicated formulas).
    *   `invert_comp_power_band_kw(low_kw: float, high_kw: float, cal: PowerCalibration, model: Literal["vi", "direct"]) -> tuple[float, float]` (validates `0 <= low_kw < high_kw` and converts calibrated AC compressor kW bounds into raw SQL filter thresholds).
    *   Extend `PowerCalibration` with optional `updated_at: datetime | None = None` and `notes: str | None = None` (backward-compatible defaults).
*   `src/sprsun_monitor/storage/` — Retain `StorageRepository` for single-connection poller/CLI usage and isolate pooled API queries:
    *   `models.py`: hosts the canonical register-key to `TelemetryFastRow` column mappings (`VERIFIED_FLOAT_FIELDS`, `VERIFIED_INT_FIELDS`, `VERIFIED_BOOL_FIELDS`), imported by both `poller/service.py` and `api/metadata.py` as a single source of truth.
    *   `repository.py` (`StorageRepository`): retains Phase 2 single-connection poller/CLI ownership; updates `get_active_calibration()` to also select `updated_at` and `notes` while preserving `ORDER BY is_active DESC, id DESC LIMIT 1`; extends `query_energy(..., tz: str | None = None)` with TimescaleDB local-time `time_bucket('1 day', ts, %s)` and DST-accurate `ZoneInfo` `bucket_end` inside a single DB operation; extracts shared helpers (`extract_do4_do5()`, `telemetry_row_to_power_sample()`, `_BASIS_AND_COUNT_COLUMNS`, `_query_energy_on_conn()`, `_fetch_active_calibration()`) for reuse by `read_repository.py`.
    *   `read_repository.py` (`ReadOnlyStorageRepository`, new): accepts a required `psycopg_pool.ConnectionPool` whose open/close lifecycle is managed exclusively by FastAPI lifespan. Exposes read-only query methods via `_run_db()`: `ping()`, `get_active_calibration()`, `fetch_latest_telemetry()`, `fetch_latest_diagnostic()`, `query_telemetry_raw()`, `query_telemetry_bucketed()`, `query_energy()`, `query_fouling_daily()`, `query_diagnostics()`, and `query_config_snapshots()`.
*   `src/sprsun_monitor/api/` (new package):
    *   `app.py`: FastAPI application factory (`create_app(...)`), lifespan opening/closing the read-only `ConnectionPool`, `GZipMiddleware`, `CacheControlStaticFiles` mount, and exception handlers (`StorageUnavailableError -> 503`, `StorageTimeoutError -> 504`, `ValueError -> 422`).
    *   `metadata.py`: Derives `/api/v1/metadata` (including `series_key` from the shared storage field mappings and 24-bit `FC02` definitions) and `config_snapshots` diff enrichment from `RegisterMap`.
    *   `routes.py`: `GET`-only route handlers implemented as standard synchronous `def` functions (dispatched by FastAPI/Starlette onto its worker threadpool to match synchronous `psycopg_pool`).
    *   `schemas.py`: Pydantic v2 response contracts for all `/api/v1/*` and `/health` endpoints.
    *   `static/`: Zero-build frontend (`index.html`, `styles.css`, `api.js`, `charts.js`, `app.js`, `vendor/echarts.min.js`).
*   `src/sprsun_monitor/config.py` & `cli/app.py`:
    *   Add `FoulingBand` and `ApiConfig(BaseSettings)` (`SPRSUN_API_*` env vars, plus `registers_path` via `AliasChoices` for `SPRSUN_REGISTERS_PATH`).
    *   Add `sprsun serve` CLI command and optional `--tz` flag on `sprsun energy`.

### 3. Database Concurrency, Read-Only Guardrail & Timezone Handling

#### Connection Pool, Error Mapping & Startup Race Protection
`StorageRepository` holds a single non-thread-safe `self._conn` designed for the sequential `poller` and CLI. Under FastAPI, a dashboard page load issues 4–6 concurrent HTTP requests (`live`, `telemetry`, `energy`, `diagnostics`, `metadata`, `calibration`).

1.  Add `psycopg-pool` to `pyproject.toml` and initialize one `psycopg_pool.ConnectionPool` inside `create_app`'s lifespan context with `min_size=1`, `max_size=6`, `timeout=2.5` (ensuring fast-fail `PoolTimeout -> 503` within Docker's `3 s` `/health` socket budget instead of `psycopg_pool`'s `30 s` default), `open=True`, and `kwargs={"autocommit": True, "connect_timeout": db_cfg.connect_timeout_s, "options": f"-c statement_timeout={api_cfg.statement_timeout_ms} -c default_transaction_read_only=on"}`.
2.  `ReadOnlyStorageRepository._run_db(fn)` checks out a connection with `with self._pool.connection() as conn:` and maps database exceptions:
    *   `psycopg.errors.QueryCanceled` (SQLSTATE `57014`, caught **before** `OperationalError`) -> `StorageTimeoutError` -> HTTP `504 Gateway Timeout`.
    *   `psycopg.errors.UndefinedTable` (SQLSTATE `42P01`, occurring if `api` starts on a fresh volume before `poller` applies `001_initial_schema.sql`) -> `StorageUnavailableError("Database schema not initialized")` -> HTTP `503 Service Unavailable`.
    *   `psycopg.OperationalError`, `psycopg.InterfaceError`, `psycopg_pool.PoolTimeout` -> `StorageUnavailableError` -> HTTP `503 Service Unavailable`.
3.  `-c default_transaction_read_only=on` acts as a PostgreSQL session-level **accidental-write guardrail** (rejecting unintentional `INSERT`/`UPDATE`/`DELETE`/`DDL` with `ReadOnlySqlTransaction`). Because `api` connects using the shared `POSTGRES_USER` (`sprsun`) from `.env`, this is documented as a bug guardrail rather than PostgreSQL privilege isolation.
4.  `get_active_calibration()` retains Phase 2's `ORDER BY is_active DESC, id DESC LIMIT 1` fallback so an accidental `is_active = FALSE` SQL update never breaks energy queries with empty results; when an active row exists, `is_active DESC` selects it deterministically. `query_energy()` runs `_fetch_active_calibration(conn)` and the energy SQL inside one `_run_db()` closure on the same checked-out connection so each request performs a single pool checkout.

#### Local-Time Daily Buckets & DST Safety
TimescaleDB 2.18 natively accepts a third IANA timezone argument on `time_bucket('1 day', ts, %s)` (e.g., `'Europe/Warsaw'`). All API and CLI inputs accepting `tz` validate the string via a shared helper calling `zoneinfo.ZoneInfo(tz)` that catches `(ZoneInfoNotFoundError, ValueError)` and raises `ValueError` (note: `ZoneInfoNotFoundError` subclasses `KeyError`, not `ValueError`, so explicit conversion guarantees HTTP `422` rather than `500`).

For `1d` buckets with `tz` set, a naive `b_end = b_start + timedelta(days=1)` in UTC is off by 1 hour on Poland's 23 h spring-forward and 25 h fall-back DST transition days, skewing `coverage_pct` and creating overlapping or gapped intervals. Instead, `bucket_end` is computed via calendar-day addition in `zone = ZoneInfo(tz)`:

```text
local_start = b_start.astimezone(zone)
local_end   = datetime(local_start.year, local_start.month, local_start.day, tzinfo=zone) + timedelta(days=1)
b_end       = local_end.astimezone(UTC)
```

All timestamps serialized into JSON remain ISO-8601 UTC (`...Z` or `+00:00`); the browser formats axis labels and tooltips in the configured `display_timezone`.

### 4. Power & Fouling Math Extensions (`energy/integrator.py`)

To avoid duplicating virtual power formulas in SQL or JavaScript, two pure functions are added to `energy/integrator.py`:

#### Instantaneous Component Power (`evaluate_instantaneous_power`)
Rather than rewriting all 8 component equations, `evaluate_instantaneous_power(sample, cal)` reuses `_instantaneous_basis(sample)` and `evaluate_basis_energy()` directly:

```text
unit_basis = BasisIntegrals(valid_hours=1.0, **_instantaneous_basis(sample))
kwh_per_hr = evaluate_basis_energy(unit_basis, cal)
# Each component kWh/h * 1000.0 == instantaneous component Watts
```

Because `evaluate_instantaneous_power()` delegates directly to `_instantaneous_basis()` and `evaluate_basis_energy()`, the `~0.2 A` idle-current zeroing (`is_compressor_active`), fan feedback precedence (`resolve_fan_rpm`), `1000 RPM` fan cubic normalization, and fixed-speed pump treatment (`pump_min_w = 93.0, pump_var_w = 0.0`) remain identical between live Watts and integrated kWh.

For downsampled telemetry buckets (`5m`/`15m`/`1h`/`1d`), average component power in Watts is derived from the bucket's summed basis integrals via `evaluate_basis_energy(bucket_basis, cal)`:
`avg_component_w = (component_kwh * 1000.0) / bucket_basis.valid_hours` when `valid_hours > 0` (else `null`).

#### Season Fouling Load-Band Inversion (`invert_comp_power_band_kw`)
Given a requested calibrated AC compressor power band `[low_kw, high_kw)` (validated `0.0 <= low_kw < high_kw`, raising `ValueError` otherwise) and active `PowerCalibration`:

*   **`direct` model** (raw SQL expression: `motor_power_kw`):
    `raw_kw(p_kw) = max(0.0, (p_kw - cal.inverter_active_overhead_w / 1000.0) * cal.inverter_efficiency)`
*   **`vi` model** (raw SQL expression: `motor_voltage_v * motor_current_a` in V·A):
    `raw_va(p_kw) = max(0.0, ((p_kw - cal.inverter_active_overhead_w / 1000.0) * 1000.0 * cal.inverter_efficiency) / (sqrt(3) * cal.motor_pf))`

`ReadOnlyStorageRepository.query_fouling_daily()` builds `COUNT(*) FILTER` and `PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY delta_t_c) FILTER` columns dynamically from the validated `raw_bands` list (no hardcoded `b0..b2`), passing only numeric thresholds as `%s` SQL parameters:

```sql
WITH steady AS (
    SELECT
        time_bucket('1 day', ts, %s) AS day_start,
        (outlet_temp_c - inlet_temp_c) AS delta_t_c,
        outdoor_temp_c,
        /* direct: motor_power_kw  |  vi: (motor_voltage_v * motor_current_a) */
        <raw_load_expr> AS raw_load
    FROM telemetry_fast
    WHERE ts >= %s AND ts < %s
      AND comp_act_speed_rps > 0
      AND motor_voltage_v > 0
      AND pump_output_pct > 0
      AND COALESCE(NULLIF(dc_fan2_feedback_rpm, 0), dc_fan1_feedback_rpm, 0) > 0
      AND outlet_temp_c > inlet_temp_c
      AND outlet_temp_c >= hot_water_temp_c - 0.5
)
SELECT
    day_start,
    AVG(outdoor_temp_c) AS avg_outdoor_temp_c,
    /* Dynamically generated per band i in raw_bands: */
    COUNT(*) FILTER (WHERE raw_load >= %s AND raw_load < %s) AS band_i_n,
    PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY delta_t_c)
        FILTER (WHERE raw_load >= %s AND raw_load < %s) AS band_i_median_dt
FROM steady
GROUP BY 1
ORDER BY 1;
```

Default bands (`DEFAULT_FOULING_BANDS_KW`): `low` (`0.8–1.2 kW`), `mid` (`1.2–1.8 kW`), `high` (`1.8–2.6 kW`), with `min_samples = 10`. In Python, whenever `sample_count < min_samples` (or `high_raw <= low_raw` due to clamping below overhead), `median_delta_t_c` is explicitly masked to `None` while preserving the raw `sample_count`.

**Known modeling caveats:** (1) Under `model="direct"`, `motor_power_kw` (`FC03@333`) is quantized in `0.1 kW` steps, so `model="vi"` provides finer load-band separation; (2) single-row steady-state filtering does not exclude rapid ramp-rate or immediate post-defrost settling transients (full multivariate modeling is deferred to Phase 4).

### 5. HTTP / JSON API Contract (`/api/v1`)

All API endpoints expose `GET` only (Starlette static mounts also serve `HEAD`; a Phase 3 unit test verifies no `POST`, `PUT`, `PATCH`, or `DELETE` routes exist). Responses use `GZipMiddleware(minimum_size=1000)` and ISO-8601 UTC timestamps.

| Endpoint | Query Parameters | Purpose & Response Shape |
| :--- | :--- | :--- |
| `GET /health` | None | Catches `StorageUnavailableError`/`StorageTimeoutError` locally. Verifies DB connectivity (`SELECT 1`) and schema readiness (`to_regclass('public.telemetry_fast') IS NOT NULL`); returns `HealthResponse`: `{status: "ok"\|"degraded", db_ok, schema_ok, latest_sample_ts, sample_age_s}` (`200` when `db_ok and schema_ok`, `503` otherwise). |
| `GET /api/v1/metadata` | None | Built from `config/registers.yaml` + `ApiConfig` (`MetadataResponse`): `device` (`DeviceMetadata` from `registers/schema.py`), `display_timezone`, `fast_interval_s`, `fouling_bands_kw`, `registers` (each with `key`, `series_key`, `name`, `unit`, `group`, `verified`, `notes`), and `fc02_bits` (ordered 24-entry list for `0..14` and `178..186` with `key`, `label`, `address`, `mask_group`, `bit_offset`, `verified`). |
| `GET /api/v1/live` | `model=vi\|direct` (optional) | Returns HTTP `200` `LiveResponse`: `{has_data: bool, ts, sample_age_s, is_stale, temperatures: {inlet_temp_c, outlet_temp_c, outdoor_temp_c, discharge_gas_temp_c, suction_gas_temp_c, hot_water_temp_c, coil_temp_c, evaporation_temp_c, suction_superheat_k, delta_t_c, dhw_minus_outlet_c}, pressures: {discharge_pressure_bar, suction_pressure_bar}, actuators: {comp_req_capacity_pct, comp_act_capacity_pct, comp_act_speed_rps, fan_output_pct, dc_fan1_feedback_rpm, dc_fan2_feedback_rpm, fan_rpm, pump_output_pct}, candidates: dict[str, int \| float \| bool], fc02: dict[str, bool \| None], power_w: ComponentPower, selected_model, ext_power_w, latest_diagnostic: PollDiagnosticRow\|null}`. When `telemetry_fast` is empty, returns `200` with `has_data: false`, `is_stale: true`, `candidates: {}`, `fc02: {}`, and `null` for `ts`, `sample_age_s`, `temperatures`, `pressures`, `actuators`, `power_w`, `ext_power_w`, and `latest_diagnostic`. |
| `GET /api/v1/telemetry` | `preset=6h\|24h\|7d\|30d\|90d\|season` (default `24h`) or `start` & `end`, `resolution=auto\|raw\|5m\|15m\|1h\|1d`, `model=vi\|direct`, `tz` | **Columnar payload** (`TelemetryResponse`, avoiding repeating 30+ keys across 3,456 daily 25 s rows and mapping directly into ECharts `dataset.source`; `ts` contains sample timestamps in `raw` mode and `bucket_start` timestamps in bucketed modes; bucketed `delta_t_c` and `dhw_minus_outlet_c` are derived from bucket averages when both probes are non-null): `{start, end, resolution, tz, model, sample_count, ts: [...], gap_capped: [...] (raw only; null on bucketed), series: {inlet_temp_c, outlet_temp_c, outdoor_temp_c, hot_water_temp_c, coil_temp_c, discharge_gas_temp_c, suction_gas_temp_c, evaporation_temp_c, suction_superheat_k, delta_t_c, dhw_minus_outlet_c, discharge_pressure_bar, suction_pressure_bar, comp_act_speed_rps, comp_req_capacity_pct, comp_act_capacity_pct, fan_rpm, pump_output_pct, unit_status_candidate (raw only), drive_temp_candidate (raw only), power_total_w, power_comp_w, power_fan_w, power_pump_w, power_heaters_w (chassis_heater_w+crank_heater_w+backup_heater_w), power_standby_w, ext_power_w}, relays: {mode: "stepped"\|"duty_cycle", bits: {<bit_key>: {values: [...]} or {duty_pct: [...], any_active: [...]}}}}`. |
| `GET /api/v1/energy` | `preset` (default `24h`) or `start` & `end`, `bucket=auto\|raw\|15m\|1h\|1d`, `model=vi\|direct`, `tz` | Returns `EnergyResponse` (extending `EnergySummary` from `query_energy(..., tz=tz)` with `tz: str`, echoed on all buckets), preserving full component kWh breakdown, `valid_hours`, `coverage_pct`, and `gap_capped_count`. `bucket=raw` returns one whole-window aggregate (`buckets: []`) across `[start, end)` and is allowed on any valid span `<= 400 d`. |
| `GET /api/v1/fouling` | `preset=season\|90d\|30d` (default `season`; `422` for `6h`/`24h`/`7d`) or `start` & `end`, `model=vi\|direct`, `tz`, `min_samples=10` (`1..500`) | Daily steady-state fouling series (`FoulingResponse`): `{start, end, tz, model, min_samples, bands: [{id, label, low_kw, high_kw}], days: [...], avg_outdoor_temp_c: [...], series: {<band_id>: {median_delta_t_c: [...], sample_count: [...]}}}`. |
| `GET /api/v1/diagnostics` | `preset` (default `24h`) or `start` & `end`, `bucket=auto\|15m\|1h\|1d`, `error_limit=50` (`1..200`), `tz` | Poller & EW11 link health from `poll_diagnostics` (`DiagnosticsResponse`): `{start, end, bucket, tz, summary: {fast: DiagnosticsTierSummary, slow: DiagnosticsTierSummary}, series: [DiagnosticsBucketRow], recent_errors: [PollDiagnosticRow]}`. `DiagnosticsBucketRow` aggregates `tier = 'fast'` cycles (`fast_cycles`, `fast_failed`, `avg_latency_ms`, `max_latency_ms`, `recovered_retries`, `error_count`); `DiagnosticsTierSummary` returns counts `0` and `null` rates/latencies when `total_cycles == 0`; `recent_errors` filters `WHERE ts >= %s AND ts < %s AND (NOT ok OR error_count > 0 OR recovered_retries > 0) ORDER BY ts DESC LIMIT %s`. |
| `GET /api/v1/config-snapshots` | `limit=30` (`1..200`), `reason=startup\|changed\|audit` (optional) | Returns `ConfigSnapshotsResponse`: `{items: [{ts, fingerprint, reason, poll_latency_ms, recovered_retries, diff: [{address_key, fc, address, key, name, unit, verified, old_raw, new_raw, old_decoded, new_decoded}]}]}`. Always omits bulky `blocks` JSONB. |
| `GET /api/v1/calibration` | None | Read-only `CalibrationResponse` wrapping active `PowerCalibration` (`name`, all numeric constants, `default_comp_model`, `updated_at`, `notes`). |

#### Window, Preset & Guardrail Rules (`routes.py`)
*   **Defaults & validation:** If neither `preset` nor `start`/`end` is given, use endpoint default (`24h` for telemetry/energy/diagnostics; `season` for fouling). Combining `preset` with `start` or `end` returns `422`. Providing `end` without `start` returns `422`; providing `start` without `end` defaults `end = datetime.now(UTC)`. If `start >= end`, return `422`. Naive ISO-8601 timestamps are interpreted in the validated `tz` (default `display_timezone`) and converted to UTC.
*   **Hard bounds:** Custom spans `> 400 d` return `422`. Explicit `resolution=raw` on spans `> 48 h` (~6,912 samples at 25 s) returns `422`.
*   **Adaptive telemetry resolution (`resolution=auto`):**
    *   `6h`, `24h`, or custom span `<= 36 h` -> `raw` (~5,200 points max; `relays.mode = "stepped"`).
    *   `7d` or custom span `<= 10 d` -> `15m` (`5m` explicitly selectable; `relays.mode = "duty_cycle"`).
    *   `30d` or custom span `<= 45 d` -> `1h` (`relays.mode = "duty_cycle"`).
    *   `90d`, `season` (`180 d`), or custom span `> 45 d` -> `1d` (`relays.mode = "duty_cycle"`).
*   **Adaptive energy & diagnostics buckets (`bucket=auto`):**
    *   Span `<= 12 h` (including `6h`) -> `15m`.
    *   Span `<= 7 d` (including `24h` and `7d`) -> `1h`.
    *   Span `> 7 d` (including `30d`, `90d`, `season`) -> `1d`.

#### Single-Pass SQL Bitwise Aggregation for `FC02` Duty Cycle
For bucketed telemetry (`5m`/`15m`/`1h`/`1d`), `ReadOnlyStorageRepository.query_telemetry_bucketed()` aggregates all 24 captured `FC02` bits (`0..14` via `raw_fc02_0_14_mask` with shift `addr`, and `178..186` via `raw_fc02_178_186_mask` with shift `addr - 178`) in one `GROUP BY` scan without `LAG()` duration windows:

```sql
COUNT(raw_fc02_0_14_mask) AS mask0_n,
COUNT(*) FILTER (WHERE (raw_fc02_0_14_mask & (1 << k)) <> 0) AS mask0_bit_k_on,
COUNT(raw_fc02_178_186_mask) AS mask178_n,
COUNT(*) FILTER (WHERE (raw_fc02_178_186_mask & (1 << (addr - 178))) <> 0) AS mask178_bit_m_on
```

In Python, for each bit:
*   If `mask_n == 0`: `duty_pct = None`, `any_active = False`.
*   Else: `duty_pct = round(100.0 * on_count / mask_n, 2)`, `any_active = on_count > 0`.

Even a single 25 s sample or 3-minute defrost inside a 1-day bucket produces `duty_pct > 0` and `any_active = true`. Unmapped bits use deterministic synthetic key `fc02_{addr}` and label `FC02@{addr}`.

### 6. Zero-Build Static Frontend & Apache ECharts Architecture

Frontend assets live inside the Python package at `src/sprsun_monitor/api/static/` (included automatically in the Hatchling wheel via `packages = ["src/sprsun_monitor"]`):

```text
src/sprsun_monitor/api/static/
├── index.html          # Single HTML shell: top control bar, live KPI strip, tabbed panels
├── styles.css          # Mobile-first responsive CSS Grid/Flexbox, light/dark prefers-color-scheme
├── api.js              # Thin fetch() client with AbortController cancellation & error banner
├── charts.js           # ECharts panel builders, echarts.connect() group wiring, responsive resize
├── app.js              # State controller (preset/custom range, VI/Direct toggle, 25 s tail poll + pause)
└── vendor/
    ├── echarts.min.js       # Pinned Apache ECharts 5.6.0 minified release
    └── LICENSE-ECHARTS.txt  # Apache-2.0 license, version 5.6.0, source URL, and SHA-256 digest
```

Key frontend behaviors:

*   **Metadata-first bootstrap:** On page load, `app.js` fetches `/api/v1/metadata` and `/api/v1/calibration` once, initializing the default `VI`/`Direct` toggle from `calibration.default_comp_model` (falling back to `"vi"` with a visible warning banner if `/api/v1/calibration` returns `503`), timezone formatter from `metadata.display_timezone`, and all sensor/relay labels, `series_key` lookups, and verified badges from `metadata`.
*   **Synchronized ECharts panels (`echarts.connect('telemetry-group')`):**
    1.  **Overview / Live & Telemetry tab:**
        *   Live KPI cards (temperatures `B1`–`B5`, `B8`–`B9`, ΔT, `B8 - B2` highlighted when `> 0.5 °C`, pressures `B6`/`B7`, instantaneous total & compressor Watts, compressor `rps`, fan `rpm`, pump `%`, active heater states, and sample age badge warning if stale `> 90 s`).
        *   **Hydraulics & Temperatures chart:** `B1`, `B2`, `B3`, `B8`, `B9`, `B8 - B2` (shaded when `> 0.5 °C`), and `B2 - B1` (ΔT), inserting `null` line breaks on `gap_capped == true` samples in `raw` mode, plus an optional toggle for refrigerant probes (`B4`, `B5`, evaporation temp, superheat, `B6`/`B7` pressures).
        *   **Power & Modulation chart:** Stacked instantaneous/average component power (`W` — compressor, fan, pump, heaters, standby) with compressor speed (`rps`) and `unit_status_candidate` (`FC03@217`, `raw` mode only) overlay.
        *   **`FC02` Relays chart:** On `6h`/`24h`, stacked stepped 0/1 tracks dynamically rendered from `/api/v1/metadata` `fc02_bits` (for example, verified `D02`/`D06` and candidate `D03`–`D05`, `D07`, `Id1..Id5`, `179..180`) with a toggle to hide bits whose value is constant across all non-null samples in the active window. On `7d`+, switches automatically to a duty-cycle `%` **bar chart** with `any_active` tooltip badges.
    2.  **Energy tab:** Stacked kWh bar chart (`15m`/`1h`/`1d`) with component breakdown totals, valid-hours coverage `%` overlay, and `gap_capped` count callout.
    3.  **Fouling (Season ΔT) tab:** Daily median ΔT (`B2 - B1`) lines for each compressor load band (`low` / `mid` / `high` kW) with `outdoor_temp_c` on the right Y-axis and per-point sample counts in tooltips.
    4.  **Diagnostics & System tab:** EW11 poll latency/retry chart, recent error log table, recent `config_snapshots` diffs table (showing address, key/label, old -> new raw & decoded values), and read-only active `power_calibration` table.
*   **Incremental 25 s tail polling & mobile hygiene:** On `6h`/`24h`, `app.js` loads the initial window once, then every `25 s` (while `document.visibilityState === 'visible'` and Pause is off) fetches `/api/v1/live` and `/api/v1/telemetry?start=<last_ts>&resolution=raw` (omitting `end` so server `datetime.now(UTC)` anchors the upper bound and avoids browser clock-skew stalls), deduplicates incoming points with `ts <= last_ts`, appends new points, and trims points older than window start while preserving active `dataZoom` bounds. A full window resync runs on preset change, model toggle, or visibility resume after `> 10 min` idle. Switching tabs or presets cancels in-flight fetches via `AbortController`. `vendor/echarts.min.js` is referenced as `/static/vendor/echarts.min.js?v=5.6.0` and served with `Cache-Control: public, max-age=31536000, immutable`.

### 7. Docker Compose & Operational Integration

`docker-compose.yml` adds the `api` service alongside `timescaledb` and `poller`:

*   Reuses `build: .` with `command: ["serve"]`.
*   Includes `env_file: - .env` so `SPRSUN_DB_*` credentials and `SPRSUN_API_*` settings are injected identically to `poller`.
*   Depends on `timescaledb` (`condition: service_healthy`).
*   Exposes `"0.0.0.0:${SPRSUN_API_PORT:-8080}:8080"` on the host for home LAN and Tailscale access.
*   Mounts `./config:/app/config:ro` (identical to `poller`).
*   Pins container environment overrides: `SPRSUN_DB_URL: ""`, `SPRSUN_DB_HOST: timescaledb`, `SPRSUN_DB_PORT: "5432"`, `SPRSUN_API_HOST: "0.0.0.0"`, `SPRSUN_API_PORT: "8080"`, and `TZ: UTC`.
*   Healthcheck executes `python -c "import urllib.request, sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3).status == 200 else 1)"` with `interval: 15s`, `timeout: 5s`, `retries: 5`, `start_period: 15s` (zero extra OS packages required in `python:3.13-slim`).

## Alternatives Considered

### Alternative A: Grafana Over TimescaleDB SQL Views and Continuous Aggregates

*   **Pros:** Pre-built dashboard panels, mature alerting engine, native PostgreSQL connector without writing a custom HTTP API or frontend.
*   **Cons:** Requires duplicating `energy/integrator.py`'s virtual power and calibration formulas inside PostgreSQL views (creating drift whenever Phase 4 modifies the model), adds Grafana container/auth/JSON-provisioning overhead, and cannot host Phase 4's interactive `power_calibration` what-if UI and AI diagnostic views without custom plugins.
*   **Reason for Rejection:** Rejected by author: reusing `storage/` and `energy/integrator.py` directly inside FastAPI eliminates SQL formula duplication, lowers mini-server and mobile overhead, and establishes a shared API/web base for Phase 4.

### Alternative B: Single Monolithic HTML File or Node.js/React Build Pipeline

*   **Pros:** A single HTML file minimizes repository file count; a React/TypeScript build pipeline offers component tooling for complex UIs.
*   **Cons:** Packing live KPIs, four synchronized ECharts panels, energy/fouling/diagnostics tabs, and future Phase 4 controls into one HTML file becomes hard to debug and maintain. Conversely, introducing Node.js, npm, and a bundler adds a separate build step and frontend package maintenance overhead.
*   **Reason for Rejection:** Rejected by author: a small set of plain static files (`index.html`, `styles.css`, `api.js`, `charts.js`, `app.js`, plus locally vendored `echarts.min.js`) avoids both monolithic-file sprawl and any frontend build toolchain while keeping offline LAN execution intact.

### Alternative C: uPlot Instead of Apache ECharts

*   **Pros:** Smaller JavaScript bundle (~45 KB vs. ~350 KB gzipped for ECharts) and high throughput for raw unbucketed waveforms.
*   **Cons:** Requires custom canvas plugins for stacked `15m`/`1h`/`1d` kWh bar charts, stepped multi-track `FC02` relay timelines, mobile touch/pinch-zoom interactions, and cross-panel crosshair synchronization.
*   **Reason for Rejection:** Rejected by author: with backend downsampling keeping client point counts bounded (`<= 5,200` on auto presets, `<= 6,912` on explicit `48 h` raw), Apache ECharts delivers stacked bar charts, multi-axis time series, stepped timelines, mobile touch/zoom, and `echarts.connect` crosshairs natively.

### Alternative D: TimescaleDB Continuous Aggregates (`15m`/`1h`/`1d`) or In-Memory `TTLCache` in Phase 3

*   **Pros:** Continuous Aggregates pre-materialize coarse rollups for multi-year scale; an in-memory `TTLCache` can shave repeat latency on cold Season scans.
*   **Cons:** Continuous Aggregates require non-transactional (`autocommit`) migrations and refresh-policy monitoring. An in-memory `TTLCache` adds single-flight locking, cache-stampede failure modes, and invalidation complexity (since `power_calibration.updated_at` has no `ON UPDATE` trigger) before any bottleneck is measured on an x86-64 mini-PC with 8–16 GB RAM and SSD.
*   **Reason for Rejection:** Rejected by author: direct TimescaleDB queries over `telemetry_fast` paired with a single read-only `ConnectionPool(max_size=6)` and `15000 ms` `statement_timeout` keep Phase 3 simple and always reflect out-of-band SQL calibration edits immediately.

### Alternative E: Segmenting Season ΔT Fouling Bands Directly on Raw `motor_power_kw` or `comp_act_speed_rps` in SQL

*   **Pros:** Simpler SQL filter without inverting calibration parameters in Python.
*   **Cons:** Raw `motor_power_kw` (`FC03@333`) measures BLDC motor output rather than calibrated AC mains draw (and remains quantized in `0.1 kW` steps); raw `comp_act_speed_rps` spans wide thermal-load shifts across outdoor temperatures as suction gas density changes.
*   **Reason for Rejection:** Rejected by author: inverting active `PowerCalibration` kW band edges in Python (`energy/integrator.py`) into raw SQL bounds keeps calibration equations out of PostgreSQL while aligning band labels with calibrated AC kW and honoring the `VI`/`Direct` model toggle (with `vi` providing finer band resolution than `0.1 kW`-stepped `direct`).

### Alternative F: Async DB Driver (`asyncpg`) or Hosting the API Inside the `poller` Container

*   **Pros:** Native async DB calls avoid threadpool dispatch; hosting the web server inside `poller` avoids adding a third Docker Compose service.
*   **Cons:** An async database driver forces duplicating `storage/`'s synchronous `psycopg` queries; co-locating the web server with the RS485 poller risks web crashes, restarts, or memory spikes disrupting the 25 s Modbus poll schedule.
*   **Reason for Rejection:** Rejected by author: a separate `api` container using synchronous FastAPI `def` routes over a `psycopg_pool.ConnectionPool` (`default_transaction_read_only = on`) isolates the poller and reuses synchronous `psycopg` query helpers directly.

## Non-Functional Requirements

*   **Security & Access Control:**
    *   Phase 3 binds to `0.0.0.0:8080` with no application-layer authentication, assuming a trusted home LAN and Tailscale VPN for remote access. It must not be port-forwarded to the public internet.
    *   CORS middleware is intentionally omitted (same-origin browser access only; no `Access-Control-Allow-Origin: *`).
    *   Read-only safety is enforced at three layers: (1) API routes must expose `GET` only (no `POST`/`PUT`/`PATCH`/`DELETE`, verified by a Phase 3 route-method unit test), (2) `ReadOnlyStorageRepository` exposes only read methods, and (3) PostgreSQL rejects accidental writes on the API pool via `-c default_transaction_read_only=on` (accidental-write guardrail, not DB privilege isolation since `api` shares `POSTGRES_USER`).
    *   Modbus write safety continues to be enforced across all of `src/` by `tests/test_readonly_guard.py`.
    *   All query parameters (`tz`, `preset`, `resolution`, `bucket`, `model`, `limit`, `error_limit`, `min_samples`) are validated against allowlists, bounds, or `zoneinfo.ZoneInfo`; SQL queries use parameterized `%s` placeholders exclusively (zero string interpolation of user input).
*   **Performance & Latency Targets (Unmeasured Design Budgets):**
    *   Target host: x86-64 mini-PC (i5-8500T class, 8–16 GB RAM, SSD), ~600k rows per 180 d heating season (~1.26M rows/year; estimated ~250–400 MB uncompressed table + index footprint, expected to stay warm in OS page cache).
    *   Design latency budgets (warm page cache): `/api/v1/live` < 25 ms, `6h`/`24h` raw `/api/v1/telemetry` < 150 ms (and < 25 ms for 25 s tail-delta polls), `7d`/`30d` bucketed telemetry/energy < 350 ms, `Season` (`180 d`) fouling/energy < 1.5 s (hard cap `statement_timeout_ms = 15000 ms`, returning HTTP `504` on timeout).
    *   `GZipMiddleware` compresses JSON and static assets; `vendor/echarts.min.js` (~350 KB gzipped) is cached by browsers via `Cache-Control: public, max-age=31536000, immutable` (`?v=5.6.0`).
    *   Hard range guardrails prevent full-table raw dumps: explicit `resolution=raw` is rejected with `422` above `48 h` (~6,912 samples at 25 s); custom spans are capped at `400 d`.
*   **Rollout & Rollback:**
    *   Phase 3 requires zero SQL schema migrations (`001_initial_schema.sql` is untouched) and does not modify `poller` behavior or its `5000 ms` DB timeout.
    *   Rollback is non-destructive: stop and remove the `api` service (`docker compose rm -sf api`) while `timescaledb` and `poller` continue uninterrupted.

## Risks & Mitigations

| Risk / Failure Mode | Impact | Mitigation |
| :--- | :--- | :--- |
| **Fresh-stack startup race (`api` starts before `poller` runs `001_initial_schema.sql`)** | Queries fail with `UndefinedTable` (`42P01`). | Map `UndefinedTable` to `StorageUnavailableError` (`503`); `/health` checks `to_regclass('public.telemetry_fast')` and reports `{status: "degraded", schema_ok: false}` until `poller` migrates. |
| **Slow `400 d` custom query exceeds `statement_timeout_ms` (`15000 ms`)** | PostgreSQL cancels query (`QueryCanceled` / `57014`). | Catch `QueryCanceled` before `OperationalError` -> `StorageTimeoutError` -> HTTP `504` (distinct from DB-down `503`), freeing the pooled connection immediately. |
| **Pool contention under simultaneous Season scans** | Requests wait on `ConnectionPool(max_size=6)`. | Single checked-out connection inside `query_energy()`, explicit `pool_timeout_s = 2.5` for fast-fail `503`, 25 s incremental tail polls on `6h`/`24h` (1–2 rows), and JSONB candidate extraction restricted to `raw` (`<= 48 h`). |
| **Missing system `tzdata` on Windows or `python:3.13-slim`** | `ZoneInfo("Europe/Warsaw")` raises `ZoneInfoNotFoundError`. | Include `tzdata>=2024.2` as a runtime dependency in `pyproject.toml`. |
| **Uncalibrated `power_calibration` or accidental `is_active = FALSE` SQL edit** | Misleading kWh or zero-row calibration query. | Preserve `ORDER BY is_active DESC, id DESC LIMIT 1` fallback in `get_active_calibration()`; display active calibration constants and `updated_at` on the Diagnostics & System tab; track relative ΔT trends within constant `vi` bands. |
| **Unauthenticated LAN exposure (`0.0.0.0:8080`)** | Local network devices can read telemetry and schedules. | Strictly read-only (`GET`) API, same-origin only (no permissive CORS), never port-forwarded to public WAN (Tailscale VPN for remote access). |

## Additional Resources

*   Project roadmap, physical topology, and operational observations: [STATUS.md](../STATUS.md)
*   Phase 2 core pipeline design: [phase2_core_pipeline.md](./phase2_core_pipeline.md)
*   Register and raw-block source of truth: [registers.yaml](../../config/registers.yaml)
*   Existing storage, energy, and register modules: [repository.py](../../src/sprsun_monitor/storage/repository.py), [integrator.py](../../src/sprsun_monitor/energy/integrator.py), [001_initial_schema.sql](../../src/sprsun_monitor/storage/migrations/001_initial_schema.sql), [schema.py](../../src/sprsun_monitor/registers/schema.py), [codec.py](../../src/sprsun_monitor/registers/codec.py)

## Future Improvements

*   **Phase 4 Interactive Calibration & What-If Previews:** Add LAN/Tailscale-gated write endpoints (`PUT /api/v1/calibration`, `POST /api/v1/energy/preview`) using a dedicated write-enabled pool so users can tune `power_calibration` against clamp-meter readings and inspect before/after kWh deltas from the same web app.
*   **Phase 4 Multivariate Fouling & COP Diagnostics:** Extend the Season fouling tab with a multivariate ΔT(P_el, T_out, T_in) baseline model, settling/ramp-rate filters, glycol-adjusted thermal power/COP estimation, and AI diagnostic reports.
*   **Physical DIN Meter Overlay:** Once a 3-phase DIN energy meter populates `ext_power_w` and `ext_energy_kwh`, overlay measured mains power against virtual power to highlight calibration residuals directly in the Power and Energy charts.
*   **Additive Continuous Aggregates & Partial Diagnostics Index:** If multi-year history (`> 3–5M` rows) pushes Season queries past ~2 s or zero-error `poll_diagnostics` scans slow down, add TimescaleDB Continuous Aggregates over `telemetry_fast` basis columns and a partial index on `poll_diagnostics (ts DESC) WHERE NOT ok OR recovered_retries > 0` without changing the `/api/v1/*` contract.

--------------------------------------------------------------------------------

## Detailed Implementation Plan

### Execution Stages & Commit Plan

Implementation is divided into five sequential, independently verifiable stages covering all 32 target files below. Every stage consists of 2–3 atomic Conventional Commits (`AGENTS.md`) and must leave `uv run ruff check src tests; if ($?) { uv run pytest -v }` passing before moving to the next stage.

#### Stage 3.1 — Dependencies, Config & Virtual Power Math
*   **Scope (Targets #1–#3, #5–#8, #27):** Packaging dependencies, `.env.example`, `ApiConfig`/`FoulingBand`/`validate_iana_timezone`, `ComponentPower`, `evaluate_instantaneous_power()`, and `invert_comp_power_band_kw()`.
*   **Atomic Commits:**
    1.  `chore(deps): add fastapi, uvicorn, psycopg-pool, tzdata, and httpx` (`pyproject.toml`, `uv.lock`, `.env.example`)
    2.  `feat(config): add ApiConfig, FoulingBand, and IANA timezone validator` (`src/sprsun_monitor/config.py`)
    3.  `feat(energy): add instantaneous power evaluator and fouling band inversion` (`energy/models.py`, `energy/integrator.py`, `energy/__init__.py`, `tests/test_energy_integrator.py`)
*   **Stage Exit Gate:** `uv run ruff check src tests; if ($?) { uv run pytest -v }` passes offline (including `tests/test_readonly_guard.py` and round-trip power/band unit tests).

#### Stage 3.2 — Shared Field Mappings, TZ-Aware Energy & Pooled Read-Only Repository
*   **Scope (Targets #9–#13, #28):** Move canonical register-to-column maps into `storage/models.py`, add Phase 3 storage read contracts + `StorageTimeoutError`, add DST-safe `tz` support and shared SQL helpers in `repository.py`, and implement `ReadOnlyStorageRepository`.
*   **Atomic Commits:**
    1.  `refactor(storage): share verified field maps with poller and add read models` (`storage/models.py`, `poller/service.py`, `storage/__init__.py`)
    2.  `feat(storage): add DST-safe local-time query_energy and shared helpers` (`storage/repository.py`, `tests/test_storage_offline.py` 16-column `cal_row` update + DST tests)
    3.  `feat(storage): add pooled ReadOnlyStorageRepository for Phase 3 read queries` (`storage/read_repository.py`, `storage/__init__.py`, `tests/test_storage_offline.py` stub-pool/bitwise/fouling/diagnostics tests)
*   **Stage Exit Gate:** `uv run ruff check src tests; if ($?) { uv run pytest -v }` passes offline with zero regressions in existing poller or Phase 2 storage tests.

#### Stage 3.3 — Read-Only FastAPI Service & CLI Entrypoint
*   **Scope (Targets #14–#19, #29):** YAML-driven `metadata.py`, Pydantic v2 `schemas.py`, `GET`-only `routes.py`, lifespan-managed `app.py`, `sprsun serve` + `sprsun energy --tz` in `cli/app.py`, and offline `TestClient` suite (`tests/test_api.py` covering `/health` and all `/api/v1/*` endpoints, error handlers, and route-method guard).
*   **Atomic Commits:**
    1.  `feat(api): add YAML metadata adapter and Pydantic v2 response schemas` (`api/__init__.py`, `api/metadata.py`, `api/schemas.py`)
    2.  `feat(api): add read-only GET routes, FastAPI app factory, and offline API tests` (`api/routes.py`, `api/app.py`, `tests/test_api.py`)
    3.  `feat(cli): add sprsun serve command and --tz option on sprsun energy` (`cli/app.py`, CLI unit tests)
*   **Stage Exit Gate:** `uv run ruff check src tests; if ($?) { uv run pytest -v }` passes offline (including `GET`-only route guard, `422`/`503`/`504` mappings, and `ZoneInfoNotFoundError -> 422` tests).

#### Stage 3.4 — Zero-Build Static Dashboard & Vendored Apache ECharts 5.6.0
*   **Scope (Targets #20–#26, plus static-asset assertions in #29):** Locally vendored Apache ECharts `5.6.0` + license/SHA-256, responsive HTML/CSS shell, `AbortController` API client, synchronized ECharts panel builders (`echarts.connect`), and 25 s incremental tail-polling state controller.
*   **Atomic Commits:**
    1.  `chore(ui): vendor Apache ECharts 5.6.0 with Apache-2.0 license and SHA-256` (`api/static/vendor/echarts.min.js`, `api/static/vendor/LICENSE-ECHARTS.txt`)
    2.  `feat(ui): add responsive HTML shell, stylesheet, and AbortController API client` (`api/static/index.html`, `api/static/styles.css`, `api/static/api.js`)
    3.  `feat(ui): add synchronized ECharts panels, tail-polling app, and static header tests` (`api/static/charts.js`, `api/static/app.js`, static `/` + `immutable` header tests in `tests/test_api.py`)
*   **Stage Exit Gate:** `uv run ruff check src tests; if ($?) { uv run pytest -v }` passes, and `uv build --wheel` confirms `sprsun_monitor/api/static/index.html` and `vendor/echarts.min.js` are bundled in the `.whl` archive.

#### Stage 3.5 — Docker Compose Integration, TimescaleDB Integration Tests & Docs
*   **Scope (Targets #4, #30–#32):** `api` service in `docker-compose.yml`, opt-in `@pytest.mark.integration` TimescaleDB tests, `README.md` quickstart/roadmap update, and `docs/STATUS.md` journal update.
*   **Atomic Commits:**
    1.  `feat(docker): add read-only api service to docker-compose on sprsun_net` (`docker-compose.yml`)
    2.  `test(integration): add read-only pool, DST, FC02 duty-cycle, and fouling DB tests` (`tests/test_timescaledb_integration.py`)
    3.  `docs: add Phase 3 dashboard quickstart and update engineering journal` (`README.md`, `docs/STATUS.md`)
*   **Stage Exit Gate:** Full Verification Plan passes: offline `ruff` + `pytest`, opt-in `uv run pytest -m integration -v`, `docker compose build api` + `up -d api` with `poller` restart count `0`, HTTP `200`/header checks, and desktop (`1440×900`) + mobile (`375×812`) browser checks.

### Target Files to Create/Modify

#### 1. `pyproject.toml` (Modify)

*   **Type / Scope:** Packaging & Dependency Configuration
*   **Proposed Changes:** Add `fastapi>=0.115`, `uvicorn>=0.34`, `psycopg-pool>=3.2`, and `tzdata>=2024.2` (provides IANA timezone data for `zoneinfo.ZoneInfo` on Windows and minimal Linux containers lacking system `tzdata`) to `[project].dependencies`; add `httpx>=0.28` (required by FastAPI `TestClient`) to `[dependency-groups].dev`. Existing `[tool.hatch.build.targets.wheel] packages = ["src/sprsun_monitor"]` bundles non-ignored `src/sprsun_monitor/api/static/**` assets into the wheel (to be verified in the Verification Plan).

#### 2. `uv.lock` (Modify)

*   **Type / Scope:** Dependency Lockfile
*   **Proposed Changes:** Regenerate via `uv lock` so Docker builds (`uv sync --frozen --no-dev --no-editable`) install exact pinned Phase 3 dependencies deterministically.

#### 3. `.env.example` (Modify)

*   **Type / Scope:** Environment Configuration Template
*   **Proposed Changes:** Document Phase 3 `SPRSUN_API_*` environment variables for user-facing `ApiConfig` settings (`SPRSUN_API_HOST=0.0.0.0`, `SPRSUN_API_PORT=8080`, `SPRSUN_API_DISPLAY_TIMEZONE=Europe/Warsaw`, `SPRSUN_API_STATEMENT_TIMEOUT_MS=15000`) alongside existing `SPRSUN_REGISTERS_PATH`.

#### 4. `docker-compose.yml` (Modify)

*   **Type / Scope:** Container Orchestration
*   **Proposed Changes:** Add the `api` service on `sprsun_net` reusing `build: .` with `command: ["serve"]`, `restart: unless-stopped`, `env_file: - .env`, `depends_on: timescaledb (condition: service_healthy)`, port mapping `"0.0.0.0:${SPRSUN_API_PORT:-8080}:8080"`, read-only mount `./config:/app/config:ro`, pinned container environment overrides (`SPRSUN_DB_URL: ""`, `SPRSUN_DB_HOST: timescaledb`, `SPRSUN_DB_PORT: "5432"`, `SPRSUN_API_HOST: "0.0.0.0"`, `SPRSUN_API_PORT: "8080"`, `TZ: UTC`), and a Python stdlib `urllib.request` healthcheck against `http://127.0.0.1:8080/health` (`interval: 15s`, `timeout: 5s`, `retries: 5`, `start_period: 15s`). Leave `timescaledb` and `poller` definitions unchanged.

#### 5. `src/sprsun_monitor/config.py` (Modify)

*   **Type / Scope:** Application Configuration Module
*   **Proposed Changes:** Add `validate_iana_timezone(tz: str) -> str` (catching `(ZoneInfoNotFoundError, ValueError)` and raising `ValueError`), `FoulingBand(BaseModel)` (`id: str`, `label: str`, `low_kw: float = Field(ge=0.0)`, `high_kw: float = Field(gt=0.0)` with `@model_validator` enforcing `low_kw < high_kw`), `DEFAULT_FOULING_BANDS_KW: tuple[FoulingBand, ...]` (`low` `"0.8–1.2 kW"`, `mid` `"1.2–1.8 kW"`, `high` `"1.8–2.6 kW"`), and `ApiConfig(BaseSettings)` with `SettingsConfigDict(env_prefix="SPRSUN_API_", env_file=".env", env_file_encoding="utf-8", extra="ignore")`:
    *   `host: str = "0.0.0.0"` (`SPRSUN_API_HOST`)
    *   `port: int = Field(default=8080, ge=1, le=65535)` (`SPRSUN_API_PORT`)
    *   `display_timezone: str = "Europe/Warsaw"` (`SPRSUN_API_DISPLAY_TIMEZONE`, validated via `validate_iana_timezone`)
    *   `statement_timeout_ms: int = Field(default=15000, ge=100, le=300000)` (`SPRSUN_API_STATEMENT_TIMEOUT_MS`)
    *   `registers_path: Path = Field(default=Path("config/registers.yaml"), validation_alias=AliasChoices("SPRSUN_API_REGISTERS_PATH", "SPRSUN_REGISTERS_PATH", "registers_path"))`
    *   Internal `ApiConfig` settings with code defaults (omitted from `.env.example`): `pool_min_size: int = 1`, `pool_max_size: int = 6`, `pool_timeout_s: float = 2.5`, `stale_threshold_s: float = 90.0`, `fouling_min_samples: int = 10`, `fouling_bands_kw: list[FoulingBand] = Field(default_factory=lambda: list(DEFAULT_FOULING_BANDS_KW))`.

#### 6. `src/sprsun_monitor/energy/models.py` (Modify)

*   **Type / Scope:** Domain Models
*   **Proposed Changes:** Add `ComponentPower(BaseModel)` capturing instantaneous Watts (`comp_w_vi`, `comp_w_direct`, `fan_w`, `pump_w`, `chassis_heater_w`, `crank_heater_w`, `backup_heater_w`, `standby_w`, `total_w_vi`, `total_w_direct`). Add backward-compatible optional fields `updated_at: datetime | None = None` and `notes: str | None = None` to `PowerCalibration` for display in `/api/v1/calibration`.

#### 7. `src/sprsun_monitor/energy/integrator.py` (Modify)

*   **Type / Scope:** Virtual Power Model
*   **Proposed Changes:**
    *   Add `evaluate_instantaneous_power(sample: PowerSample, cal: PowerCalibration) -> ComponentPower` delegating directly to `evaluate_basis_energy(BasisIntegrals(valid_hours=1.0, **_instantaneous_basis(sample)), cal)` and multiplying each kWh field by `1000.0` (reusing existing energy equations).
    *   Add `invert_comp_power_band_kw(low_kw: float, high_kw: float, cal: PowerCalibration, model: Literal["vi", "direct"]) -> tuple[float, float]` validating `0.0 <= low_kw < high_kw` (raising `ValueError`), clamping inverted lower/upper raw bounds at `0.0` via `max(0.0, ...)` when below `cal.inverter_active_overhead_w / 1000.0`, and returning raw `(low_raw, high_raw)` SQL thresholds (`motor_power_kw` for `direct`, `motor_voltage_v * motor_current_a` in V·A for `vi`).

#### 8. `src/sprsun_monitor/energy/__init__.py` (Modify)

*   **Type / Scope:** Package Exports
*   **Proposed Changes:** Re-export `ComponentPower`, `evaluate_instantaneous_power`, and `invert_comp_power_band_kw` alongside existing Phase 2 symbols.

#### 9. `src/sprsun_monitor/storage/models.py` (Modify)

*   **Type / Scope:** Storage Query Contracts, Shared Field Mappings & Exceptions
*   **Proposed Changes:**
    *   Host canonical register-key to `TelemetryFastRow` field mappings moved from `poller/service.py` (`VERIFIED_FLOAT_FIELDS`, `VERIFIED_INT_FIELDS`, `VERIFIED_BOOL_FIELDS`) so both `poller/service.py` and `api/metadata.py` share one source of truth.
    *   Add `StorageTimeoutError(RuntimeError)` (for `QueryCanceled` / `statement_timeout`, distinct from `StorageUnavailableError`).
    *   Update `ConfigSnapshotRow.blocks` to default to `Field(default_factory=dict)` so read queries can omit `blocks`.
    *   Add Pydantic read models with explicit fields/types:
        *   `RelayBitStats`: `duty_pct: float | None = None`, `any_active: bool = False`.
        *   `TelemetryBucketRow`: `bucket_start: datetime`, `bucket_end: datetime`, average probes (`inlet_temp_c`, `outlet_temp_c`, `outdoor_temp_c`, `hot_water_temp_c`, `coil_temp_c`, `discharge_gas_temp_c`, `suction_gas_temp_c`, `evaporation_temp_c`, `suction_superheat_k`, `discharge_pressure_bar`, `suction_pressure_bar`, all `float | None`), average actuators (`comp_act_speed_rps`, `comp_req_capacity_pct`, `comp_act_capacity_pct`, `fan_rpm`, `pump_output_pct`, `ext_power_w`, all `float | None`), `basis: BasisIntegrals`, `sample_count: int`, `gap_capped_count: int`, `fc02_bits: dict[int, RelayBitStats]` (keyed by Modbus address `0..14`, `178..186`).
        *   `FoulingBandStat`: `median_delta_t_c: float | None = None`, `sample_count: int`.
        *   `FoulingDayRow`: `day_start: datetime`, `avg_outdoor_temp_c: float | None = None`, `bands: dict[str, FoulingBandStat]`.
        *   `DiagnosticsTierSummary`: `total_cycles: int = 0`, `ok_cycles: int = 0`, `ok_rate_pct: float | None = None`, `p50_latency_ms: float | None = None`, `p95_latency_ms: float | None = None`, `max_latency_ms: float | None = None`, `total_recovered_retries: int = 0`, `total_errors: int = 0`.
        *   `DiagnosticsSummary`: `fast: DiagnosticsTierSummary`, `slow: DiagnosticsTierSummary`.
        *   `DiagnosticsBucketRow`: `bucket_start: datetime`, `bucket_end: datetime`, `fast_cycles: int`, `fast_failed: int`, `avg_latency_ms: float | None = None`, `max_latency_ms: float | None = None`, `recovered_retries: int`, `error_count: int` (all aggregated over `tier = 'fast'`).
        *   `DiagnosticsReport`: `start: datetime`, `end: datetime`, `bucket: Literal["15m", "1h", "1d"]`, `summary: DiagnosticsSummary`, `series: list[DiagnosticsBucketRow]`, `recent_errors: list[PollDiagnosticRow]`.

#### 10. `src/sprsun_monitor/storage/repository.py` (Modify)

*   **Type / Scope:** Phase 2 Single-Connection Repository & Shared SQL Helpers
*   **Proposed Changes:**
    *   Extract module-level helpers shared with `read_repository.py`: `_BASIS_AND_COUNT_COLUMNS` (13 columns: 11 basis sums + `COUNT(*)` + `gap_capped` count, composed into `_BASIS_AGG_COLUMNS`), `extract_do4_do5(mask_0_14: int | None) -> tuple[bool | None, bool | None]` (shared by `fetch_latest_power_sample()` and `telemetry_row_to_power_sample()`), `telemetry_row_to_power_sample(row: TelemetryFastRow) -> PowerSample`, `_bucket_end_utc(bucket_start: datetime, bucket: str, tz: str | None) -> datetime` (computing exact 23 h / 25 h calendar-day intervals via `ZoneInfo(tz)` for `bucket == "1d"`), `_fetch_active_calibration(conn) -> PowerCalibration` (selecting `updated_at` and `notes` while preserving `ORDER BY is_active DESC, id DESC LIMIT 1`), and `_query_energy_on_conn(conn, start, end, *, bucket, model, tz) -> EnergySummary` (calling `_fetch_active_calibration(conn)` and the energy SQL on the same `conn` inside one `_run_db()` closure, preserving `"FROM power_calibration"` stub handler compatibility).
    *   Update `StorageRepository.query_energy(start, end, *, bucket="raw", model=None, tz=None)` to delegate to `_query_energy_on_conn()`, preserving existing behavior when `tz=None`.
    *   Update `_run_db()` to catch `psycopg.errors.QueryCanceled` -> `StorageTimeoutError` and `psycopg.errors.UndefinedTable` -> `StorageUnavailableError`.

#### 11. `src/sprsun_monitor/storage/read_repository.py` (Create)

*   **Type / Scope:** Pooled Read-Only API Repository
*   **Proposed Changes:** Implement `ReadOnlyStorageRepository(pool: ConnectionPool)` (pool open/close lifecycle owned exclusively by FastAPI lifespan; zero write methods exposed). Route all DB calls through `_run_db(fn)` checking out a connection with `with self._pool.connection() as conn:` and mapping `QueryCanceled -> StorageTimeoutError`, `UndefinedTable -> StorageUnavailableError`, and `OperationalError` / `InterfaceError` / `PoolTimeout -> StorageUnavailableError`. Provide:
    *   `ping() -> tuple[bool, bool]` (`db_ok`, `schema_ok` via `SELECT 1` and `to_regclass('public.telemetry_fast') IS NOT NULL`).
    *   `get_active_calibration() -> PowerCalibration` (delegates to `_fetch_active_calibration`).
    *   `fetch_latest_telemetry() -> TelemetryFastRow | None`.
    *   `fetch_latest_diagnostic(tier: Literal["fast", "slow"] = "fast") -> PollDiagnosticRow | None`.
    *   `query_telemetry_raw(start: datetime, end: datetime) -> list[TelemetryFastRow]`.
    *   `query_telemetry_bucketed(start: datetime, end: datetime, bucket: Literal["5m", "15m", "1h", "1d"], *, tz: str | None = None) -> list[TelemetryBucketRow]` using `_TELEMETRY_BUCKET_INTERVALS` (adds `"5m"` without changing `query_energy`), `AVG(COALESCE(NULLIF(dc_fan2_feedback_rpm, 0), dc_fan1_feedback_rpm, 0))` for `fan_rpm`, `_BASIS_AND_COUNT_COLUMNS`, and single-pass bitwise `FC02` counts (`addr` shift on `raw_fc02_0_14_mask`, `addr - 178` shift on `raw_fc02_178_186_mask`).
    *   `query_energy(start, end, *, bucket="raw", model=None, tz=None) -> EnergySummary` (executes `_query_energy_on_conn` on one checked-out connection).
    *   `query_fouling_daily(start: datetime, end: datetime, raw_bands: Sequence[tuple[str, float, float]], *, model: Literal["vi", "direct"], tz: str, min_samples: int = 10) -> list[FoulingDayRow]` (steady-state filter: `comp_act_speed_rps > 0`, `motor_voltage_v > 0`, `pump_output_pct > 0`, `COALESCE(NULLIF(dc_fan2_feedback_rpm, 0), dc_fan1_feedback_rpm, 0) > 0`, `outlet_temp_c > inlet_temp_c`, `outlet_temp_c >= hot_water_temp_c - 0.5`; dynamic band `FILTER` clauses; masks `median_delta_t_c = None` whenever `sample_count < min_samples` or `high_raw <= low_raw`).
    *   `query_diagnostics(start: datetime, end: datetime, *, bucket: Literal["15m", "1h", "1d"], tz: str | None = None, error_limit: int = 50) -> DiagnosticsReport` (`summary` split by `fast`/`slow` tiers with zero-row defaults; `series` aggregated over `tier = 'fast'`; `recent_errors` filtered by `NOT ok OR error_count > 0 OR recovered_retries > 0 ORDER BY ts DESC LIMIT %s`).
    *   `query_config_snapshots(*, limit: int = 30, reason: Literal["startup", "changed", "audit"] | None = None) -> list[ConfigSnapshotRow]` (selects metadata + `diff`, sets `blocks={}`).

#### 12. `src/sprsun_monitor/storage/__init__.py` (Modify)

*   **Type / Scope:** Package Exports
*   **Proposed Changes:** Re-export `DiagnosticsBucketRow`, `DiagnosticsReport`, `DiagnosticsSummary`, `DiagnosticsTierSummary`, `FoulingBandStat`, `FoulingDayRow`, `ReadOnlyStorageRepository`, `RelayBitStats`, `StorageTimeoutError`, `TelemetryBucketRow`, `VERIFIED_BOOL_FIELDS`, `VERIFIED_FLOAT_FIELDS`, and `VERIFIED_INT_FIELDS`.

#### 13. `src/sprsun_monitor/poller/service.py` (Modify)

*   **Type / Scope:** Poller Field Mapping Reuse
*   **Proposed Changes:** Import `VERIFIED_FLOAT_FIELDS`, `VERIFIED_INT_FIELDS`, and `VERIFIED_BOOL_FIELDS` from `sprsun_monitor.storage.models` instead of maintaining private duplicate copies, preserving identical poller behavior.

#### 14. `src/sprsun_monitor/cli/app.py` (Modify)

*   **Type / Scope:** CLI Entrypoint
*   **Proposed Changes:**
    *   Add `sprsun serve` command with optional overrides (`--host: str | None = None`, `--port: int | None = None`, `--db-url: str | None = None`, `--registers: Path | None = None`, `--display-tz: str | None = None` — defaulting to `None` so `ApiConfig` env vars are not shadowed; validate `--display-tz` via `validate_iana_timezone` raising `typer.BadParameter` on invalid zones) launching `uvicorn.run(create_app(...), host=..., port=...)`.
    *   Add optional `--tz: str | None = None` to `sprsun energy`: validate via `validate_iana_timezone` (`typer.BadParameter` on invalid zones), reject `--tz` when combined with `--replay` (JSONL replay only supports `--bucket raw`), interpret naive `--from`/`--to` timestamps in `tz` when `--tz` is provided (matching `routes.py`), pass `tz=tz` into `repo.query_energy()`, and update `_render_energy_tables(summary: EnergySummary, *, tz: str | None = None)` to convert displayed `bucket_start` and header label when `tz` is set (keeping UTC when omitted).

#### 15. `src/sprsun_monitor/api/__init__.py` (Create)

*   **Type / Scope:** API Package Init
*   **Proposed Changes:** Export `create_app` from `sprsun_monitor.api.app`.

#### 16. `src/sprsun_monitor/api/metadata.py` (Create)

*   **Type / Scope:** YAML-to-API Metadata Adapter
*   **Proposed Changes:**
    *   Import `VERIFIED_FLOAT_FIELDS` and `VERIFIED_INT_FIELDS` from `sprsun_monitor.storage.models` and map `series_key: str | None` on each register entry strictly to keys present in `TelemetrySeriesPayload` (returning `series_key=None` for unplotted `dc_fan*_rpm`, `motor_*`, `rtc_*`, `fw_*`, and `FC02` entries).
    *   Build ordered 24-entry `fc02_bits` catalog covering `raw_fc02_0_14_mask` (`0..14`, `bit_offset = addr`) and `raw_fc02_178_186_mask` (`178..186`, `bit_offset = addr - 178`), resolving mapped bits via `reg_map.by_fc_address(FunctionCode.DISCRETE_INPUTS, addr)` and generating deterministic synthetic unmapped entries (`key=f"fc02_{addr}"`, `label=f"FC02@{addr}"`, `verified=False`) so partial mock fixtures work without assuming every `config/registers.yaml` key is present.
    *   Implement `enrich_config_diff(diff, reg_map)`: parse `fc{fc}:{addr}`, read `old_raw = entry.get("old")` (optional) and `new_raw = entry["new"]`, decode via `decode_register(reg, [val]).value` only when `reg is not None and reg.register_count == 1`, and fall back to `{key: None, name: f"FC{fc:02d}@{addr}", unit: None, verified: False, old_decoded: old_raw, new_decoded: new_raw}` otherwise.

#### 17. `src/sprsun_monitor/api/schemas.py` (Create)

*   **Type / Scope:** API Response Schemas
*   **Proposed Changes:** Define Pydantic v2 models matching Section 5: `HealthResponse`, `RegisterMetadataItem`, `Fc02BitMetadataItem`, `MetadataResponse` (reusing `DeviceMetadata` from `registers/schema.py`), `LiveTemperatures`, `LivePressures`, `LiveActuators`, `LiveResponse` (`candidates: dict[str, int | float | bool]`, `fc02: dict[str, bool | None]`), `SteppedRelaySeries`, `DutyCycleRelaySeries`, `RelayPayload`, `TelemetrySeriesPayload`, `TelemetryResponse`, `EnergyResponse` (extending `EnergySummary` with `tz: str`), `FoulingBandSeries`, `FoulingResponse`, `DiagnosticsResponse`, `EnrichedDiffEntry`, `ConfigSnapshotItem`, `ConfigSnapshotsResponse`, and `CalibrationResponse`.

#### 18. `src/sprsun_monitor/api/routes.py` (Create)

*   **Type / Scope:** Read-Only HTTP Route Handlers
*   **Proposed Changes:** Implement `GET`-only synchronous `def` handlers on an `APIRouter`:
    *   Window resolver enforcing Section 5 rules: endpoint defaults (`24h` for telemetry/energy/diagnostics; `season` = `180 d` for fouling), presets (`6h`, `24h`, `7d`, `30d`, `90d`, `season`; `/api/v1/fouling` rejects `6h`/`24h`/`7d` with `422`), `422` when combining `preset` with `start`/`end`, `end` defaults to `now(UTC)` when only `start` is given, `422` when `start >= end`, `tz` validated via `validate_iana_timezone` (catching `ZoneInfoNotFoundError` -> `422`) and echoed in responses even on non-`1d` buckets, naive ISO timestamps interpreted in validated `tz` and converted to UTC, `422` on spans `> 400 d`, and `422` on explicit telemetry `resolution=raw` above `48 h` (energy `bucket=raw` computes one whole-window total and is allowed up to `400 d`).
    *   Adaptive resolution & bucket selectors matching Section 5 (`auto` telemetry and `auto` energy/diagnostics).
    *   `/health` catching `StorageUnavailableError` / `StorageTimeoutError` locally and returning HTTP `503` with structured `HealthResponse`.
    *   `/api/v1/live` returning `200` `LiveResponse(has_data=False, is_stale=True, candidates={}, fc02={})` on empty DB, computing instantaneous power via `evaluate_instantaneous_power(telemetry_row_to_power_sample(row), cal)`, unpacking nullable `FC02` masks as `dict[str, bool | None]`, and attaching `fetch_latest_diagnostic(tier="fast")`.
    *   `/api/v1/telemetry` returning columnar `TelemetryResponse` (computing `power_heaters_w = chassis_heater_w + crank_heater_w + backup_heater_w`, bucketed `delta_t_c` and `dhw_minus_outlet_c` from bucket averages, `gap_capped` + `unit_status_candidate` + `drive_temp_candidate` on `raw` only, `relays.mode = "stepped"` vs `"duty_cycle"`).
    *   `/api/v1/energy` calling `repo.query_energy(..., tz=tz)` in a single pool checkout.
    *   `/api/v1/fouling` inverting `api_cfg.fouling_bands_kw` via `invert_comp_power_band_kw()` and calling `repo.query_fouling_daily()`.
    *   `/api/v1/diagnostics`, `/api/v1/config-snapshots` (via `enrich_config_diff()`), and `/api/v1/calibration`.

#### 19. `src/sprsun_monitor/api/app.py` (Create)

*   **Type / Scope:** FastAPI Application Factory
*   **Proposed Changes:** Implement `create_app(*, repo=None, reg_map=None, api_cfg=None, db_cfg=None) -> FastAPI`:
    *   Lifespan opening/closing `psycopg_pool.ConnectionPool` (`min_size=api_cfg.pool_min_size`, `max_size=api_cfg.pool_max_size`, `timeout=api_cfg.pool_timeout_s`, `kwargs={"autocommit": True, "connect_timeout": db_cfg.connect_timeout_s, "options": f"-c statement_timeout={api_cfg.statement_timeout_ms} -c default_transaction_read_only=on"}`) and constructing `ReadOnlyStorageRepository(pool)` when `repo is None` (bypassed when a fake `repo` is injected in unit tests).
    *   Add `GZipMiddleware(minimum_size=1000)` and omit CORS middleware (same-origin only).
    *   Mount `CacheControlStaticFiles(StaticFiles)` at `"/static"` setting `Cache-Control: public, max-age=31536000, immutable` for `/static/vendor/*` and `Cache-Control: no-cache` for app `.html`/`.css`/`.js`; serve `GET /` via `FileResponse(..., headers={"Cache-Control": "no-cache"})`.
    *   Register exception handlers mapping `StorageUnavailableError -> 503`, `StorageTimeoutError -> 504`, and `ValueError -> 422`.

#### 20. `src/sprsun_monitor/api/static/index.html` (Create)

*   **Type / Scope:** Static Frontend Shell
*   **Proposed Changes:** Single-page HTML shell with top control bar (preset buttons `6h`, `24h`, `7d`, `30d`, `90d`, `Season`, custom date range inputs, `VI`/`Direct` model toggle, auto-refresh pause toggle, data-age status pill), live KPI cards strip, error banner, and four tab containers (Overview, Energy, Fouling ΔT, Diagnostics & System). Loads `/static/vendor/echarts.min.js?v=5.6.0` and local ES modules (`api.js`, `charts.js`, `app.js`).

#### 21. `src/sprsun_monitor/api/static/styles.css` (Create)

*   **Type / Scope:** Responsive Stylesheet
*   **Proposed Changes:** Mobile-first CSS Grid/Flexbox styles with `prefers-color-scheme` light/dark CSS custom properties, `tabular-nums` KPI formatting, responsive chart heights for phone screens, and visual state classes (amber border/badge for stale data and tank-bleed warnings; muted tag for unverified candidate signals).

#### 22. `src/sprsun_monitor/api/static/api.js` (Create)

*   **Type / Scope:** Frontend HTTP Client
*   **Proposed Changes:** Thin `fetch()` wrapper with per-tab `AbortController` request cancellation, URL parameter encoding, JSON parsing, and structured error extraction (`{status, detail}`) driving the UI error banner on `503`/`504`/network failures.

#### 23. `src/sprsun_monitor/api/static/charts.js` (Create)

*   **Type / Scope:** Apache ECharts Panel Builders
*   **Proposed Changes:** Chart constructors and incremental update helpers for: Hydraulics/Temperatures (`B1–B5`, `B8–B9`, `B8 - B2` positive bleed area `> 0.5 °C`, `B2 - B1`, inserting `null` line breaks on `gap_capped == true` in `raw` mode, optional refrigerant probes + `B6`/`B7` pressures toggle), Power & Modulation (stacked component Watts + compressor `rps` + `unit_status_candidate` in `raw` mode), `FC02` Relays (stepped 0/1 tracks for `stepped` mode; duty-cycle `%` **bar charts** with `any_active` tooltip badges for `duty_cycle` mode), Energy Stacked kWh (`15m`/`1h`/`1d` + coverage `%`), Season Fouling Daily Median ΔT by load band + `outdoor_temp_c` secondary axis, and Diagnostics latency/retries. Connects overview charts with `echarts.connect('telemetry-group')` and handles viewport resizes via `ResizeObserver`.

#### 24. `src/sprsun_monitor/api/static/app.js` (Create)

*   **Type / Scope:** Frontend State Controller
*   **Proposed Changes:** Bootstraps `/api/v1/metadata` and `/api/v1/calibration` (falling back to `model="vi"` with warning banner if calibration returns `503`), configures `Intl.DateTimeFormat` for `metadata.display_timezone`, evaluates staleness (`is_stale` / `> 90 s`) and tank-bleed (`B8 > B2 + 0.5 °C`) state classes on KPI cards, manages presets/custom ranges and `VI`/`Direct` toggle, runs 25 s incremental tail polling on `6h`/`24h` (`/api/v1/telemetry?start=<last_ts>&resolution=raw` omitting `end`, deduplicating incoming `ts <= last_ts`, appending new points, and trimming points older than window start while preserving `dataZoom`; full resync on preset change, model switch, or visibility resume after `> 10 min`), implements the "hide constant `FC02` bits" filter (hiding bits whose value does not change across non-null samples in the active window), and renders the read-only `config_snapshots` diff table and `power_calibration` table.

#### 25. `src/sprsun_monitor/api/static/vendor/echarts.min.js` (Create)

*   **Type / Scope:** Vendored Third-Party Library
*   **Proposed Changes:** Vendor official **Apache ECharts 5.6.0** minified release (`echarts@5.6.0/dist/echarts.min.js`) so the dashboard runs offline on home LAN with zero CDN requests.

#### 26. `src/sprsun_monitor/api/static/vendor/LICENSE-ECHARTS.txt` (Create)

*   **Type / Scope:** Third-Party License & Provenance
*   **Proposed Changes:** Record Apache ECharts `5.6.0` Apache-2.0 license text, official release download URL, and verified SHA-256 checksum.

#### 27. `tests/test_energy_integrator.py` (Modify)

*   **Type / Scope:** Offline Unit Tests
*   **Proposed Changes:** Add tests for `evaluate_instantaneous_power()` (active heating, idle `0.2 A` current zeroing, fixed-speed pump `93 W`, fan feedback precedence, exact parity with `evaluate_basis_energy() * 1000.0`) and `invert_comp_power_band_kw()` (`0 <= low_kw < high_kw` validation, clamping below overhead, and round-trip consistency against `evaluate_instantaneous_power()` for both `vi` and `direct`).

#### 28. `tests/test_storage_offline.py` (Modify)

*   **Type / Scope:** Offline Storage Unit Tests
*   **Proposed Changes:** Update `cal_row` in `test_repository_query_energy_raw_and_bucketed_weighted_avg` from 14 to 16 elements (`updated_at`, `notes`). Add stub-pool and stub-cursor tests for `ReadOnlyStorageRepository`: `QueryCanceled -> StorageTimeoutError`, `UndefinedTable -> StorageUnavailableError`, `ORDER BY is_active DESC, id DESC LIMIT 1` preservation, single-checkout `query_energy()`, `time_bucket('1 day', ts, 'Europe/Warsaw')` SQL parameterization, Polish DST spring-forward (`23 h`) and fall-back (`25 h`) `bucket_end` / `coverage_pct`, single-pass bitwise `FC02` duty-cycle calculation (including `addr - 178` shift), dynamic fouling SQL band parameterization + `min_samples` masking, and diagnostics/config-snapshot queries.

#### 29. `tests/test_api.py` (Create)

*   **Type / Scope:** Offline FastAPI Unit Tests
*   **Proposed Changes:** Test all endpoints via `fastapi.testclient.TestClient` backed by an in-memory fake `ReadOnlyStorageRepository` and `fw2325_mock_register_map` from `tests/conftest.py`: verify no `POST`/`PUT`/`PATCH`/`DELETE` routes exist anywhere in the FastAPI app; verify `/health` (`200` and degraded `503` payload); verify `/api/v1/metadata` YAML fidelity, `series_key` (`None` for unplotted keys), and `fc02_{addr}` fallback on partial mock maps; verify `/api/v1/live` (active + nullable `FC02` masks + empty-DB `200` `has_data=False, is_stale=True` + staleness flag); verify `/api/v1/telemetry` columnar payload (`stepped` + `gap_capped` + `candidates` on `raw` vs `duty_cycle` + average-derived `delta_t_c` on bucketed); verify `/api/v1/energy` (`bucket=raw` whole-window summary on `season`, model toggle, and `tz`); verify `/api/v1/fouling` (preset `422` on `24h`, band inversion, `min_samples` `None` masking); verify `/api/v1/diagnostics` (`ok_rate_pct=None` on zero cycles); verify `/api/v1/config-snapshots` diff enrichment (unmapped address fallback, optional `old`, `register_count > 1` guard); verify `/api/v1/calibration`; verify static `/` (`Cache-Control: no-cache`) and `/static/vendor/echarts.min.js` (`immutable` `Cache-Control`); verify `422` guardrails (`raw > 48 h`, invalid `tz` catching `ZoneInfoNotFoundError`, `window > 400 d`, conflicting `preset` + `start`), `503` on `StorageUnavailableError`, and `504` on `StorageTimeoutError`.

#### 30. `tests/test_timescaledb_integration.py` (Modify)

*   **Type / Scope:** Opt-In TimescaleDB Integration Tests
*   **Proposed Changes:** Add an opt-in `@pytest.mark.integration` test creating a read-only `ConnectionPool` (`default_transaction_read_only = on`) and `ReadOnlyStorageRepository` against Docker TimescaleDB to verify: (a) PostgreSQL rejects write SQL on the API pool with `ReadOnlySqlTransaction`, (b) `time_bucket('1 day', ts, 'Europe/Warsaw')` produces exact `23 h` / `25 h` calendar-day spans across a CET/CEST DST transition, (c) `query_telemetry_bucketed` captures a single-sample 25 s relay pulse as `duty_pct > 0` and `any_active = True`, (d) `query_fouling_daily` excludes defrost (effective fan RPM = `0`: `dc_fan2_feedback_rpm = 0` and `dc_fan1_feedback_rpm = 0`) and morning tank-bleed (`B8 > B2 + 0.5`) rows while masking sub-`min_samples` bands to `None`, and (e) end-to-end `TestClient` calls against live TimescaleDB return `200`.

#### 31. `README.md` (Modify)

*   **Type / Scope:** Project Documentation
*   **Proposed Changes:** Add a Phase 3 Dashboard & API quickstart section covering `docker compose up -d` (`api` on `http://<host>:8080`), local `uv run sprsun serve`, `SPRSUN_API_*` environment variables, and LAN/Tailscale access notes. Update the stale Phase 3 Roadmap bullet (`README.md:126`) from Grafana/Continuous Aggregates to FastAPI + static ECharts dashboard.

#### 32. `docs/STATUS.md` (Modify — upon implementation completion)

*   **Type / Scope:** Engineering Journal
*   **Proposed Changes:** Update Phase 3 status in the Roadmap table and prepend a Phase 3 implementation journal entry at the top of Section 5 (matching the in-file Section 5 template) once code and verification pass.

### Verification Plan

*   **Static Analysis & Linting:** `uv run ruff check src tests` (must pass with zero warnings or errors).
*   **Offline Unit & API Tests:** `uv run pytest -v` (must pass offline without Docker or Elfin-EW11, including `tests/test_readonly_guard.py`, `tests/test_energy_integrator.py`, `tests/test_storage_offline.py`, and `tests/test_api.py`).
*   **Wheel Asset Packaging Check:** Build wheel via `uv build --wheel` and confirm `sprsun_monitor/api/static/index.html` and `sprsun_monitor/api/static/vendor/echarts.min.js` are present inside the `.whl` archive.
*   **TimescaleDB Integration Tests (Opt-In):** With Docker Compose `timescaledb` running and `SPRSUN_TEST_DB_URL` set, run `uv run pytest -m integration -v` to verify PostgreSQL `default_transaction_read_only = on`, DST-aligned `23 h` / `25 h` `time_bucket`, bitwise `FC02` SQL aggregation, and fouling steady-state filtering end to end.
*   **Container Build & Live Smoke Verification:**
    *   `docker compose build api` and `docker compose up -d api`; confirm `timescaledb`, `poller`, and `api` report `healthy` in `docker compose ps` and `docker inspect --format '{{.RestartCount}}' <poller_container>` remains `0`.
    *   Confirm HTTP `200` responses (and valid JSON / expected headers) from `http://127.0.0.1:8080/` (`Cache-Control: no-cache`), `http://127.0.0.1:8080/static/vendor/echarts.min.js?v=5.6.0` (`Cache-Control: public, max-age=31536000, immutable`), `http://127.0.0.1:8080/health` (`status == "ok"`, `db_ok == true`, `schema_ok == true`), and all `/api/v1/*` endpoints (`metadata`, `live`, `telemetry?preset=24h`, `energy?preset=7d&bucket=1d`, `fouling?preset=season`, `diagnostics?preset=24h`, `config-snapshots`, `calibration`).
    *   Manual browser check on desktop (`1440×900`) and mobile (`375×812`) viewports confirming zero external network requests in DevTools Network tab, synchronized crosshairs across Overview charts, incremental 25 s tail updates preserving zoom, `VI`/`Direct` toggle recalculation, auto-refresh pause behavior, and `FC02` mode switch between `24h` (stepped) and `7d` (duty-cycle `%` bar chart).
