# Phase 3.3: Open-Meteo Weather Integration & Estimated COP / Carnot Analytics (Backend & Data Layer)

*   **Author:** mgt323
*   **Status:** Proposed
*   **Date:** 2026-12-27

---

## Overview

Phases 2 through 3.2 established a read-only TimescaleDB pipeline, FastAPI query service, and localized Apache ECharts dashboard for the **Sprsun Select CGK-025V3L** heat pump (Carel controller, firmware `2325`). Currently, the stack relies solely on the heat pump's built-in outdoor probe (`B3`), which suffers from defrost thermal-soak distortion (`38.5–40.5 °C` spikes with a `2–3 min` cooling tail) and provides no humidity, dew point, solar radiation, or forecast context. Furthermore, the backend computes electrical input (`kWh` / `W`) without estimating thermal output (`kW` / `kWh`), hydraulic Coefficient of Performance (`Est. COP` / `eSCOP`), or a flow-independent Carnot efficiency sanity check.

Phase 3.3 delivers the **backend, database migration, weather ingestion worker, COP / Carnot physics module, and read-only HTTP/JSON API contracts** needed to address those gaps. It introduces a dedicated `weather` container polling Open-Meteo hourly into a standard PostgreSQL `weather_hourly` table via additive migration `002_weather_hourly.sql`, side-effect-free centralized frost-risk and COP/Carnot formulas in `src/sprsun_monitor/energy/cop.py`, and backward-compatible read-only API extensions on `/api/v1/*`. The live `poller` (`RestartCount == 0`) and `timescaledb` containers remain uninterrupted; Phase 3.4 implements all visual dashboard widgets against these API contracts.

## Domain & Phase 3.3 Terminology

| Term | Definition in This System |
| :--- | :--- |
| **Elfin-EW11 (`EW11`)** | Local RS485-to-Modbus-TCP gateway (`192.168.0.207:502`, Unit ID `1`) polled exclusively by the `poller` container. |
| **Carel probes & DB columns (`B1`–`B4`, `B8`)** | `B1` = `inlet_temp_c` (return water, `°C`); `B2` = `outlet_temp_c` (supply water, `°C`); `B3` = `outdoor_temp_c` (unit outdoor probe, `°C`); `B4` = `discharge_gas_temp_c` (compressor discharge gas, `°C`); `B8` = `hot_water_temp_c` (`300 L` Domestic Hot Water [DHW] tank NTC sensor, `°C`). |
| **Carel registers & `candidates`** | `D03` (`FC02@7`, bit `7` in `raw_fc02_0_14_mask`) = 4-way reversing valve active during defrost (`verified: false`). `FC03@206` = `evaporation_temp_c` (verified). `FC03@208` = discharge superheat (`K`, `verified: false`), persisted inside the `telemetry_fast.candidates` JSONB map under key `drive_temp_candidate` (with forward-compatible fallback lookup for `discharge_superheat`). |
| **DHW bleed (`B8 > B2`)** | The `300 L` DHW tank upper coil sits in series downstream of `B2` and upstream of space heating (`B1`), while its lower coil receives solar thermal heat and a standalone `2 kW` immersion heater (`19:50–21:00`). When `B8 > B2` with the pump running, heat transfers from the DHW tank into the space-heating loop, warming `B1` above `B2` and narrowing or inverting `B2 - B1`. The `B2 >= B8 - 0.5` guard excludes this transient from heating COP. |
| **`VI` vs. `Direct` & `valid_hours` / `gap_capped`** | Two virtual AC electrical power models in `energy/integrator.py`: `VI` uses $\sqrt{3} \cdot U \cdot I \cdot \cos\varphi$; `Direct` scales `motor_power_kw` (`0.1 kW` steps). `telemetry_fast.valid_hours` records `interval_s / 3600.0` for contiguous intervals and `0.0` when `gap_capped = TRUE` (inter-sample gap `> 300 s` or first sample after restart). |
| **`operating_state` & `b3_clean`** | `operating_state` (`"heating" \| "defrost" \| "standby" \| "shutdown"`) is classified in `energy/state.py` from `comp_act_speed_rps`, outdoor fan RPM, `pump_output_pct`, and `D03`. `b3_clean` (`clean_outdoor_temp_c`) is the existing defrost-masked `B3` outdoor average excluding defrost intervals and their 3-minute post-defrost cooling tail. |
| **Circulation Pump Speed 3** | Fixed 3-speed AC boiler-room pump operating at constant `93 W` (`estimated_flow_lpm = 16.5 L/min`, ~`1.0 m³/h`). |
| **`weather_hourly`** | Standard PostgreSQL (non-hypertable) table (~8,760 rows/year) keyed by `ts TIMESTAMPTZ PRIMARY KEY`, storing archived past hours (`ts <= now`) and upcoming forecast hours (`ts > now`) upserted from Open-Meteo. |
| **Open-Meteo radiation variables** | `shortwave_radiation`, `direct_radiation`, and `diffuse_radiation` (`W/m²`), each backward-averaged over the preceding hour `(ts - 1h, ts]` in `UTC`. |
| **Frost-risk tier** | Categorical frost/icing risk (`"none" \| "low" \| "moderate" \| "high"`) derived from `temperature_2m`, `relative_humidity_2m`, and `dew_point_2m` to contextualize outdoor coil frosting and defrost frequency. |
| **Hydraulic `Est. COP` / `eSCOP`** | Flow-assumed thermal output $Q_{\text{th}}$ divided by electrical input power (instantaneous `Est. COP`) or net signed thermal energy $E_{\text{th,net}}$ divided by total electrical energy over a window (`eSCOP`, estimated Seasonal Coefficient of Performance). Flagged `is_estimated: true` because no physical flowmeter is installed. |
| **Glycol heat capacity (`glycol_heat_cap_wh_per_l_k`)** | Volumetric heat capacity of the ~35% propylene-glycol working fluid (`1.07 Wh/(L·K)` default vs. `1.163 Wh/(L·K)` for pure water), configured via `ApiConfig` / `.env` alongside `estimated_flow_lpm` (`16.5 L/min`). |
| **`COP_Carnot` & `carnot_efficiency_ratio`** | Flow-independent theoretical Carnot heating limit $(T_{\text{cond}} + 273.15) / (T_{\text{cond}} - T_{\text{evap}})$ derived from `evaporation_temp_c` (`FC03@206`) and $T_{\text{cond}} = B4 - \text{FC03@208}$. `carnot_efficiency_ratio = est_cop_system / cop_carnot` (~`0.40–0.55` for typical R32 inverter heat pumps) cross-checks the constant-flow assumption; because assumed flow is fixed, reduced real flow (e.g., fouling or closed valves) raises $\Delta T$ and pushes `est_cop_system` and `carnot_efficiency_ratio` *upward* above the expected band. |
| **`sprsun_test`** | Isolated PostgreSQL/TimescaleDB database used exclusively for opt-in `@pytest.mark.integration` tests via `SPRSUN_TEST_DB_URL`. |

## The Problem

1. **Incomplete and distorted outdoor environmental context:** The unit's `B3` probe heats up during defrost cycles and provides temperature only. Without local relative humidity, dew point, solar radiation, wind, and short-range forecasts, operators cannot correlate defrost bursts with high-humidity frost bands, distinguish solar-assisted DHW gains (`B8` rising during idle) from immersion heater activity, or anticipate upcoming cold snaps.
2. **No thermal output or efficiency visibility:** Phases 2–3 track electrical consumption (`VI` and `Direct` kWh) and hydraulic $\Delta T$ (`B2 - B1`), but do not compute estimated thermal power (`kW`), net system `eSCOP` (accounting for heat extracted from the house during defrost), or a flow-independent refrigerant-cycle Carnot check to validate assumed circulation flow (`16.5 L/min` on Circulation Pump Speed 3).
3. **Operational isolation requirements:** Adding internet-facing weather ingestion must neither grant write privileges to the read-only `api` container (`default_transaction_read_only=on`), nor couple local RS485 Modbus polling (`poller`) to WAN/DNS failures, nor modify the applied `001_initial_schema.sql` migration checksum or require restarting `poller`.

## Goals

*   **Isolated Open-Meteo hourly ingestion (`002_weather_hourly.sql`, `WeatherConfig`, `src/sprsun_monitor/weather/`, `sprsun weather`):**
    *   Add additive migration `002_weather_hourly.sql` creating the standard PostgreSQL `weather_hourly` table without touching `001_initial_schema.sql` or `power_calibration`.
    *   Add `WeatherConfig(BaseSettings)` (`SPRSUN_WEATHER_*`) with Brzeg Dolny defaults (`51.27, 16.72`), `model = "icon_seamless"`, `past_days = 7`, `forecast_days = 3`, `poll_interval_s = 3600`, `request_timeout_s = 15.0`, and `stale_threshold_s = 10800.0`.
    *   Implement a dedicated `weather` Docker Compose service (`command: ["weather"]`) and `sprsun weather [--once]` CLI command that applies pending migrations idempotently at startup, fetches `past_days=7&forecast_days=3` (~240 hourly rows) on every hourly sync (self-healing multi-day outages without branching state), retries transient errors with bounded backoff, and never accesses Elfin-EW11.
    *   Promote `httpx` from dev dependency to runtime dependency in `pyproject.toml` and regenerate `uv.lock`.
*   **Side-effect-free centralized frost-risk and COP/Carnot physics (`src/sprsun_monitor/energy/cop.py`):**
    *   Implement `classify_frost_risk(temperature_2m, relative_humidity_2m, dew_point_2m)` returning `"none" | "low" | "moderate" | "high"`.
    *   Implement hydraulic thermal power ($Q_{\text{th}}$), gated instantaneous live COP (`est_thermal_kw`, `est_cop_system`, `est_cop_comp`), signed net vs. heating-only thermal energy (`est_thermal_kwh_net`, `est_thermal_kwh_heating_only`, `est_scop`), and gated refrigerant-cycle Carnot math (`condensing_temp_c`, `cop_carnot`, `carnot_efficiency_ratio`), flagging hydraulic outputs with `is_estimated: true` and binding COP/eSCOP ratios to the request's `selected_model` (`vi` or `direct`).
    *   Configure `estimated_flow_lpm` (`16.5`) and `glycol_heat_cap_wh_per_l_k` (`1.07`) on `ApiConfig` / `.env` and pass them as primitive floats into `storage/` rather than altering `power_calibration`.
*   **Backward-compatible read-only API extensions (`/api/v1/*`):**
    *   Add `GET /api/v1/weather` returning `current` (with `frost_risk`, `fetched_at`, `is_stale`), `history` (`ts <= now_utc`), and `forecast` (`ts > now_utc`, up to `forecast_hours`, default `48`).
    *   Extend `GET /api/v1/live` with additive nullable `cop` and `weather` objects on a single consolidated DB checkout.
    *   Extend `GET /api/v1/energy` and `GET /api/v1/energy/temperature-profile` with additive thermal energy, `est_scop`, `avg_cop_carnot`, and joined `weather_hourly` fields (`weather_temp_c`, `weather_rh_pct`, `weather_solar_wm2`, `outdoor_temp_source`).
    *   Extend `GET /api/v1/metadata` with `cop_estimation` assumptions and `weather` configuration summary for Phase 3.4 UI transparency.
    *   Handle missing or empty `weather_hourly` in `ReadOnlyStorageRepository` by catching `psycopg.errors.UndefinedTable` inside weather queries (returning `None` / empty lists with HTTP `200` instead of `503`) if `api` starts before `weather` applies migration `002`.
*   **Safety & hermetic verification:**
    *   Preserve AST zero-write Modbus guard (`tests/test_readonly_guard.py`), `GET`-only API routes, `default_transaction_read_only=on` on `api`, and `poller` `RestartCount == 0`.
    *   Keep default `uv run pytest -v` offline (mocking Open-Meteo via `httpx.MockTransport` or injected client; excluding `@pytest.mark.integration`) and add opt-in `@pytest.mark.integration` tests targeting isolated `sprsun_test`.

## Non-Goals

*   **No frontend / UI rework in Phase 3.3:** Phase 3.4 implements SVG animations, weather forecast cards, COP gauges, and solar/frost overlays against these API contracts.
*   **No `power_calibration` table edits or UI calibration controls:** Phase 4 covers database-backed calibration editing and flow-rate tuning.
*   **No modifications to `001_initial_schema.sql`, `telemetry_fast` schema, or `poller`:** Query-time SQL computes thermal energy and Carnot metrics from existing `telemetry_fast` columns so `poller` requires zero code changes and zero restarts.
*   **No tilted-plane solar irradiance in Phase 3.3:** `solar_tilt_deg`, `solar_azimuth_deg`, and `global_tilted_irradiance` are omitted until a UI or analytics consumer needs tilted-plane modeling (`shortwave_radiation`, `direct_radiation`, and `diffuse_radiation` suffice for solar-thermal detection).
*   **No Modbus writes or API mutations:** All `/api/v1/*` endpoints remain `GET`-only.
*   **No Open-Meteo `current=` or `daily=` endpoints:** API endpoints and workers derive all current, historical, and forecast data from the `hourly=` series in `UTC`.

## Critical User Journeys (CUJs)

### CUJ 1: First-Time Weather Container Startup & 7-Day Backfill

*   **Given**: `timescaledb` and `poller` are running with `001_initial_schema.sql` applied; `002_weather_hourly.sql` has not yet run; `weather` container starts via `docker compose up -d --build weather`.
*   **When**: `sprsun weather` boots and runs its initial sync cycle against Open-Meteo.
*   **Then**: `MigrationRunner` acquires the advisory lock and applies `002_weather_hourly.sql` without altering `001`; `weather` requests `past_days=7&forecast_days=3`, upserts ~240 hourly rows with `fetched_at` and `model`, writes `/tmp/weather.healthy`, and sleeps until the next hourly tick while `poller` maintains `RestartCount == 0`.

### CUJ 2: API Startup Race Before Migration `002`

*   **Given**: `api` container is rebuilt and started before `weather` has applied `002_weather_hourly.sql` (or `weather_hourly` exists with zero rows due to a WAN outage).
*   **When**: A client requests `GET /api/v1/live`, `GET /api/v1/weather`, or `GET /api/v1/energy/temperature-profile`.
*   **Then**: Every endpoint returns HTTP `200` (never `503`): `/api/v1/live` returns `weather: null` (with `cop` still populated if heating); `/api/v1/weather` returns `current: null, history: [], forecast: []`; `/api/v1/energy/temperature-profile` sets `weather_temp_c: null`, `weather_rh_pct: null`, `weather_solar_wm2: null`, and `outdoor_temp_source: "b3_clean"`.

### CUJ 3: Live Heating vs. Defrost / Shutdown COP & Carnot Inspection

*   **Given**: The heat pump transitions across active heating (`comp_act_speed_rps > 0`, `motor_voltage_v > 0`, `B2 > B1`, `B2 >= B8 - 0.5`, `T_cond - T_evap >= 5 K`), defrost (`D03` active or `fan == 0`), and overnight shutdown (`pump_output_pct == 0`).
*   **When**: Phase 3.4 UI polls `GET /api/v1/live`.
*   **Then**: During active heating, `cop` reports `is_estimated: true`, `est_thermal_kw`, `est_cop_system`, `est_cop_comp`, `condensing_temp_c`, `cop_carnot`, and `carnot_efficiency_ratio` (typically `0.40–0.55`). During defrost, morning DHW bleed (`B2 < B8 - 0.5`), standby, or shutdown, `cop` remains a populated `LiveCopSnapshot` (`is_estimated: true`) whose gated numeric fields (`est_thermal_kw`, `est_cop_system`, `est_cop_comp`, `condensing_temp_c`, `cop_carnot`, `carnot_efficiency_ratio`) are `null` (`cop` is `null` only when `has_data == false`).

### CUJ 4: Daily Energy & Temperature-Profile Analysis with Net eSCOP and Weather Join

*   **Given**: Multiple days of `telemetry_fast` rows (including defrost cycles and passive standby DHW bleed) and `weather_hourly` rows exist in TimescaleDB.
*   **When**: A client queries `GET /api/v1/energy?preset=7d&bucket=1d` and `GET /api/v1/energy/temperature-profile?preset=7d`.
*   **Then**: Each day and summary reports `est_thermal_kwh_net` (with negative defrost $\Delta T$ subtracted while compressor-off DHW bleed is excluded), `est_thermal_kwh_heating_only`, `est_scop`, and `avg_cop_carnot`. Daily temperature-profile points join `weather_hourly` (`ts <= now_utc`, requiring `>= 18` hours/day) for `weather_temp_c`, `weather_rh_pct`, and `weather_solar_wm2` with `outdoor_temp_source: "open_meteo"`, falling back to `"b3_clean"` for days with fewer than 18 weather hours.

---

## Technical Plan (Architecture)

### System Component & Data-Flow Topology

Phase 3.3 adds an isolated `weather` worker container alongside the existing `timescaledb`, `poller`, and `api` containers on `sprsun_net`. Only `weather` makes outbound HTTPS calls (to Open-Meteo) and writes to `weather_hourly`; `poller` stays local to Elfin-EW11 (`192.168.0.207:502`) and `api` remains read-only (`default_transaction_read_only=on`).

```mermaid
flowchart LR
    OM["Open-Meteo API\n(/v1/forecast, UTC hourly)"]
    EW11["Elfin-EW11\n(192.168.0.207:502)"]

    subgraph Docker["Docker Compose (sprsun_net)"]
        W["weather container\n(sprsun weather, RW DB)"]
        P["poller container\n(sprsun poll, UNCHANGED)"]
        DB[("timescaledb\ntelemetry_fast\nweather_hourly [new]")]
        API["api container\n(sprsun serve, RO pool)"]
    end

    UI["Phase 3.4 UI / HTTP Clients"]

    OM -->|"HTTPS GET hourly\n(httpx, bounded retry)"| W
    EW11 -->|"Modbus TCP FC02/FC03"| P
    W -->|"Migration 002 +\nUPSERT weather_hourly"| DB
    P -->|"INSERT telemetry_fast\n(RestartCount == 0)"| DB
    DB -->|"RO SELECT\n(UndefinedTable fallback)"| API
    API -->|"GET /api/v1/weather, live,\nenergy, temperature-profile, metadata"| UI
```

---

### 1. Database Migration & Storage Layer (`002_weather_hourly.sql`)

#### Additive Schema (`src/sprsun_monitor/storage/migrations/002_weather_hourly.sql`)

Phase 3.3 does not modify `001_initial_schema.sql` or `power_calibration`, preserving applied SHA-256 checksums. Migration `002_weather_hourly.sql` creates a standard PostgreSQL (non-hypertable) table (~8,760 rows/year):

```sql
CREATE TABLE IF NOT EXISTS weather_hourly (
    ts TIMESTAMPTZ PRIMARY KEY,
    temperature_2m DOUBLE PRECISION,
    relative_humidity_2m DOUBLE PRECISION,
    dew_point_2m DOUBLE PRECISION,
    cloud_cover DOUBLE PRECISION,
    wind_speed_10m DOUBLE PRECISION,
    precipitation DOUBLE PRECISION,
    weather_code SMALLINT,
    shortwave_radiation DOUBLE PRECISION,
    direct_radiation DOUBLE PRECISION,
    diffuse_radiation DOUBLE PRECISION,
    surface_pressure DOUBLE PRECISION,
    model TEXT NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

*   **Indexing:** The primary key B-tree on `ts` covers all range scans (`ts >= start AND ts < end`), latest-hour lookups (`WHERE ts <= %s ORDER BY ts DESC LIMIT 1`), and forecast lookups (`WHERE ts > %s ORDER BY ts ASC`).
*   **Idempotent Upserts:** `StorageRepository.upsert_weather_hourly(rows)` inserts rows in a single transaction with `ON CONFLICT (ts) DO UPDATE SET ...`, allowing recent archived reanalysis/model updates (`past_days=7`) to overwrite earlier forecast values for the same `ts` while updating `fetched_at` and `model`. Rows where all 11 weather fields are `None` (e.g., beyond a model's forecast horizon) are skipped before upsert.
*   **Missing-Table Fallback in `ReadOnlyStorageRepository`:** Weather-reading queries catch `psycopg.errors.UndefinedTable` directly inside their `_op(conn)` callbacks (before `_run_db`'s outer `UndefinedTable -> StorageUnavailableError` translation) and return `None` or empty lists. Because the read-only pool uses `autocommit=True`, catching `UndefinedTable` leaves the connection usable for subsequent queries on the same checkout and adds zero extra SQL round-trips in steady state. Missing `telemetry_fast` continues to return HTTP `503`.

---

### 2. Configuration & Open-Meteo Ingestion (`WeatherConfig`, `src/sprsun_monitor/weather/`)

#### Configuration (`src/sprsun_monitor/config.py`)

*   **`WeatherConfig(BaseSettings)`** (`env_prefix="SPRSUN_WEATHER_"`, `env_file=".env"`, `extra="ignore"`):
    *   `latitude: float = Field(default=51.27, ge=-90.0, le=90.0)`
    *   `longitude: float = Field(default=16.72, ge=-180.0, le=180.0)`
    *   `model: str = "icon_seamless"` (overridable via `SPRSUN_WEATHER_MODEL`, e.g., `dwd_icon_seamless`)
    *   `poll_interval_s: int = Field(default=3600, ge=300, le=86400)`
    *   `past_days: int = Field(default=7, ge=0, le=92)` (always fetches 7 past days on every hourly sync, self-healing multi-day outages without backfill branching)
    *   `forecast_days: int = Field(default=3, ge=1, le=7)` (capped at `7` to match DWD `icon_seamless` ~7.5-day horizon)
    *   `request_timeout_s: float = Field(default=15.0, gt=0.0, le=120.0)`
    *   `stale_threshold_s: float = Field(default=10800.0, gt=0.0)` (3 hours)
    *   `heartbeat_path: Path | None = None` (reusing shared `_empty_path_to_none` validator with `PollerConfig`)
    *   Model validator: enforce `stale_threshold_s >= poll_interval_s` so slow polling schedules do not trigger permanent stale alerts.
*   **`ApiConfig` additions** (`env_prefix="SPRSUN_API_"`):
    *   `estimated_flow_lpm: float = Field(default=16.5, gt=0.0, le=200.0)` (~`1.0 m³/h` on Circulation Pump Speed 3)
    *   `glycol_heat_cap_wh_per_l_k: float = Field(default=1.07, gt=0.5, le=1.5)` (~35% propylene glycol)
    *   Passed as primitive `float` parameters into `storage/` query methods so `storage/` never imports `ApiConfig`.

#### Open-Meteo Client (`src/sprsun_monitor/weather/client.py`)

*   Uses `httpx` (promoted from dev to runtime dependency in `pyproject.toml`, `uv.lock` regenerated) with injectable `httpx.Client` / `httpx.BaseTransport` and `sleep_fn` for deterministic offline unit tests. Implements context-manager (`__enter__`/`__exit__`) and `close()` lifecycle owning any internally created `httpx.Client`.
*   Public method `fetch_hourly(self, *, past_days: int | None = None, forecast_days: int | None = None) -> list[WeatherHourlyRow]` calls `GET https://api.open-meteo.com/v1/forecast` with:
    *   `latitude`, `longitude`, `timezone="UTC"`, `models=cfg.model`, `past_days`, `forecast_days`
    *   `hourly`: `temperature_2m,relative_humidity_2m,dew_point_2m,cloud_cover,wind_speed_10m,precipitation,weather_code,shortwave_radiation,direct_radiation,diffuse_radiation,surface_pressure`
    *   Does not request `current=` or `daily=`.
*   Parses `hourly.time` (`"YYYY-MM-DDTHH:MM"`) as UTC-aware `datetime` objects, validates array length alignment against `time`, coerces missing entries to `None`, skips rows where all 11 weather columns are `None`, and returns `list[WeatherHourlyRow]` stamped with `model` and `fetched_at`.
*   **Error normalization & retry policy:** Defines `WeatherClientError(RuntimeError)`. Retries up to 3 attempts with bounded backoff (`1 s`, `3 s`) on `httpx.TransportError`, `httpx.TimeoutException`, HTTP `429`, and `5xx`. Non-429 `4xx`, HTTP `200` JSON payloads containing `{"error": true, ...}`, malformed JSON, missing keys, or mismatched array lengths fail fast by raising `WeatherClientError` without retry.

#### Weather Sync Worker (`src/sprsun_monitor/weather/service.py`) & CLI (`sprsun weather`)

*   **Startup:** Runs `repo.migrate()` idempotently (protected by `MigrationRunner`'s PostgreSQL advisory lock). In continuous mode, retries startup migration with bounded sleep if `StorageUnavailableError` occurs; in `--once` mode, exits non-zero (`typer.Exit(code=1)`) on migration or sync failure.
*   **Sync cycle:** Fetches `past_days=cfg.past_days` (`7`) and `forecast_days=cfg.forecast_days` (`3`), upserts via `repo.upsert_weather_hourly(rows)`, and updates `heartbeat_path` only after a successful upsert.
*   **Resilience:** Catches `WeatherClientError` and `StorageUnavailableError` per cycle, logs the error without crashing the container, and retries after `min(300, poll_interval_s)` seconds on failure (or `poll_interval_s` on success). Reuses shared heartbeat and `SIGTERM`/`SIGINT` loop-exit helpers with `TwoTierPoller`.
*   **CLI & Docker:** Adds `sprsun weather [--once] [--db-url] [--poll-interval] [--past-days] [--forecast-days] [--model]`. Adds `weather` service to `docker-compose.yml` reusing `build: .` with `command: ["weather"]`, `env_file: [.env]`, DB host overrides (`SPRSUN_DB_URL: ""`, `SPRSUN_DB_HOST: timescaledb`, `SPRSUN_DB_PORT: "5432"`, `TZ: UTC`), `SPRSUN_WEATHER_HEARTBEAT_PATH: /tmp/weather.healthy`, and a Python heartbeat healthcheck (`mtime < max(7200, 2.5 * poll_interval_s)`).

---

### 3. Frost-Risk & COP / Carnot Physics (`src/sprsun_monitor/energy/cop.py`)

All formulas live in a side-effect-free, DB-free module `src/sprsun_monitor/energy/cop.py`, reusing `is_compressor_active()` and `_as_float()` from `src/sprsun_monitor/energy/integrator.py`:

#### Frost-Risk Classifier (`classify_frost_risk`)

`classify_frost_risk(temperature_2m: float | None, relative_humidity_2m: float | None, dew_point_2m: float | None) -> FrostRiskLevel` (`Literal["none", "low", "moderate", "high"]`):
*   Return `"none"` if `temperature_2m is None`.
*   Let `dew_spread = temperature_2m - dew_point_2m` when `dew_point_2m is not None`, else `None`. Guard every `RH` and `dew_spread` comparison against `None`.
*   **`"high"`:** `-3.0 <= T <= 4.0` AND (`(RH is not None and RH >= 85.0)` OR `(dew_spread is not None and dew_spread <= 2.0)`).
*   **`"moderate"`:** `-6.0 <= T <= 5.5` AND (`(RH is not None and RH >= 75.0)` OR `(dew_spread is not None and dew_spread <= 3.5)`).
*   **`"low"`:** `-10.0 <= T <= 7.0`, OR (`T < -10.0` AND (`(RH is not None and RH >= 85.0)` OR `(dew_spread is not None and dew_spread <= 2.0)`)).
*   **`"none"`:** Otherwise.

#### Hydraulic Estimated COP (`evaluate_live_cop`, `evaluate_bucket_cop`)

Define the hydraulic thermal conversion constant:

$$k_{\text{th}}\,[\text{kW/K}] = \frac{\text{estimated\_flow\_lpm} \cdot 60 \cdot \text{glycol\_heat\_cap\_wh\_per\_l\_k}}{1000.0}$$

At default settings (`16.5 L/min`, `1.07 Wh/(L·K)`), $k_{\text{th}} = 1.0593\text{ kW/K}$. All `est_cop_*` and `est_scop` ratios bind to the request's resolved `selected_model` (`"vi"` or `"direct"`, matching `LiveResponse.selected_model` and `EnergySummary.model`).

1.  **Instantaneous Live COP (`/api/v1/live`):**
    *   Gated on: `operating_state == "heating"`, `is_compressor_active(sample)` (`comp_act_speed_rps > 0` and `motor_voltage_v > 0`, preventing COP division spikes when `comp_w == 0`), `pump_output_pct > 0`, `outlet_temp_c > inlet_temp_c`, `(hot_water_temp_c is None or outlet_temp_c >= hot_water_temp_c - 0.5)` (excludes DHW bleed), and `total_w > 0` (selected `vi`/`direct` model).
    *   When gated open:
        *   `est_thermal_kw = round(k_th * (outlet_temp_c - inlet_temp_c), 3)`
        *   `est_cop_system = round(est_thermal_kw / (total_w / 1000.0), 2)`
        *   `est_cop_comp = round(est_thermal_kw / (comp_w / 1000.0), 2)` if `comp_w > 0` else `None`
    *   When gated closed (defrost, standby, shutdown, DHW bleed): `evaluate_live_cop(...)` still returns a `LiveCopSnapshot` (`is_estimated=True`, echoed flow/glycol assumptions) with `est_thermal_kw = None`, `est_cop_system = None`, `est_cop_comp = None`.
2.  **Bucketed / Daily Net System eSCOP (`/api/v1/energy`, `/api/v1/energy/temperature-profile`):**
    *   SQL aggregates two thermal basis terms in the existing `telemetry_fast` scan (rectangular integration over `valid_hours`, matching electrical kWh gap-capping without requiring `LAG()` window scans):
        *   `net_delta_t_hours`: $\sum (\text{outlet\_temp\_c} - \text{inlet\_temp\_c}) \cdot \text{valid\_hours}$ filtered by `NOT gap_capped AND comp_act_speed_rps > 0 AND pump_output_pct > 0 AND outlet_temp_c IS NOT NULL AND inlet_temp_c IS NOT NULL`. Requiring `comp_act_speed_rps > 0` captures active heating and defrost cycles (where defrost heat extraction subtracts) while excluding compressor-off standby DHW bleed (`B8 > B2` from solar or the 2 kW immersion heater).
        *   `heating_only_delta_t_hours`: $\sum (\text{outlet\_temp\_c} - \text{inlet\_temp\_c}) \cdot \text{valid\_hours}$ filtered by `NOT gap_capped AND comp_act_speed_rps > 0 AND motor_voltage_v > 0 AND pump_output_pct > 0 AND NOT is_defrost AND outlet_temp_c > inlet_temp_c AND (hot_water_temp_c IS NULL OR outlet_temp_c >= hot_water_temp_c - 0.5)`.
    *   Python (`evaluate_bucket_cop`) computes `BucketCopMetrics`:
        *   `est_thermal_kwh_net = round(k_th * net_delta_t_hours, 3)` (when `valid_hours > 0`, else `None`)
        *   `est_thermal_kwh_heating_only = round(k_th * heating_only_delta_t_hours, 3)` (when `valid_hours > 0`, else `None`)
        *   `est_scop = round(est_thermal_kwh_net / total_elec_kwh, 2)` when `total_elec_kwh > 0` and `est_thermal_kwh_net is not None` (preserving signed negative values on defrost-dominated buckets), else `None`.
        *   Offline `integrate_jsonl_replay()` leaves thermal and Carnot fields as `None`.

#### Refrigerant-Cycle Carnot Sanity Check (`compute_carnot_cop`)

*   Resolves `discharge_superheat_k` in Python via `resolve_discharge_superheat_k(candidates)` (reusing `_as_float()`, checking `'discharge_superheat'` then `'drive_temp_candidate'`, rejecting booleans) and in SQL via type-safe JSONB extraction:
    ```sql
    CASE
        WHEN jsonb_typeof(candidates->'discharge_superheat') = 'number'
            THEN (candidates->>'discharge_superheat')::double precision
        WHEN jsonb_typeof(candidates->'drive_temp_candidate') = 'number'
            THEN (candidates->>'drive_temp_candidate')::double precision
    END
    ```
*   Sanity-bounds `discharge_superheat_k` to `0.0 <= superheat_k <= 80.0` (`BETWEEN 0.0 AND 80.0` in SQL). R32 has high adiabatic discharge temperatures (72.4 K observed on transients; sub-zero heating reaches 60–70 K), so `80.0 K` avoids false rejections while filtering corrupt register values.
*   `compute_carnot_cop(...) -> tuple[float | None, float | None]` returns `(condensing_temp_c, cop_carnot)`:
    *   `condensing_temp_c = round(discharge_gas_temp_c - superheat_k, 2)` when `operating_state == "heating"`, both inputs are non-null, and `0.0 <= superheat_k <= 80.0`; else `None`.
    *   `cop_carnot = round((condensing_temp_c + 273.15) / (condensing_temp_c - evaporation_temp_c), 2)` when `condensing_temp_c is not None`, `evaporation_temp_c is not None`, and `(condensing_temp_c - evaporation_temp_c) >= 5.0`; else `None`.
*   `carnot_efficiency_ratio = round(est_cop_system / cop_carnot, 3)` when both are non-null and `cop_carnot > 0`; else `None`.
*   For bucketed/daily rollups, SQL computes `AVG((t_cond + 273.15) / (t_cond - evaporation_temp_c))` and `COUNT(...)` filtered by `comp_act_speed_rps > 0 AND motor_voltage_v > 0 AND NOT is_defrost AND superheat BETWEEN 0.0 AND 80.0 AND (t_cond - evaporation_temp_c) >= 5.0` (and reusing `last_defrost_ts` 3-minute exclusion in `daily_sql` where already computed), enabling exact sample-count-weighted averaging for `EnergySummary.avg_cop_carnot` (rounded to 2 decimals).

---

### 4. Read-Only HTTP/JSON API Contract (`/api/v1/*`, `GET`-Only)

All extensions are additive and nullable where data may be unavailable, preserving backward compatibility with Phase 3–3.2 clients.

| Endpoint | New / Extended Contract |
| :--- | :--- |
| **`GET /api/v1/weather`** *(new)* | Params: `preset` (default `"24h"`), `start`, `end`, `include_forecast: bool = True`, `forecast_hours: int = 48` (`1..168`), `tz`. Returns `WeatherResponse`: `start`, `end`, `tz`, `current: CurrentWeatherSnapshot \| None` (nearest hour `<= now_utc`, all 11 weather columns + `frost_risk`, `model`, `fetched_at`, `is_stale`), `history: list[WeatherHourlyItem]` (`ts <= now_utc` in `[start, end)`), `forecast: list[WeatherHourlyItem]` (`now_utc < ts <= now_utc + forecast_hours`). |
| **`GET /api/v1/live`** *(extended)* | Adds `cop: LiveCopSnapshot \| None` (`None` only when `has_data == False`; populated with `is_estimated: true` and `None` gated metrics when not actively heating) and `weather: CurrentWeatherSnapshot \| None` (populated even when `has_data == False`). All DB queries execute on one consolidated pool checkout (`fetch_live_snapshot`). |
| **`GET /api/v1/energy`** *(extended)* | Adds `est_thermal_kwh_net`, `est_thermal_kwh_heating_only`, `est_scop` (bound to `selected_model`), and `avg_cop_carnot` to both `EnergySummary` (top-level `EnergyResponse`) and each `EnergyBucket`. |
| **`GET /api/v1/energy/temperature-profile`** *(extended)* | Adds `weather_temp_c`, `weather_rh_pct`, `weather_solar_wm2` (`round(AVG(shortwave_radiation), 1)`), `outdoor_temp_source` (`"open_meteo" \| "b3_clean"`), `est_thermal_kwh_net`, `est_thermal_kwh_heating_only`, `est_scop` (bound to `selected_model`), and `avg_cop_carnot` to each `DailySignaturePoint`. Joins `weather_hourly` over `[min_day_start_utc, LEAST(daily_end_utc, now_utc))` grouped by `time_bucket('1 day', ts, tz)` and requires `COUNT(temperature_2m) >= 18` hours for `"open_meteo"` (else `"b3_clean"` with `weather_* = None`). Preserves `clean_outdoor_temp_c`. |
| **`GET /api/v1/metadata`** *(extended)* | Adds `cop_estimation: { is_estimated: true, estimated_flow_lpm, glycol_heat_cap_wh_per_l_k }` and `weather: { model, location_configured, poll_interval_s }` (`location_configured` is `True` when both coordinates are configured). |

*   **Deterministic timestamps & staleness:** All weather SQL queries accept `now_utc` from `app.state.now_fn()` instead of PostgreSQL `now()`. `is_stale` on `CurrentWeatherSnapshot` is `True` when `(now_utc - fetched_at).total_seconds() > weather_cfg.stale_threshold_s` OR `(now_utc - ts).total_seconds() > weather_cfg.stale_threshold_s` (default `10800 s` = 3 h).
*   **Single pool checkout:** `/api/v1/live` (`fetch_live_snapshot`), `/api/v1/weather`, `/api/v1/energy`, and `/api/v1/energy/temperature-profile` each execute all of their DB queries on a single pool checkout.

---

## Alternatives Considered

### Alternative A: Run Open-Meteo Ingestion Inside `poller` or `api`

*   **Pros**: One fewer service entry in `docker-compose.yml` and one fewer container process.
*   **Cons**: Running ingestion inside `api` violates `default_transaction_read_only=on` on the web-facing database pool. Running it inside `poller` couples local RS485/EW11 Modbus polling to outbound internet/DNS latency and requires restarting the live `poller` container (`RestartCount > 0`).
*   **Reason for Rejection**: Isolating WAN/DNS weather polling from local RS485 telemetry, keeping `api` read-only, and avoiding any `poller` restart outweigh running one additional Python process reusing the existing Docker image.

### Alternative B: Make `weather_hourly` a TimescaleDB Hypertable (or Modify `001_initial_schema.sql`)

*   **Pros**: Uniform hypertable abstraction across all time-series tables.
*   **Cons**: Editing `001_initial_schema.sql` breaks the recorded SHA-256 checksum in `schema_migrations`. Hypertable chunk management adds chunk-metadata overhead for ~8,760 hourly rows/year (~1 MB/year) and offers no meaningful query-speed advantage over a plain B-tree primary key on `ts`.
*   **Reason for Rejection**: An additive `002_weather_hourly.sql` migration creating a standard PostgreSQL table preserves `001` checksum integrity and keeps `ON CONFLICT (ts) DO UPDATE` upserts simple across past and forecast timestamps.

### Alternative C: Add Flow & Glycol Columns to `power_calibration` (or a Separate `ThermalConfig`)

*   **Pros**: Centralizes electrical and thermal estimation constants in one DB table (or separates thermal env vars from `SPRSUN_API_*`).
*   **Cons**: Altering `power_calibration` requires updating `PowerCalibration`, `_fetch_active_calibration()`, and existing Phase 2–3 fixtures before Phase 4's interactive calibration UI exists; adding a 2-field `ThermalConfig` adds a throwaway settings class that Phase 4 will supersede with DB-backed calibration.
*   **Reason for Rejection**: Placing `estimated_flow_lpm` and `glycol_heat_cap_wh_per_l_k` on `ApiConfig` / `.env` and passing them as primitive `float` parameters into `storage/` keeps `power_calibration` untouched and maintains zero `storage/` -> `api/` coupling until Phase 4.

### Alternative D: Add Pre-Integrated Thermal Basis Columns to `telemetry_fast`

*   **Pros**: Exact trapezoidal thermal integration and fewer arithmetic operations in SQL `SUM(...)`.
*   **Cons**: Requires altering `telemetry_fast`, modifying `TwoTierPoller`, restarting `poller`, and backfilling existing rows.
*   **Reason for Rejection**: Query-time rectangular aggregation over existing `(outlet_temp_c - inlet_temp_c) * valid_hours` covers all historical `telemetry_fast` rows immediately, provides a close small-step approximation at 25 s sampling cadence, and requires zero `poller` changes or restarts.

---

## Non-Functional Requirements

*   **Security & Safety:** Zero Modbus write paths (`tests/test_readonly_guard.py` must pass); all `/api/v1/*` routes remain `GET`-only; `api` DB pool enforces `default_transaction_read_only=on`; `weather` container has no Modbus client or Elfin-EW11 network configuration.
*   **Performance & Latency:** `weather_hourly` holds ~8,760 rows/year (~1 MB/year). Adding thermal and Carnot aggregates to existing `telemetry_fast` scans adds zero extra table scans; `weather_hourly` daily join scans at most 400 days (~9,600 rows) via its `ts` primary key. Post-deploy `EXPLAIN ANALYZE` verification against `15000 ms` `statement_timeout` is required in the Verification Plan.
*   **Rollout & Rollback:** Deploy only `weather` and `api` via scoped `docker compose build weather api` and `docker compose up -d weather api`, leaving `timescaledb` and `poller` uninterrupted (`RestartCount == 0`). Rollback consists of stopping `weather` (`docker compose stop weather`) and redeploying the prior `api` image; `weather_hourly` is additive and does not affect prior code.

## Risks & Mitigations

*   **Constant-flow inverse fouling bias:** Because `est_thermal_kw` multiplies constant `estimated_flow_lpm` by `B2 - B1`, reduced real circulation flow (plate heat exchanger fouling or closed radiator/UFH valves) increases $\Delta T$ and inflates `est_cop_system`, `est_scop`, and `carnot_efficiency_ratio` *upward*. *Mitigation:* Always mark hydraulic COP outputs `is_estimated: true`, expose flow/glycol assumptions in `/api/v1/metadata`, and interpret upward `carnot_efficiency_ratio` drift above `~0.55` alongside `/api/v1/fouling` as a flow-drop warning rather than genuine efficiency gain.
*   **`weather` container DB credential scope:** `weather` shares `SPRSUN_DB_USER` on the internal `sprsun_net` bridge so `MigrationRunner` can execute `002_weather_hourly.sql` DDL and acquire advisory locks at startup. *Mitigation:* Accepted trust boundary for a single-host home deployment; `weather` only accepts outbound HTTPS responses parsed through strict Pydantic/type validation into parameterized `INSERT` statements (zero dynamic SQL).
*   **Open-Meteo API schema drift or multi-day WAN outages:** Upstream JSON changes (`{"error": true}`, missing keys, null trailing rows) or multi-day internet outages could disrupt syncing. *Mitigation:* `OpenMeteoClient` normalizes HTTP, JSON, and array-shape errors into `WeatherClientError`; `WeatherSyncService` backs off without crashing; every hourly sync fetches `past_days=7` to self-heal up to 7 days of missed hours automatically; `/api/v1/weather` and `/api/v1/live` flag stale weather via `is_stale`.
*   **Unverified `FC03@208` and `FC02@7` registers:** `COP_Carnot` depends on `FC03@208` (`drive_temp_candidate`, `verified: false`) and defrost gating depends on `FC02@7` (`D03`, `verified: false`). *Mitigation:* Guard `FC03@208` with `jsonb_typeof(...) = 'number'` and `0.0 <= superheat_k <= 80.0` plus `T_cond - T_evap >= 5.0 K`, returning `None` on out-of-range values; keep `verified: false` in `config/registers.yaml` until physical wall-panel confirmation.
*   **Storage growth without retention pruning:** `weather_hourly` retains all fetched hours indefinitely (~8,760 rows/year, ~1 MB/year). *Mitigation:* Acceptable footprint for multi-decade operation; retention policy is unnecessary in Phase 3.3.

## Future Improvements

*   **Phase 3.4 UI Integration:** Consume `/api/v1/weather`, `live.cop`, `live.weather`, `energy.est_scop`, and `temperature-profile` weather/COP fields for SVG heat-pump flow visualization, frost-risk badges, and forecast cards.
*   **Phase 4 DB-Backed Thermal Calibration:** Move flow-rate and glycol-concentration tuning into `power_calibration` alongside physical flowmeter or ultrasonic clamp-on verification.

---

## Detailed Implementation Plan

### Target Files to Create/Modify

#### 1. `pyproject.toml` & `uv.lock` (Modify)

*   **Type / Scope**: Dependency configuration.
*   **Proposed Changes**: Promote `httpx>=0.28` from `[dependency-groups] dev` to `[project] dependencies` so the production Docker runtime (`uv sync --frozen --no-dev`) includes `httpx` for `sprsun weather`. Regenerate `uv.lock` via `uv lock`.

#### 2. `src/sprsun_monitor/storage/migrations/002_weather_hourly.sql` (Create)

*   **Type / Scope**: Additive PostgreSQL DDL migration.
*   **Proposed Changes**: Create the standard PostgreSQL (non-hypertable) `weather_hourly` table (`ts TIMESTAMPTZ PRIMARY KEY`, 11 weather/radiation/pressure columns—omitting `global_tilted_irradiance`—`model TEXT NOT NULL`, `fetched_at TIMESTAMPTZ NOT NULL DEFAULT now()`). Leave `001_initial_schema.sql` untouched.

#### 3. `src/sprsun_monitor/config.py` (Modify)

*   **Type / Scope**: Application configuration (`pydantic-settings`).
*   **Proposed Changes**:
    *   Extract shared `_empty_path_to_none` helper reused by `PollerConfig` and `WeatherConfig`.
    *   Add `WeatherConfig(BaseSettings)` (`env_prefix="SPRSUN_WEATHER_"`) with `latitude=51.27`, `longitude=16.72`, `model="icon_seamless"`, `poll_interval_s=3600` (`ge=300, le=86400`), `past_days=7` (`ge=0, le=92`), `forecast_days=3` (`ge=1, le=7`), `request_timeout_s=15.0`, `stale_threshold_s=10800.0`, `heartbeat_path=None`, and a model validator enforcing `stale_threshold_s >= poll_interval_s`.
    *   Extend `ApiConfig` with `estimated_flow_lpm: float = 16.5` (`gt=0.0, le=200.0`) and `glycol_heat_cap_wh_per_l_k: float = 1.07` (`gt=0.5, le=1.5`).

#### 4. `src/sprsun_monitor/energy/cop.py` (Create) & `src/sprsun_monitor/energy/__init__.py` (Modify)

*   **Type / Scope**: Side-effect-free thermal and COP calculation module (no DB, HTTP, or FastAPI imports).
*   **Proposed Changes**:
    *   Define `FrostRiskLevel = Literal["none", "low", "moderate", "high"]`.
    *   Define `LiveCopSnapshot(BaseModel)`: `is_estimated: Literal[True] = True`, `estimated_flow_lpm: float`, `glycol_heat_cap_wh_per_l_k: float`, `est_thermal_kw: float | None = None`, `est_cop_system: float | None = None`, `est_cop_comp: float | None = None`, `condensing_temp_c: float | None = None`, `cop_carnot: float | None = None`, `carnot_efficiency_ratio: float | None = None`.
    *   Define `BucketCopMetrics(BaseModel)`: `est_thermal_kwh_net: float | None = None`, `est_thermal_kwh_heating_only: float | None = None`, `est_scop: float | None = None`, `avg_cop_carnot: float | None = None`.
    *   Implement:
        *   `classify_frost_risk(temperature_2m: float | None, relative_humidity_2m: float | None, dew_point_2m: float | None) -> FrostRiskLevel` (explicit `None` guards).
        *   `thermal_kw_per_k(flow_lpm: float, glycol_heat_cap_wh_per_l_k: float) -> float`.
        *   `resolve_discharge_superheat_k(candidates: Mapping[str, object]) -> float | None` (reusing `_as_float()`, checking `'discharge_superheat'` then `'drive_temp_candidate'`, rejecting booleans).
        *   `compute_carnot_cop(operating_state: OperatingState, discharge_gas_temp_c: float | None, discharge_superheat_k: float | None, evaporation_temp_c: float | None) -> tuple[float | None, float | None]` (enforcing `0.0 <= superheat_k <= 80.0` and `T_cond - T_evap >= 5.0`).
        *   `evaluate_live_cop(sample: PowerSample, *, operating_state: OperatingState, inlet_temp_c: float | None, outlet_temp_c: float | None, hot_water_temp_c: float | None, discharge_gas_temp_c: float | None, evaporation_temp_c: float | None, candidates: Mapping[str, object], total_w: float, comp_w: float, flow_lpm: float, glycol_heat_cap_wh_per_l_k: float) -> LiveCopSnapshot` (gating via `is_compressor_active(sample)` and `B2 >= B8 - 0.5`).
        *   `evaluate_bucket_cop(*, valid_hours: float, net_delta_t_hours: float, heating_only_delta_t_hours: float, total_elec_kwh: float, avg_cop_carnot: float | None, flow_lpm: float, glycol_heat_cap_wh_per_l_k: float) -> BucketCopMetrics` (preserving signed negative `est_scop` when `total_elec_kwh > 0`).
    *   Re-export public symbols from `src/sprsun_monitor/energy/__init__.py`.

#### 5. `src/sprsun_monitor/energy/models.py` (Modify)

*   **Type / Scope**: Shared energy domain models.
*   **Proposed Changes**: Add optional default-`None` fields `est_thermal_kwh_net`, `est_thermal_kwh_heating_only`, `est_scop`, and `avg_cop_carnot` to `EnergyBucket` and `EnergySummary` (offline `integrate_jsonl_replay()` leaves them `None`).

#### 6. `src/sprsun_monitor/storage/models.py` (Modify)

*   **Type / Scope**: Storage row and query result contracts.
*   **Proposed Changes**:
    *   Add `WeatherHourlyRow(BaseModel)` (`ts: datetime`, 11 nullable weather columns matching `002_weather_hourly.sql`, `model: str`, `fetched_at: datetime | None = None`).
    *   Add `WeatherQueryResult(BaseModel)` (`current: WeatherHourlyRow | None = None`, `history: list[WeatherHourlyRow] = Field(default_factory=list)`, `forecast: list[WeatherHourlyRow] = Field(default_factory=list)`).
    *   Add `LiveSnapshotData(BaseModel)` (or dataclass) returning `(calibration, latest_telemetry, dhw_trend_samples, latest_diagnostic, current_weather)` from one consolidated checkout.
    *   Extend `DailySignaturePoint` with `weather_temp_c: float | None = None`, `weather_rh_pct: float | None = None`, `weather_solar_wm2: float | None = None`, `outdoor_temp_source: Literal["open_meteo", "b3_clean"] = "b3_clean"`, `est_thermal_kwh_net: float | None = None`, `est_thermal_kwh_heating_only: float | None = None`, `est_scop: float | None = None`, and `avg_cop_carnot: float | None = None`.

#### 7. `src/sprsun_monitor/storage/repository.py` (Modify)

*   **Type / Scope**: Read-write storage repository and shared `_query_energy_on_conn` helper.
*   **Proposed Changes**:
    *   Move `_is_defrost_sql_expr(d03_bit: int) -> str` from `read_repository.py` into `repository.py` to prevent circular imports.
    *   Define `_ENERGY_THERMAL_CARNOT_COLUMNS` (4 aggregate expressions: `net_delta_t_hours` gated on `comp_act_speed_rps > 0 AND pump_output_pct > 0`, `heating_only_delta_t_hours` gated on `comp_act_speed_rps > 0 AND motor_voltage_v > 0 AND NOT is_defrost AND B2 > B1 AND (B8 IS NULL OR B2 >= B8 - 0.5)`, `avg_cop_carnot` and `carnot_sample_count` with `jsonb_typeof` numeric guard and `0.0..80.0 K` superheat bounds). **Do NOT alter `_BASIS_AND_COUNT_COLUMNS`** because `query_telemetry_bucketed()` relies on its positional tuple indices.
    *   Add `upsert_weather_hourly(rows: Sequence[WeatherHourlyRow]) -> int` (`ON CONFLICT (ts) DO UPDATE`) on `StorageRepository`.
    *   Extend `_query_energy_on_conn` and `StorageRepository.query_energy` with backward-compatible defaults `flow_lpm: float = 16.5` and `glycol_heat_cap_wh_per_l_k: float = 1.07`; append `_ENERGY_THERMAL_CARNOT_COLUMNS` after `_BASIS_AGG_COLUMNS` and populate `EnergyBucket` / `EnergySummary` via `evaluate_bucket_cop()` using `selected_model` electrical kWh and `carnot_sample_count`-weighted `avg_cop_carnot`.

#### 8. `src/sprsun_monitor/storage/read_repository.py` (Modify)

*   **Type / Scope**: Pooled read-only repository for FastAPI.
*   **Proposed Changes**:
    *   Import `_is_defrost_sql_expr` and `_ENERGY_THERMAL_CARNOT_COLUMNS` from `repository.py`.
    *   Add `fetch_current_weather(now_utc: datetime) -> WeatherHourlyRow | None` and `query_weather(start: datetime, end: datetime, *, now_utc: datetime, include_forecast: bool = True, forecast_hours: int = 48) -> WeatherQueryResult`, catching `psycopg.errors.UndefinedTable` directly inside `_op(conn)` callbacks to return `None` / empty lists when `weather_hourly` does not exist.
    *   Add `fetch_live_snapshot(now_utc: datetime) -> LiveSnapshotData` executing calibration, latest telemetry, DHW trend samples, latest diagnostic, and `weather_hourly` lookup (with `UndefinedTable` catch) on one pool checkout.
    *   Forward `flow_lpm: float = 16.5` and `glycol_heat_cap_wh_per_l_k: float = 1.07` in `query_energy()`.
    *   Extend `query_energy_temperature_profile()` with `flow_lpm: float = 16.5`, `glycol_heat_cap_wh_per_l_k: float = 1.07`, and `now_utc: datetime | None = None`: aggregate thermal/Carnot metrics in `daily_sql` (reusing `last_defrost_ts` 3-minute exclusion for `avg_cop_carnot`), query `weather_hourly` on the same checkout over `[min_day_start_utc, LEAST(daily_end_utc, now_utc))` grouped by `time_bucket('1 day', ts, tz)` with `UndefinedTable` catch, and populate `weather_temp_c = round(AVG(temperature_2m), 2)`, `weather_rh_pct = round(AVG(relative_humidity_2m), 1)`, `weather_solar_wm2 = round(AVG(shortwave_radiation), 1)`, and `outdoor_temp_source = "open_meteo"` only when `COUNT(temperature_2m) >= 18` (else `"b3_clean"`).

#### 9. `src/sprsun_monitor/weather/{__init__.py,client.py,service.py}` (Create)

*   **Type / Scope**: Open-Meteo HTTP client and continuous ingestion worker.
*   **Proposed Changes**:
    *   `client.py`: `WeatherClientError` and `OpenMeteoClient` accepting `WeatherConfig`, optional injected `httpx.Client` / `httpx.BaseTransport`, and `sleep_fn`; implements context manager / `close()` and `fetch_hourly(past_days=..., forecast_days=...)`; queries `/v1/forecast` (`timezone=UTC`, `models`, 11 `hourly` fields), parses UTC timestamps, validates array lengths, skips all-null rows, retries transient errors (`TransportError`, `TimeoutException`, `429`, `5xx`) with bounded backoff (`1 s`, `3 s`), and raises `WeatherClientError` on `4xx`, `{"error": true}`, or malformed JSON.
    *   `service.py`: `WeatherSyncService` running `repo.migrate()` at startup (retrying on `StorageUnavailableError` in continuous mode), syncing `past_days=cfg.past_days` (`7`) + `forecast_days=cfg.forecast_days` (`3`), upserting rows, updating `heartbeat_path` on success, and running `sync_once()` / `run_forever()` reusing shared heartbeat and `SIGTERM`/`SIGINT` loop-exit helpers with capped retry sleep (`min(300, poll_interval_s)`) on errors.

#### 10. `src/sprsun_monitor/api/{schemas.py,metadata.py,routes.py,app.py}` (Modify)

*   **Type / Scope**: Read-only FastAPI schemas, metadata builder, routes, and app factory.
*   **Proposed Changes**:
    *   `schemas.py`: Import `LiveCopSnapshot` from `sprsun_monitor.energy.cop`; add `WeatherHourlyItem(BaseModel)` (ts + 11 weather columns + `frost_risk`, `model`, `fetched_at`), `CurrentWeatherSnapshot(WeatherHourlyItem)` (+ `is_stale: bool`), `WeatherResponse`, `CopEstimationMetadata`, `WeatherMetadata` (`model`, `location_configured`, `poll_interval_s`); add nullable `cop` and `weather` fields to `LiveResponse`; add `cop_estimation` and `weather` to `MetadataResponse`.
    *   `metadata.py`: Populate `cop_estimation` and `weather` in `build_metadata_response(reg_map, api_cfg, *, fast_interval_s=25.0, weather_cfg=None)`.
    *   `routes.py`: Add `GET /api/v1/weather`; update `get_live()` to use `fetch_live_snapshot(now_utc)` (populating `weather` even when `has_data=False`, and `cop` via `evaluate_live_cop` using `selected_model` when `has_data=True`); pass `api_cfg.estimated_flow_lpm`, `api_cfg.glycol_heat_cap_wh_per_l_k`, and `now_utc` in `get_energy()` and `get_energy_temperature_profile()`; keep every route `GET`-only.
    *   `app.py`: Accept optional `weather_cfg: WeatherConfig | None = None` in `create_app()` and attach it to `app.state.weather_cfg`.

#### 11. `src/sprsun_monitor/cli/app.py` (Modify)

*   **Type / Scope**: Typer CLI entrypoint.
*   **Proposed Changes**: Add `sprsun weather` command with `--once`, `--db-url`, `--poll-interval`, `--past-days`, `--forecast-days`, and `--model` flags; exit with `raise typer.Exit(code=1)` if `--once` fails (matching `sprsun poll --once`).

#### 12. `docker-compose.yml` & `.env.example` (Modify)

*   **Type / Scope**: Container orchestration and environment template.
*   **Proposed Changes**:
    *   Add `weather` service to `docker-compose.yml`: `build: .`, `command: ["weather"]`, `restart: unless-stopped`, `depends_on: timescaledb (condition: service_healthy)`, `env_file: [.env]`, `environment` (`SPRSUN_DB_URL: ""`, `SPRSUN_DB_HOST: timescaledb`, `SPRSUN_DB_PORT: "5432"`, `SPRSUN_WEATHER_HEARTBEAT_PATH: /tmp/weather.healthy`, `TZ: UTC`), Python heartbeat healthcheck (`interval: 60s`, `timeout: 5s`, `retries: 3`, `start_period: 60s`), `networks: [sprsun_net]`. Leave `timescaledb` and `poller` definitions untouched.
    *   Add documented `SPRSUN_WEATHER_*` (excluding removed solar-tilt / backfill keys), `SPRSUN_API_ESTIMATED_FLOW_LPM`, and `SPRSUN_API_GLYCOL_HEAT_CAP_WH_PER_L_K` defaults to `.env.example`.

#### 13. Offline & Integration Test Suites (Create / Modify)

*   **`tests/test_cop_and_frost.py` (Create):** Unit tests for `classify_frost_risk` thresholds and `None` guards, `evaluate_live_cop` gating (heating, defrost, standby, shutdown, DHW bleed `B2 < B8 - 0.5`, `motor_voltage_v == 0` guard, zero-power), `compute_carnot_cop` (`< 5 K` lift guard, `0..80 K` superheat bounds, `discharge_superheat` vs. `drive_temp_candidate`), and `evaluate_bucket_cop` (signed defrost subtraction vs. heating-only, signed negative `est_scop`).
*   **`tests/test_weather_service.py` (Create):** Hermetic `httpx.MockTransport` tests for Open-Meteo query params (`past_days=7&forecast_days=3`), UTC parsing, skipping all-null rows, bounded retry on `429`/`503`/timeout, fail-fast `WeatherClientError` on `400` and `{"error": true}`, heartbeat creation, and `WeatherConfig` `stale_threshold_s >= poll_interval_s` validation.
*   **`tests/test_storage_offline.py` (Modify):** Migration `002` discovery & `001` checksum immutability, `upsert_weather_hourly`, missing `weather_hourly` fallback returning `None` / empty lists when `UndefinedTable` is raised, and updated SQL row tuple stubs for thermal/Carnot columns.
*   **`tests/test_api.py` (Modify):** Update `FakeReadRepository` (`fetch_live_snapshot`, `fetch_current_weather`, `query_weather`, new kwargs) and pass `WeatherConfig(_env_file=None)` in test fixtures; add offline tests for `GET /api/v1/weather`, extended `GET /api/v1/live` (`cop` + `weather`, including `has_data=False`), `/api/v1/energy`, `/api/v1/energy/temperature-profile` (`weather_*`, `>= 18 h` threshold, `"b3_clean"` fallback), `/api/v1/metadata`, HTTP `200` with `null`/empty weather fields when `weather_hourly` is absent, and `GET`-only route guard.
*   **`tests/test_timescaledb_integration.py` (Modify):** Opt-in `@pytest.mark.integration` test against isolated `sprsun_test` covering `001` + `002` migration, idempotent `weather_hourly` upsert overwrite, `query_weather`, `query_energy` net (excluding standby DHW bleed) vs. heating-only thermal kWh + `avg_cop_carnot`, and `query_energy_temperature_profile` `weather_hourly` join (`>= 18 h` vs. `"b3_clean"` fallback).

#### 14. `docs/STATUS.md` (Modify)

*   **Type / Scope**: Engineering journal.
*   **Proposed Changes**: Prepend a concise Phase 3.3 completion and live-verification entry to Section 5 after deployment.

---

### Verification Plan

*   **Static Analysis & Linting:** `uv run ruff check src tests` must exit `0` with `0` lint errors.
*   **Offline Unit & Safety Tests:** `uv run pytest -v` (offline unit and API tests; excludes `@pytest.mark.integration` via `pyproject.toml` `addopts`) must pass `tests/test_readonly_guard.py`, `GET`-only API route guard, `test_cop_and_frost.py`, `test_weather_service.py`, `test_storage_offline.py`, and `test_api.py`.
*   **Wheel Packaging Check:** `uv build --wheel` must package `002_weather_hourly.sql` and `sprsun_monitor/weather/`.
*   **Isolated Database Integration Tests:** Run `$env:SPRSUN_TEST_DB_URL="postgresql://sprsun:<password>@127.0.0.1:5432/sprsun_test"; uv run pytest -v -m integration` against `sprsun_test` (guarded against targeting live `sprsun`).
*   **Scoped Live Deployment & Query-Latency Verification:**
    *   Deploy only `weather` and `api` via `docker compose build weather api; if ($?) { docker compose up -d weather api }`.
    *   Confirm `sprsun-dashboard-poller-1` remains uninterrupted (`RestartCount == 0`) and all 4 containers (`timescaledb`, `poller`, `weather`, `api`) report `healthy`.
    *   Run read-only `EXPLAIN ANALYZE` on the extended `query_energy` and `query_energy_temperature_profile` SQL queries to verify runtime stays below `api`'s `15000 ms` `statement_timeout`.
    *   Verify HTTP `200` on `/health`, `/api/v1/weather`, `/api/v1/live`, `/api/v1/energy?preset=24h`, `/api/v1/energy/temperature-profile?preset=24h`, and `/api/v1/metadata`.

---

*Drafted with EGM*
