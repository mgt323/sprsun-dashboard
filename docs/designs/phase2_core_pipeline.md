# Phase 2: Core Pipeline — Read-Only Poller, TimescaleDB Storage & Energy Integration

*   **Author:** mgt323
*   **Status:** Proposed
*   **Date:** 2026-12-26

--------------------------------------------------------------------------------

## Overview

Phase 1 delivered a strictly read-only Modbus TCP toolkit (`sprsun_monitor`) verified live against a **Sprsun Select CGK-025V3L** heat pump (3-phase, R32, Carel controller, firmware 2325) through an **Elfin-EW11** RS485-to-Wi-Fi gateway. Phase 1 supports point-in-time reads, address discovery, live diffs, and offline JSONL replay, but it does not run continuously, store historical time-series data, or track electrical energy consumption.

Phase 2 builds a continuous, strictly read-only data collection and storage pipeline on top of the existing `sprsun_monitor` packages (`modbus/`, `registers/`, `recording/`, `discovery/`). It introduces a two-tier polling daemon, a TimescaleDB hypertable schema with raw bitmask capture and pre-integrated energy basis columns, a retroactively calibratable virtual power model with gap-capped trapezoidal kWh integration, and a Docker Compose stack portable across Windows development hosts and Linux x86-64 servers. It also adds CLI commands (`sprsun poll`, `sprsun db migrate`, `sprsun db status`, and `sprsun energy`) to operate the pipeline and query energy statistics before Grafana is introduced in Phase 3.

## The Problem

Currently, monitoring the heat pump relies on one-shot CLI commands (`sprsun read`, `sprsun diff`, `sprsun record`). That creates four operational gaps:

1.  **No continuous operating history:** Short cycling, defrost events, hot-water (DHW) transitions, outdoor temperature curves, and Elfin-EW11 Wi-Fi latency spikes cannot be observed over days or seasons without unattended polling and durable time-series storage.
2.  **Unmapped controller relays cannot be correlated:** Several `FC02` discrete inputs and digital outputs—including the 3-way valve, 4-way valve, defrost status, Carel digital output `D08` (terminal pump), and Carel digital output `D09` (backup electric heater)—remain unverified because they did not toggle during short Phase 1 sessions. Without continuously capturing the raw `FC02 0..14` and `178..186` bitmasks alongside decoded temperatures and pressures, correlating those bits against real operating events remains manual.
3.  **No electrical energy tracking without a physical sub-meter:** The Carel Power+ inverter drive reports brushless DC (BLDC) motor output power (`FC03@333`, `0.1 kW` steps), motor voltage (`FC03@334`), and motor current (`FC03@335`, with a ~0.2 A idle offset), but it does not expose a mains kWh counter or auxiliary loads (DC fan, electronically commutated motor [ECM] circulation pump, crankcase heater, chassis heater, standby electronics). Integrating raw samples also fails during Wi-Fi or host outages unless integration gaps are bounded, and embedding calibration constants into historical rows forces data rewrites whenever constants are tuned against a clamp meter or utility bill.
4.  **Controller clock and static config drift:** Live testing showed `FC03 182..187` stays frozen at `26-12-26 16:53` across more than an hour, meaning it is not an advancing real-time clock (RTC) and must not be polled on the fast path or trusted for timestamps. Meanwhile, manual setpoint or parameter changes on the physical wall panel (`FC03 0..50`, `FC01 0..59`) go unnoticed unless the slow tier snapshots configuration spaces and records changes.

## Goals

*   **Preserve the zero-write safety guarantee:** All Phase 2 code under `src/` must use `ReadOnlyModbusClient` / `ReadOnlyTransport` (`FC01`–`FC04` only) and pass the AST guard in `tests/test_readonly_guard.py`.
*   **Unify register and block definitions in `config/registers.yaml`:** Treat `config/registers.yaml` as the single source of truth for both decoded registers and explicit raw-capture blocks across the `fast` and `slow` tiers; promote `outdoor_temp` (`190`), `hot_water_temp` (`195`), and `drive_temp_candidate` (`208`) to `fast`; downgrade `FC03 182..187` to `verified: false` and `poll_tier: slow` (documented as a frozen timestamp buffer, excluded from config-change hashing) with host UTC timestamps strictly authoritative.
*   **Run a two-tier read-only poller with link diagnostics:**
    *   Fast tier (default `25.0 s`, configurable): read active telemetry (`FC03 188..217`, `309`, `333..335` and `FC02 0..14`, `178..186`), persist decoded verified telemetry, candidate values, raw `FC02` integer bitmasks, and per-cycle link health (`poll_latency_ms`, `recovered_retries`, `error_count`).
    *   Slow tier (startup + configurable interval, default `900 s` / 15 min): snapshot `FC03 0..50`, `325..329`, and `FC01 0..59`, persisting snapshots only on startup, value change, or periodic audit (`86400 s`) to detect manual panel adjustments without bloating storage.
*   **Provide portable TimescaleDB storage via Docker Compose:** Ship a `docker-compose.yml` running `timescaledb` and `poller` on a shared `sprsun_net` bridge network for Windows development hosts and Linux x86-64 servers, ready for Phase 3 (Grafana/API) and Phase 4 (analytics) services. Keep `001_initial_schema.sql` strictly transactional, persist `telemetry_fast` as a TimescaleDB hypertable with pre-integrated interval basis columns (so Phase 3 can add Continuous Aggregates and Grafana SQL views additively without rewriting history), and include nullable `ext_power_w` / `ext_energy_kwh` hook columns for a future physical 3-phase DIN energy meter.
*   **Compute retroactively calibratable virtual power and gap-capped kWh:**
    *   Compute per-sample trapezoidal basis integrals at ingest time with a configurable max-gap cap (default `300 s` / 5 minutes) and persist them in `telemetry_fast` so Wi-Fi or host outages never fabricate energy.
    *   Zero compressor power whenever `compressor_actual_speed_rps == 0` or `motor_voltage_v == 0` to eliminate the ~0.2 A idle sensor offset, and support selecting either direct `motor_power_kw` or smoother $\sqrt{3} \cdot U \cdot I \cdot \cos\varphi$ inverter-output estimation mapped to AC mains via inverter efficiency and active overhead.
    *   Model variable ECM circulation pump output (`pump_output_pct`) continuously (`pump_on_hours` + `pump_cubic_hours`) and DC fan power via cubic affinity law (`dc_fan2_feedback_rpm`, with documented fallbacks), plus chassis heater (`do5_chassis_heater_candidate`, defaulting `chassis_heater_w = 0.0` until physically confirmed), crankcase heater (`do6_crank_heater`), standby load, and a reserved `backup_heater_hours` basis column (`0.0` until `D09` is mapped).
    *   Evaluate `sprsun energy` totals and bucketed rollups (`raw`, `15m`, `1h`, `1d`) in one place (`energy/integrator.py`) over aggregated basis sums from `telemetry_fast` and the active row of `power_calibration`, so editing `power_calibration` via SQL updates all historical estimates immediately without rewriting `telemetry_fast`.
*   **Expose CLI operations and offline energy inspection:** Add `sprsun poll`, `sprsun db migrate`, `sprsun db status`, and `sprsun energy` (supporting both TimescaleDB queries over arbitrary UTC/local ranges and offline `--replay <file.jsonl>` inspection).
*   **Maintain fast, hermetic offline testing:** Keep default `uv run pytest -v` offline with zero Docker or live-hardware dependencies (covering YAML-driven batching, slow-loop diffing, idle zeroing, gap-capped basis integration, JSONL replay, and the AST write guard), plus opt-in `@pytest.mark.integration` tests against the Docker `timescaledb` container.

## Non-Goals

*   **No Modbus writes or remote control:** Changing setpoints, operating modes, or schedules on the Carel controller is strictly out of scope.
*   **No TimescaleDB Continuous Aggregates, Grafana dashboards, HTTP API, or alerting UI in Phase 2:** At `3,456` rows/day (`~1.26M` rows/year), direct SQL aggregation over `telemetry_fast` is expected to execute in tens of milliseconds on a local PostgreSQL/TimescaleDB instance. Continuous Aggregates (`15m`/`1h`/`1d`), autocommit CAGG migrations, and Grafana SQL power/energy views are deferred to Phase 3, where they can be added additively on top of `telemetry_fast`'s basis columns.
*   **No CLI CRUD for `power_calibration`:** Calibration constants live in `power_calibration` (seeded by migration) and are edited via SQL or updated seed values rather than adding a `sprsun calibration --set` CLI surface.
*   **No AI diagnostics, Coefficient of Performance (COP) modeling, or thermal output estimation:** Thermal kW and COP require reliable water flow-rate measurement or calibration and belong to Phase 4.
*   **No physical DIN energy meter driver:** Phase 2 only reserves nullable `ext_power_w` and `ext_energy_kwh` columns on `telemetry_fast`; reading a separate SDM630/Shelly meter and integrating meter rollover deltas are out of scope.
*   **No high-availability clustering or multi-unit fleet management:** The pipeline targets a single heat pump with one poller instance writing monotonically.

## Resolved Design Decisions

*   **Database driver:** Synchronous `psycopg` (v3) matches the synchronous `ReadOnlyModbusClient` and half-duplex RS485 bus cadence.
*   **Schema migrations:** Built-in ordered transactional SQL migration runner (`migrations/*.sql` + `schema_migrations` table with `pg_advisory_xact_lock` and SHA-256 checksum validation).
*   **Deferred Continuous Aggregates:** `telemetry_fast` persists linear interval basis integrals so Phase 3 can add Continuous Aggregates and Grafana views without backfilling history, while Phase 2 avoids autocommit CAGG migration complexity and formula duplication by computing rollups in `energy/integrator.py` over SQL basis sums.
*   **Fan cubic basis normalization:** Normalize `dc_fan2_feedback_rpm` by a fixed `1000.0 rpm` reference at ingest so `fan_ref_rpm` (default `800.0`) remains retroactively calibratable in `power_calibration`.

## Critical User Journeys (CUJs)

### CUJ 1: Continuous 24/7 Telemetry Polling and Outage-Safe Energy Tracking

*   **Given:** The Docker Compose stack (`timescaledb` + `poller`) is running against the Elfin-EW11 gateway with `config/registers.yaml`, a `25.0 s` fast poll interval, and a `300 s` max-gap cap.
*   **When:** The heat pump runs a heating cycle, enters standby (where `motor_current_a` reads `0.2 A` while `compressor_actual_speed_rps == 0`), and the Wi-Fi link drops for 12 minutes before recovering.
*   **Then:**
    *   Active cycles store decoded telemetry, raw `FC02 0..14` and `178..186` integer bitmasks, poll latency, retry counts, and trapezoidal basis integrals in `telemetry_fast`, plus a cycle record in `poll_diagnostics`.
    *   Standby intervals record zero compressor basis energy despite the `0.2 A` current offset.
    *   Failed polls during the 12-minute outage record `PollDiagnosticRow(ok=False)` without overwriting `prev_sample`. The first valid sample after recovery sets `gap_capped = true` and contributes `0.0` to all basis integrals and `valid_hours`, preventing fabricated kWh while reporting the coverage drop.

### CUJ 2: Retroactive Calibration Without Rewriting History

*   **Given:** Days of telemetry and pre-integrated basis columns already exist in `telemetry_fast`.
*   **When:** The user measures actual pump wattage and inverter power factor with a clamp meter and updates the active row in `power_calibration` via SQL.
*   **Then:** Running `sprsun energy --since 7d` immediately reflects the updated calibration constants across all historical intervals without backfilling or modifying `telemetry_fast` rows.

### CUJ 3: Detecting Manual Wall-Panel Configuration Changes

*   **Given:** The poller's slow loop snapshots `FC03 0..50`, `325..329`, and `FC01 0..59` at startup and every 15 minutes.
*   **When:** Nobody changes panel settings for 6 hours, and then someone raises the heating setpoint on the physical Carel panel.
*   **Then:** Unchanged 15-minute reads do not insert duplicate full snapshots (keeping storage compact), while the changed snapshot is persisted in `config_snapshots` with `reason = 'changed'` and a structured diff of modified addresses and old/new raw values.

### CUJ 4: Offline Verification and Historical Replay

*   **Given:** A developer machine without access to the Elfin-EW11 gateway (and optionally without Docker running).
*   **When:** The developer runs `uv run ruff check src tests; if ($?) { uv run pytest -v }`, executes `uv run sprsun poll --mock --once --dry-run`, and replays a JSONL dump via `sprsun energy --replay <file.jsonl>`.
*   **Then:** All offline unit tests and CLI smoke checks pass (including AST zero-write enforcement, YAML batching, FW 2325 mock polling, idle current zeroing, gap-capped integration, and JSONL replay), while TimescaleDB integration tests pass when explicitly enabled against Docker.

## Technical Plan (Architecture)

### 1. System Topology & Package Boundaries

Phase 2 extends `src/sprsun_monitor/` with three decoupled packages (`energy/`, `poller/`, and `storage/`) that reuse Phase 1's `modbus/`, `registers/`, `recording/`, and `discovery/` packages without importing `cli/`. Phase 3 (`api/`, Grafana, Continuous Aggregates) and Phase 4 (`analytics/`) will import `storage/` and `energy/` or query `telemetry_fast` directly.

```mermaid
flowchart LR
    HP["Carel Controller\n(CGK-025V3L FW 2325)"] <-->|"RS485"| EW["Elfin-EW11\n192.168.0.207:502"]
    EW -->|"FC01-FC04 Read-Only\n(ReadOnlyModbusClient)"| PL["Poller Service\n(poller/)"]
    CFG["config/registers.yaml\n(Single Source of Truth)"] --> PL
    PL -->|"Trapezoidal Basis\nIntegrals (energy/)"| ST["Storage Repository\n(storage/ + psycopg v3)"]
    ST -->|"Transactional Migrate\n& Batch INSERT"| TS[("TimescaleDB\n(PostgreSQL 17)")]
    TS -->|"Basis Sums +\npower_calibration"| EN["Energy Evaluator\n(energy/)"]
    EN --> CLI["CLI: sprsun poll / db / energy\n(cli/)"]
    CLI -.->|"Offline --replay"| EN
    TS -.->|"Phase 3-4 Additive\nCAGGs & Views"| G["Grafana / API / Analytics"]
```

All Modbus I/O passes exclusively through `ReadOnlyTransport` (`ReadOnlyModbusClient` in production, `MockFW2325Transport` in offline poller tests/smoke runs). No write symbols exist anywhere under `src/`.

### 2. Single Source of Truth in `config/registers.yaml`

Extend `RegisterMap` (keeping `schema_version: 1` backward-compatible via an optional default-empty `raw_blocks` field) with a `RawBlockDef` model:

```text
RawBlockDef:
  key: str                                   # snake_case identifier, e.g. "raw_fc02_io_0_14"
  fc: FunctionCode                           # strictly 1..4 (reuses module-level parse_fc)
  start: int                                 # 0..65535
  count: int                                 # 1..125 for FC03/04, 1..2000 for FC01/02; start + count <= 65536
  poll_tier: Literal[PollTier.FAST, PollTier.SLOW]
  purpose: str | None = None
```

Updates to `config/registers.yaml`:
*   Promote `outdoor_temp` (`FC03@190`), `hot_water_temp` (`FC03@195`), and `drive_temp_candidate` (`FC03@208`) from `poll_tier: medium` to `poll_tier: fast`, because they already lie inside the contiguous `FC03 188..217` frame at zero additional Modbus cost. `PollTier.MEDIUM` remains in `schema.py` for backward compatibility with existing Phase 1 fixtures and `sprsun read --tier medium`, while all active FW 2325 registers now use `fast` or `slow`.
*   Downgrade `rtc_year`..`rtc_weekday` (`FC03 182..187`) to `verified: false` (retaining `poll_tier: slow`), noting that FW 2325 holds these registers frozen and host UTC timestamps are authoritative. (`AGENTS.md` prohibits marking unconfirmed entries `verified: true`; downgrading a non-advancing clock register prevents downstream tools from treating it as a verified RTC.)
*   Declare `raw_blocks` directly in `config/registers.yaml`:
    *   `fast`: `raw_fc02_io_0_14` (`fc: 2, start: 0, count: 15`) and `raw_fc02_status_178_186` (`fc: 2, start: 178, count: 9`).
    *   `slow`: `raw_fc03_config_0_50` (`fc: 3, start: 0, count: 51`), `raw_fc03_fw_325_329` (`fc: 3, start: 325, count: 5`), and `raw_fc01_coils_0_59` (`fc: 1, start: 0, count: 60`).

**Unified Batch Merging & Chunking:** `poller/planner.py` builds `plan_tier_batches(reg_map, tier, max_block_size=36, max_gap=6, include_registers=True)` on top of `discovery.reader.plan_contiguous_batches` by merging `RegisterDef` spans (when `include_registers=True`) with `RawBlockDef` spans of the same `(poll_tier, fc)` before executing reads.
*   In the **fast tier** (`include_registers=True`), `FC02 0..4` and `6..11` lie inside `raw_fc02_io_0_14`, and `FC02 179..180` lie inside `raw_fc02_status_178_186`. The fast loop therefore executes **5 Modbus requests per cycle**:
    1.  `FC02 0..14` (15 bits — decodes mapped DI/DO registers and captures `raw_fc02_0_14_mask`)
    2.  `FC02 178..186` (9 bits — decodes `179..180` and captures `raw_fc02_178_186_mask`)
    3.  `FC03 188..217` (30 registers — all verified probes/actuators/BLDC plus candidates `207`, `208`, `217`; `max_gap=6` bridges unmapped `209..210` and `212..216`)
    4.  `FC03 309` (1 register — candidate `309`)
    5.  `FC03 333..335` (3 registers — `motor_power_kw`, `motor_voltage_v`, `motor_current_a`)
*   At `delay_ms=200` and the `~75 ms` median RTT observed across 41 frames in `dumps/full_fc3_probe.jsonl`, a fast cycle finishes in ~1.2–1.5 s.
*   In the **slow tier** (`include_registers=False`), `run_slow_cycle()` plans and executes slow `raw_blocks` only (`FC03 0..50`, `325..329`, `FC01 0..59`), applying `max_block_size=36` uniformly across all FCs: `FC03 0..50` splits into `0..35` and `36..50`; `FC01 0..59` splits into `0..35` and `36..59`; `FC03 325..329` reads in 1 request. `poller/planner.py` reassembles split `RawBlockDef` chunks into full contiguous block arrays before passing them to `SlowSnapshotTracker`. Frozen `FC03 182..187` (`rtc_*` `RegisterDef`, not a `RawBlockDef`) is neither polled on the slow loop nor hashed by `SlowSnapshotTracker`.

### 3. Two-Tier Poller Lifecycle, Diagnostics & Resilience (`poller/`)

`TwoTierPoller` runs a single-threaded monotonic loop (respecting the Elfin-EW11 single half-duplex RS485 bus) configured via `ConnectionConfig` (`timeout_ms=2500`, `delay_ms=200`, `retries=1`) and `PollerConfig` (`SPRSUN_POLL_*`):
*   `fast_interval_s`: `25.0` (seconds)
*   `slow_interval_s`: `900.0` (15 minutes)
*   `slow_audit_interval_s`: `86400.0` (24 hours; persists one unchanged audit snapshot per day)
*   `max_gap_s`: `300.0` (5 minutes; strict cap for trapezoidal integration)
*   `backoff_ms`: `300` (retry backoff shared with `discovery.reader.read_with_retry`)
*   `require_all_fast_batches`: `True` (reject telemetry row if any fast batch fails so missing `FC02` bits are never coerced to `False`)
*   `buffer_max_cycles`: `120` (~50 minutes of bounded in-memory buffering during transient DB outages)
*   `heartbeat_path`: `None` by default (set to `/tmp/poller.healthy` via Docker environment; parent directory created if configured; skipped in `--dry-run`)

**Startup (runs once before the loop):**
1.  Run pending SQL migrations via `StorageSink.migrate()` (if a sink is attached). Retry transient `StorageUnavailableError` with bounded exponential backoff (`2 s -> 30 s` cap) while failing fast on fatal `MigrationChecksumError`.
2.  Seed `BasisIntegrator` from `StorageSink.fetch_latest_power_sample()` (which reconstructs `do4_pump_candidate` from bit 8 and `do5_chassis_heater_candidate` from bit 9 of `raw_fc02_0_14_mask`) so restarts shorter than `max_gap_s` preserve energy continuity.
3.  Seed `last_emitted_ts` from `StorageSink.fetch_latest_timestamp()` (`max(MAX(telemetry_fast.ts), MAX(poll_diagnostics.ts))`) so cross-restart backward NTP clock steps cannot collide with persisted primary keys.
4.  Seed `SlowSnapshotTracker` (`ts`, `fingerprint`, `blocks`) from `StorageSink.fetch_latest_config_snapshot()` so the 24-hour audit cadence and diff baseline survive restarts.
5.  Execute one initial slow cycle and flush (emitting `reason='startup'` when no DB baseline existed, `reason='changed'` with `diff` if settings changed while offline, or skipping insert if unchanged).

**Per-iteration loop:**
1.  **Monotonic UTC timestamp:** Capture `now = now_fn()` (`datetime.now(UTC)`). If a backward NTP wall-clock step causes `now <= last_emitted_ts`, clamp `ts = last_emitted_ts + timedelta(milliseconds=1)` and log a warning to prevent `telemetry_fast.ts` or `poll_diagnostics (ts, tier)` primary-key collisions.
2.  **Fast cycle:** Execute the 5 merged fast batches via shared `discovery.reader.read_with_retry` (which closes and reconnects the transport TCP socket on `ModbusIOException`/`OSError`/`TimeoutError` before retrying to clear half-open EW11 sockets). Always enqueue a `PollDiagnosticRow(ts, tier="fast", ok=..., poll_latency_ms=..., batches_count=..., recovered_retries=..., error_count=..., errors=...)` so outages are recorded in `poll_diagnostics` for Phase 2 diagnostics and future Phase 3 dashboards.
    *   When `require_all_fast_batches` is `True` and `error_count == 0` (or when `require_all_fast_batches` is `False` and core `FC03 188..217` + `333..335` succeed), compute `BasisIntegrals` against `prev_sample`, enqueue `TelemetryFastRow`, and advance `prev_sample`.
    *   If the fast read fails, do not overwrite `prev_sample`—a single missed cycle integrates across `dt <= max_gap_s` on the next successful cycle, while outages exceeding `max_gap_s` trigger `gap_capped = true` with zeroed basis integrals on the next valid sample.
3.  **Slow cycle (every `slow_interval_s`):** Execute slow `raw_blocks` (`FC03 0..50`, `325..329`, `FC01 0..59`) and always enqueue `PollDiagnosticRow(tier="slow", ...)`. If any slow batch fails (`error_count > 0`), skip `SlowSnapshotTracker` evaluation so partial reads never emit spurious `reason="changed"` snapshots. Otherwise compute canonical SHA-256 fingerprint and enqueue `ConfigSnapshotRow` only on `startup`, `changed` (with `diff`), or `audit`.
4.  **DB flush & resilience:** Buffer fast telemetry + diagnostic records in a cycle-bounded `deque(maxlen=buffer_max_cycles)` and keep pending `ConfigSnapshotRow` entries in a separate non-evicting queue (tiny volume, <400/year) so fast-cycle eviction during long outages never silently drops a config diff or desynchronizes `SlowSnapshotTracker`. Flush pending records in timestamp order inside one transaction (`ON CONFLICT DO NOTHING`) via `StorageSink.persist_batch(...)`. On `StorageUnavailableError` (wrapping both `psycopg.OperationalError` and `psycopg.InterfaceError` inside `storage/`, reopening the connection on reconnect), log the failure, retain pending buffers, and apply exponential reconnect backoff (`5 s -> 10 s -> 20 s -> 60 s` cap) before attempting the next flush so a stalled database never blocks Modbus polling or starves the heartbeat.
5.  **Cycle advance, heartbeat & shutdown:** Call `transport.advance_cycle()` when exposed by mock transports. Touch `heartbeat_path` if configured (creating parent directories if needed; `--dry-run` disables heartbeat by passing `heartbeat_path=None`). On `SIGTERM`/`SIGINT`, finish the active cycle, run one final flush, close Modbus and DB connections, and exit with code `0`. `run_once()` executes `startup()` (initial slow cycle) plus one fast cycle and a final `flush()` without repeating the slow cycle.

### 4. Virtual Power Model & Trapezoidal Basis Integration (`energy/`)

`energy/integrator.py` computes linear basis integrals at ingest time and stores them on every `telemetry_fast` row, while evaluating kWh from summed basis terms and `power_calibration` at query time.

Given consecutive valid samples $s_{k-1}$ at $t_{k-1}$ and $s_k$ at $t_k$, let $\Delta t = (t_k - t_{k-1})$ in seconds:
*   **Gap cap:** If $s_{k-1}$ is absent, $\Delta t \le 0$, or $\Delta t > \text{max\_gap\_s}$ (`300 s`): set `gap_capped = true`, `interval_s = max(0.0, Δt)` (or `None` on the initial row when $s_{k-1}$ is absent), and set `valid_hours = 0.0` and every basis column to `0.0`. Always advance `prev_sample = s_k` after stepping.
*   **Valid interval ($0 < \Delta t \le \text{max\_gap\_s}$):** Let $\Delta h = \Delta t / 3600.0$ and `gap_capped = false`. For any instantaneous basis term $b(s)$, persist $\frac{b(s_{k-1}) + b(s_k)}{2} \cdot \Delta h$:

| Basis Column | Instantaneous Term $b(s)$ | Units | Signal Source & Gating |
| :--- | :--- | :--- | :--- |
| `valid_hours` | `1.0` | h | Used for `standby_w` and `coverage_pct` |
| `compressor_run_hours` | `1.0` if `comp_active(s)` else `0.0` | h | `comp_active`: `compressor_actual_speed_rps` is not `None` and `> 0`, AND `motor_voltage_v` is not `None` and `> 0` |
| `motor_kwh_raw` | `motor_power_kw or 0.0` if `comp_active(s)` else `0.0` | kWh | Direct `FC03@333` (`0.1 kW` steps); zeroed at idle (`None`-coalesced to `0.0`) |
| `motor_vi_kvah` | $\sqrt{3} \cdot U \cdot (I\text{ or }0.0) / 1000$ if `comp_active(s)` else `0.0` | kVAh | Smooth `FC03@334` (`motor_voltage_v`) & `FC03@335` (`motor_current_a`); idle gating eliminates ~0.2 A offset (`None`-coalesced to `0.0`) |
| `fan_on_hours` | `1.0` if `fan_rpm > 0` or (`fan_output_pct` > 0) else `0.0` | h | Used for `fan_idle_w` |
| `fan_cubic_hours` | $(\text{fan\_rpm} / 1000.0)^3$ if `fan_rpm > 0` else `0.0` | h | Normalized to fixed `1000.0 rpm` reference; see fan RPM precedence below |
| `pump_on_hours` | `1.0` if (`pump_output_pct` > 0) or `do4_pump_candidate` else `0.0` | h | ECM pump active floor (`pump_min_w`); `do4_pump_candidate` is `FC02@8` (bit 8 of `raw_fc02_0_14_mask`) |
| `pump_cubic_hours` | $(\text{clamp}(\text{pump\_output\_pct}/100, 0, 1))^3$ | h | ECM cubic curve (`pump_var_w`); fallback `1.0` only if `pump_output_pct` is `None` and `do4_pump_candidate` is `True` |
| `chassis_heater_hours` | `1.0` if `do5_chassis_heater_candidate` else `0.0` | h | `FC02@9` (bit 9 of `raw_fc02_0_14_mask`); `chassis_heater_w` defaults to `0.0` until `D05` is physically confirmed |
| `crank_heater_hours` | `1.0` if `do6_crank_heater` else `0.0` | h | `FC02@10` (panel-verified) |
| `backup_heater_hours` | `1.0` if `do9_backup_heater` else `0.0` | h | Reserved (`0.0` while `do9_backup_heater` is `None`/unmapped until `D09` is correlated) |

**Fan RPM Precedence (`resolve_fan_rpm`):** Live captures (`dumps/active_fc3_188-216.jsonl`) show `dc_fan1_feedback_rpm` (`FC03@200`) reads `0` on CGK-025V3L while `dc_fan2_feedback_rpm` (`FC03@202`) reads `445–466 rpm` at `55.7–58.8%` (~800 rpm at 100%). Because both are `uint16` registers in the same `FC03 188..217` batch, a stopped fan reads `0` (not `None`). `resolve_fan_rpm` applies:
1.  If `dc_fan2_feedback_rpm` is not `None` and `> 0`: return `dc_fan2_feedback_rpm`.
2.  Else if `dc_fan1_feedback_rpm` is not `None` and `> 0`: return `dc_fan1_feedback_rpm`.
3.  Else if either feedback field is not `None`: return `0.0` (fan is stopped).
4.  Else (both feedback fields are `None`, e.g., partial replay) and `fan_output_pct` is not `None` and `> 0`: return `(fan_output_pct / 100.0) * 800.0` (using the observed ~800 rpm at 100% baseline).

**Query-Time Energy Formulas (`evaluate_basis_energy`, evaluated in Python over summed basis terms and `power_calibration`):**
*   $\text{comp\_kwh\_direct} = \frac{\sum \text{motor\_kwh\_raw}}{\text{inverter\_efficiency}} + \frac{\text{inverter\_active\_overhead\_w}}{1000} \cdot \sum \text{compressor\_run\_hours}$
*   $\text{comp\_kwh\_vi} = \frac{\sum \text{motor\_vi\_kvah} \cdot \text{motor\_pf}}{\text{inverter\_efficiency}} + \frac{\text{inverter\_active\_overhead\_w}}{1000} \cdot \sum \text{compressor\_run\_hours}$
*   $\text{fan\_kwh} = \frac{\text{fan\_idle\_w}}{1000} \cdot \sum \text{fan\_on\_hours} + \frac{\text{fan\_max\_w}}{1000} \cdot \left(\frac{1000.0}{\text{fan\_ref\_rpm}}\right)^3 \cdot \sum \text{fan\_cubic\_hours}$
*   $\text{pump\_kwh} = \frac{\text{pump\_min\_w}}{1000} \cdot \sum \text{pump\_on\_hours} + \frac{\text{pump\_var\_w}}{1000} \cdot \sum \text{pump\_cubic\_hours}$
*   $\text{chassis\_heater\_kwh} = \frac{\text{chassis\_heater\_w}}{1000} \cdot \sum \text{chassis\_heater\_hours}$
*   $\text{crank\_heater\_kwh} = \frac{\text{crank\_heater\_w}}{1000} \cdot \sum \text{crank\_heater\_hours}$
*   $\text{backup\_heater\_kwh} = \frac{\text{backup\_heater\_w}}{1000} \cdot \sum \text{backup\_heater\_hours}$
*   $\text{standby\_kwh} = \frac{\text{standby\_w}}{1000} \cdot \sum \text{valid\_hours}$
*   $\text{total\_kwh\_vi} = \text{comp\_kwh\_vi} + \text{fan\_kwh} + \text{pump\_kwh} + \text{chassis\_heater\_kwh} + \text{crank\_heater\_kwh} + \text{backup\_heater\_kwh} + \text{standby\_kwh}$ (and analogously `total_kwh_direct`).
*   $\text{coverage\_pct} = 0.0$ if $\text{window\_hours} \le 0$ else $\min\left(100.0, \frac{\text{valid\_hours}}{\text{window\_hours}} \cdot 100.0\right)$, where `window_hours` is `(end - start) / 3600.0` for `raw` queries and the clipped bucket duration `(min(end, bucket_end) - max(start, bucket_start)) / 3600.0` for `15m`/`1h`/`1d` buckets.

Because every energy term is a linear combination of the precomputed basis integrals scaled by query-time calibration factors (including `(1000.0 / fan_ref_rpm)^3`, which is nonlinear in `fan_ref_rpm`), updating `power_calibration` immediately updates all historical estimates without rewriting `telemetry_fast` rows.

**Calibration & Accuracy Caveats:**
*   **Inverter motor telemetry:** In `dumps/active_fc3_308-340.jsonl`, `motor_voltage_v = 136 V` and `motor_current_a = 5.9 A` yield $\sqrt{3} \cdot U \cdot I = 1.39\text{ kVA}$ alongside `motor_power_kw = 1.4 kW`, indicating `FC03@334` behaves as line-to-line RMS inverter motor voltage rather than 400 V mains. The ~0.2 A idle offset on `motor_current_a` may leave a small positive residual bias at very low load, absorbable via `motor_pf` / `inverter_active_overhead_w` during clamp-meter calibration.
*   **Bucket boundary shifts:** Assigning a `25 s` interval to its endpoint `ts` can shift at most one interval across a bucket boundary (`~2.8%` on `15 m`, `<0.7%` on `1 h` [`25 / 3600 = 0.694%`], `<0.03%` on `1 d`, and exact across multi-bucket sums).
*   **Unmapped auxiliary loads:** `D09` (backup electric heater, 3–6 kW) and `D08` (terminal pump) are documented estimation blind spots until correlated from `raw_fc02_0_14_mask` / `raw_fc02_178_186_mask`; `chassis_heater_w` defaults to `0.0` until `D05` (`FC02@9`) is physically verified to avoid ~1.92 kWh/day phantom consumption (assuming an `80 W` continuous draw).

### 5. TimescaleDB Schema & Transactional Migrations (`storage/`)

#### Migration Runner
Numbered SQL files live in `src/sprsun_monitor/storage/migrations/` (Phase 2 ships `001_initial_schema.sql`, strictly transactional). `MigrationRunner` acquires `pg_advisory_xact_lock` inside the migration transaction (released automatically on commit or rollback), creates `schema_migrations (version TEXT PRIMARY KEY, checksum TEXT NOT NULL, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())`, validates SHA-256 checksums of already-applied files (raising `MigrationChecksumError` on drift), applies pending files in sorted order inside the transaction, and records them. Phase 3 can add Continuous Aggregates and SQL views in `002_*.sql` additively on top of `telemetry_fast`.

#### Core Tables (`001_initial_schema.sql`)
1.  **`telemetry_fast`** (Hypertable on `ts`, `chunk_time_interval => INTERVAL '7 days'`):
    *   Primary key: `ts TIMESTAMPTZ PRIMARY KEY`.
    *   Verified telemetry columns (all nullable for partial-read safety):
        *   `DOUBLE PRECISION`: `inlet_temp_c` (`inlet_temp`), `outlet_temp_c` (`outlet_temp`), `outdoor_temp_c` (`outdoor_temp`), `discharge_gas_temp_c` (`discharge_gas_temp`), `suction_gas_temp_c` (`suction_gas_temp`), `hot_water_temp_c` (`hot_water_temp`), `coil_temp_c` (`coil_temp`), `evaporation_temp_c` (`evaporation_temp`), `suction_superheat_k` (`suction_superheat`), `discharge_pressure_bar` (`discharge_pressure`), `suction_pressure_bar` (`suction_pressure`), `fan_output_pct`, `pump_output_pct`, `comp_req_capacity_pct` (`compressor_required_capacity_pct`), `comp_act_capacity_pct` (`compressor_actual_capacity_pct`), `comp_act_speed_rps` (`compressor_actual_speed_rps`), `motor_power_kw`, `motor_current_a`.
        *   `INTEGER`: `dc_fan1_output_rpm`, `dc_fan1_feedback_rpm`, `dc_fan2_output_rpm`, `dc_fan2_feedback_rpm`, `motor_voltage_v`.
        *   `BOOLEAN`: `do2_fan_low_speed`, `do6_crank_heater`.
    *   Raw & unverified capture: `candidates JSONB NOT NULL DEFAULT '{}'::jsonb` (flat map of decoded `verified: false` non-bitmask `FC03`/`FC04` register keys—e.g. `unknown_eev_or_ctrl_207`, `drive_temp_candidate`, `unit_status_candidate`, `unknown_eev_or_ctrl_309`—to scalar `int | float`, avoiding duplication of `FC02` bits), `raw_fc02_0_14_mask INTEGER` (15-bit integer where bit `i` = `FC02@i`; bit 8 = `do4_pump_candidate`, bit 9 = `do5_chassis_heater_candidate`), `raw_fc02_178_186_mask INTEGER` (9-bit integer where bit `i` = `FC02@(178+i)`). No redundant `raw_bits JSONB` column.
    *   Future DIN meter hooks (nullable `DOUBLE PRECISION`): `ext_power_w`, `ext_energy_kwh`.
    *   Integration basis columns (`DOUBLE PRECISION NOT NULL DEFAULT 0.0`, except `interval_s DOUBLE PRECISION` nullable and `gap_capped BOOLEAN NOT NULL DEFAULT FALSE`): `interval_s`, `gap_capped`, `valid_hours`, `compressor_run_hours`, `motor_kwh_raw`, `motor_vi_kvah`, `fan_on_hours`, `fan_cubic_hours`, `pump_on_hours`, `pump_cubic_hours`, `chassis_heater_hours`, `crank_heater_hours`, `backup_heater_hours`.
    *   Cycle link stats: `poll_latency_ms DOUBLE PRECISION NOT NULL`, `recovered_retries INTEGER NOT NULL DEFAULT 0`, `error_count INTEGER NOT NULL DEFAULT 0`.
2.  **`poll_diagnostics`** (Hypertable on `ts`, `chunk_time_interval => INTERVAL '7 days'`):
    *   Columns: `ts TIMESTAMPTZ NOT NULL`, `tier TEXT NOT NULL CHECK (tier IN ('fast', 'slow'))`, `ok BOOLEAN NOT NULL`, `poll_latency_ms DOUBLE PRECISION NOT NULL`, `batches_count INTEGER NOT NULL`, `recovered_retries INTEGER NOT NULL DEFAULT 0`, `error_count INTEGER NOT NULL DEFAULT 0`, `errors JSONB NOT NULL DEFAULT '{}'::jsonb`.
    *   Primary key: `(ts, tier)`.
3.  **`config_snapshots`** (Standard table, indexed on `ts DESC`):
    *   Columns: `id BIGSERIAL PRIMARY KEY`, `ts TIMESTAMPTZ NOT NULL`, `fingerprint TEXT NOT NULL`, `reason TEXT NOT NULL CHECK (reason IN ('startup', 'changed', 'audit'))`, `blocks JSONB NOT NULL`, `diff JSONB NOT NULL DEFAULT '{}'::jsonb`, `poll_latency_ms DOUBLE PRECISION NOT NULL`, `recovered_retries INTEGER NOT NULL DEFAULT 0`, `UNIQUE (ts, reason)` (so `INSERT ... ON CONFLICT (ts, reason) DO NOTHING` is idempotent on retries).
4.  **`power_calibration`** (Mutable calibration table with partial unique index `uq_power_calibration_active ON power_calibration (is_active) WHERE is_active`):
    *   Metadata columns: `id SERIAL PRIMARY KEY`, `name TEXT NOT NULL UNIQUE`, `is_active BOOLEAN NOT NULL DEFAULT FALSE`, `updated_at TIMESTAMPTZ NOT NULL DEFAULT now()`, `notes TEXT`.
    *   Calibration columns (seeded with one `default` active row; edited via SQL or updated seed): `inverter_efficiency=0.95`, `motor_pf=0.92`, `inverter_active_overhead_w=25.0`, `fan_idle_w=5.0`, `fan_max_w=120.0`, `fan_ref_rpm=800.0`, `pump_min_w=15.0`, `pump_var_w=60.0`, `chassis_heater_w=0.0` (0 until `D05` is physically confirmed), `crank_heater_w=40.0`, `backup_heater_w=3000.0`, `standby_w=18.0`, `default_comp_model='vi'`.
    *   `CHECK` constraints guard `inverter_efficiency > 0 AND inverter_efficiency <= 1`, `motor_pf > 0 AND motor_pf <= 1`, `fan_ref_rpm > 0`, `default_comp_model IN ('vi', 'direct')`, and non-negative wattages.
    *   `StorageRepository.get_active_calibration()` queries `ORDER BY is_active DESC, id DESC LIMIT 1` so an accidental `is_active = FALSE` update cannot return zero rows.

#### Query-Time Energy Aggregation (`StorageRepository.query_energy`)
`query_energy(start, end, *, bucket="raw", model=None)`:
*   When `bucket == "raw"`: executes one SQL `SELECT COALESCE(SUM(basis...), 0.0), COUNT(*), COUNT(*) FILTER (WHERE gap_capped), AVG(...) FROM telemetry_fast WHERE ts >= %s AND ts < %s` (preventing SQL `NULL`s on empty ranges).
*   When `bucket in ("15m", "1h", "1d")`: executes `SELECT time_bucket(%s::interval, ts) AS bucket_start, COALESCE(SUM(basis...), 0.0), COUNT(*), COUNT(*) FILTER (WHERE gap_capped), AVG(...) FROM telemetry_fast WHERE ts >= %s AND ts < %s GROUP BY 1 ORDER BY 1`, clipping each bucket's `window_hours` to `[max(start, bucket_start), min(end, bucket_end))`. (Daily buckets align to UTC midnight under `TZ=UTC`; naive `--from`/`--to` CLI timestamps are interpreted as local system timezone and converted to UTC.)
*   **Weighted overall averages in `EnergySummary`:** For bucketed queries (`15m`/`1h`/`1d`), kWh totals are summed safely across buckets, but overall window averages (`avg_inlet_temp_c`, `avg_outlet_temp_c`, `avg_outdoor_temp_c`, `avg_hot_water_temp_c`, `avg_comp_speed_rps`, `avg_poll_latency_ms`) **must not** be an unweighted mean of bucket averages (an incomplete edge bucket would skew the result). Compute them either as a `sample_count`-weighted average across buckets or via a separate full-window aggregate query.
*   Passes the returned basis sums and active `PowerCalibration` into `energy.integrator.evaluate_basis_energy(...)` so all power/energy math lives in one Python module with zero SQL formula duplication.

### 6. Docker Compose & Deployment Portability

*   **`Dockerfile`**: Multi-stage `python:3.13-slim` image with `WORKDIR /app`, copying `pyproject.toml`, `uv.lock`, `README.md`, and `src/` before `uv sync --frozen --no-dev` (`psycopg[binary]` bundles `libpq`, requiring no system `libpq5` package in `slim`), adding `/app/.venv/bin` to `PATH` (so both `sprsun` and the virtualenv's `python` are accessible directly), running as non-root user `sprsun`, `TZ=UTC`, `ENTRYPOINT ["sprsun"]`, `CMD ["poll"]`.
*   **`docker-compose.yml`**:
    *   `timescaledb`: pinned `timescale/timescaledb:2.18.2-pg17`, `restart: unless-stopped`, `127.0.0.1:${SPRSUN_DB_PORT:-5432}:5432`, named volume `timescaledb_data`, environment mapping `POSTGRES_USER: ${SPRSUN_DB_USER:-sprsun}`, `POSTGRES_PASSWORD: ${SPRSUN_DB_PASSWORD}`, `POSTGRES_DB: ${SPRSUN_DB_NAME:-sprsun}`, and healthcheck `pg_isready -U ${SPRSUN_DB_USER:-sprsun} -d ${SPRSUN_DB_NAME:-sprsun}`.
    *   `poller`: builds `.`, `restart: unless-stopped`, `depends_on: timescaledb (condition: service_healthy)`, mounts `./config:/app/config:ro`, loads `.env` (`env_file: .env`) and explicitly overrides `SPRSUN_DB_URL: ""` (so a host `.env` URL cannot bypass container DNS), `SPRSUN_DB_HOST: timescaledb`, `SPRSUN_DB_PORT: 5432`, and `SPRSUN_POLL_HEARTBEAT_PATH: /tmp/poller.healthy` in `environment`. Healthcheck (`start_period: 60s`) runs `python -c "import os, time, sys; p='/tmp/poller.healthy'; limit=max(120.0, 4.0*float(os.getenv('SPRSUN_POLL_FAST_INTERVAL_S','25'))); sys.exit(0 if os.path.exists(p) and (time.time()-os.path.getmtime(p))<limit else 1)"` (exceeding worst-case ~95 s simultaneous fast+slow EW11 + DB outage cycle interval).
    *   Shared bridge network `sprsun_net` prepared for Phase 3 (`grafana`, `api`) and Phase 4 (`analytics`).

### 7. CLI Additions (`cli/app.py`)

Add three command groups reusing `ConnectionConfig` + new `DatabaseConfig` (`SPRSUN_DB_*`) and `PollerConfig` (`SPRSUN_POLL_*`):
*   **`sprsun poll`**: starts `TwoTierPoller`. Options: `--mock` (uses `MockFW2325Transport`), `--once`, `--dry-run` (passes `repository=None` and `heartbeat_path=None`), `--fast-interval`, `--slow-interval`, `--max-gap`, `--db-url`, plus standard connection/registers overrides.
*   **`sprsun db migrate` & `sprsun db status`**: applies pending SQL migrations or prints applied/pending migration versions and checksums (`--db-url` supported).
*   **`sprsun energy`**: queries energy and operating stats over `--since <N>m|<N>h|<N>d` or `--from` / `--to` ISO timestamps (mutually exclusive with `--since`; defaults to `--since 24h` in DB mode and the full `[min_ts, max_ts]` span in `--replay` mode when omitted), with `--bucket raw|15m|1h|1d` (non-`raw` buckets rejected with `typer.BadParameter` when combined with `--replay`), `--model vi|direct` (defaulting to active `power_calibration.default_comp_model`), `--db-url`, `--replay <file.jsonl>` (offline mode consuming `JsonlReader.frames` directly using default `PowerCalibration()`), and `--json`.

### 8. Two-Tier Testing Architecture

*   **Offline Unit Suite (default `uv run pytest -v`, zero Docker / zero live hardware):**
    *   `test_readonly_guard.py`: AST check across all `poller/`, `energy/`, `storage/`, and `discovery/` modules.
    *   `test_poller_planner.py`: validates `RawBlockDef`, tier filtering, fast-tier 5-request merging on `config/registers.yaml`, slow-tier `max_block_size=36` splitting + `reassemble_raw_blocks`, and `bits_to_mask`.
    *   `test_energy_integrator.py`: tests idle current zeroing (`rps == 0` or `motor_voltage_v == 0` with `0.2 A` offset), direct vs. VI power, fan RPM precedence (`dc_fan2` -> `dc_fan1` -> `0.0` -> `fan_output_pct` when both `None`) and `fan_ref_rpm` retroactive invariance, variable ECM pump curves, `max_gap_s` gap capping, restart continuity via `seed()`, and offline `integrate_jsonl_replay` from self-contained synthetic FW 2325 JSONL fixtures.
    *   `test_poller_service.py`: tests `TwoTierPoller` against `MockFW2325Transport` and an in-memory `StorageSink` (fast/slow scheduling, slow SHA-256 skip/diff/audit, skipping slow diff on partial error, preserving `prev_sample` on failed fast reads, monotonic NTP timestamp clamping, bounded DB outage queue + backoff + recovery flush, `advance_cycle()`, and heartbeat file creation).
    *   `test_storage_offline.py` & `test_cli.py`: verifies transactional `MigrationRunner` ordering, checksum drift detection, and `StorageRepository.query_energy` SQL routing with stub cursors, plus `sprsun poll --mock --once --dry-run` and `sprsun energy --replay` via `CliRunner`.
*   **Opt-In TimescaleDB Integration Suite (`uv run pytest -m integration -v`, skipped by default via `addopts = "-ra -m 'not integration'"` in `pyproject.toml`):**
    *   Runs against Docker `timescaledb` (`SPRSUN_TEST_DB_URL`), verifying migration idempotency, hypertable creation, `telemetry_fast` / `poll_diagnostics` / `config_snapshots` inserts, `query_energy` across `raw`/`15m`/`1h`/`1d`, retroactive SQL update to `power_calibration` immediately changing `sprsun energy` results, and full test data cleanup.

## Alternatives Considered

### Alternative A: Materializing TimescaleDB Continuous Aggregates (`15m`/`1h`/`1d`) and SQL Power/Energy Views in Phase 2

*   **Pros:** Pre-materializes bucket rollups ahead of Phase 3 Grafana dashboards and exposes SQL views directly to BI tools.
*   **Cons:** TimescaleDB forbids `LAG()`/`LEAD()` and mutable-table `JOIN`s inside Continuous Aggregates, and PostgreSQL forbids CAGG DDL inside transaction blocks—forcing a custom `-- migration: autocommit` SQL statement splitter, `CALL refresh_continuous_aggregate` orchestration for backfills, and 3x duplication of calibration formulas across SQL views, raw queries, and Python. At `3,456` rows/day (`~1.26M` rows/year), direct PostgreSQL aggregation over `telemetry_fast` is expected to execute in tens of milliseconds on a local instance.
*   **Reason for Rejection:** Deferred to Phase 3: keeping ingest-time linear basis columns on `telemetry_fast` preserves an additive upgrade path for Phase 3 Continuous Aggregates and Grafana SQL views while keeping Phase 2 transactional, single-formula, and free of autocommit migration complexity.

### Alternative B: Alembic + SQLAlchemy Core for Schema Migrations

*   **Pros:** Standard Python migration workflow with upgrade/downgrade revision graphs.
*   **Cons:** Adds SQLAlchemy and Alembic dependencies to the poller image while Alembic autogenerate cannot inspect TimescaleDB hypertables or policies.
*   **Reason for Rejection:** Rejected: a small built-in ordered transactional SQL migration runner (`migrations/*.sql` + `schema_migrations`) keeps TimescaleDB DDL first-class with minimal dependencies.

### Alternative C: Postgres `docker-entrypoint-initdb.d/*.sql` Scripts Only

*   **Pros:** Zero Python migration code and no `sprsun db migrate` subcommand.
*   **Cons:** PostgreSQL skips `/docker-entrypoint-initdb.d/` whenever `PGDATA` already exists, breaking Phase 2–4 schema upgrades on existing mini-server volumes.
*   **Reason for Rejection:** Rejected: breaks repeatable upgrades on existing deployments and complicates integration test setup.

### Alternative D: Hardcoding Fast/Slow Poll Ranges in Python Separate from `config/registers.yaml`

*   **Pros:** Avoids extending `RegisterMap` with `raw_blocks` or merging spans.
*   **Cons:** Splits register and polling topology across YAML and Python, causes duplicate reads where raw `FC02 0..14` overlaps mapped `FC02` registers, and leaves stale `poll_tier` metadata.
*   **Reason for Rejection:** Rejected: keeping both decoded registers and `raw_blocks` in `config/registers.yaml` provides one source of truth and merged 5-request fast cycles.

### Alternative E: Asynchronous `asyncio` Poller (`AsyncModbusTcpClient` + Async `psycopg`)

*   **Pros:** Overlaps Modbus I/O with DB writes in one event loop.
*   **Cons:** The Elfin-EW11 bridges a single half-duplex RS485 bus requiring serialized requests with 200 ms pacing, and Phase 1's transports (`ReadOnlyModbusClient`, `MockCarelTransport`, `ReplayTransport`, alongside Phase 2's `MockFW2325Transport`) are synchronous.
*   **Reason for Rejection:** Rejected: synchronous `psycopg` v3 matches `ReadOnlyModbusClient` and the Typer CLI without duplicating the transport layer.

## Risks & Mitigations

| Risk / Failure Mode | Impact | Mitigation |
| :--- | :--- | :--- |
| **Database outage exceeds `buffer_max_cycles` (`120` cycles / ~50 min)** | Oldest buffered fast telemetry/diagnostic cycles are evicted from the cycle-bounded deque; the missing window is reflected in lower `coverage_pct`. | Pending `ConfigSnapshotRow` entries live in a separate non-evicting queue so config diffs are never silently dropped; `statement_timeout_ms = 5000`, `connect_timeout_s = 5`, and exponential reconnect backoff (`5 s -> 60 s`) keep the poller healthy during transient DB restarts. Disk spooling is noted in Future Improvements if DB moves off-host. |
| **Wi-Fi / Elfin-EW11 outage or half-open TCP socket** | Consecutive Modbus timeouts stall fast cycles or drop samples. | `read_with_retry` closes and reconnects the TCP socket on transport errors; `max_gap_s = 300 s` caps trapezoidal integration so outages never fabricate kWh; Docker healthcheck tolerance (`max(120 s, 4 * fast_interval_s)`) exceeds worst-case ~95 s simultaneous fast+slow EW11 + DB outage cycle interval. |
| **Partial fast-cycle failure (`FC03` succeeds, `FC02` fails)** | Coercing missing `FC02` heater/pump bits to `False` would undercount heater runtime. | `require_all_fast_batches = True` rejects the partial telemetry row, records `PollDiagnosticRow(ok=False)`, and leaves `prev_sample` untouched so a single missed cycle integrates across `dt <= max_gap_s`. |
| **Concurrent Modbus clients on Elfin-EW11 (`192.168.0.207:502`)** | Ad-hoc `sprsun read` while the poller runs can cause RS485 framing collisions or timeouts. | Documented single-client operational rule: query TimescaleDB (`sprsun energy`) or stop the `poller` container before running live Phase 1 CLI discovery commands. |
| **Unmapped `D09` (backup heater, 3–6 kW), `D08` (terminal pump), or unverified `D05` (chassis heater)** | Virtual power model undercounts if `D09` energizes, or overcounts (~1.92 kWh/day assuming an `80 W` continuous draw) if unverified `D05` is inverted. | Capture `raw_fc02_0_14_mask` and `raw_fc02_178_186_mask` on every fast cycle for offline correlation; default `chassis_heater_w = 0.0` until `D05` is physically confirmed; reserve `backup_heater_hours`, `ext_power_w`, and `ext_energy_kwh`. |
| **Backward NTP wall-clock adjustment** | Duplicate `ts` could collide with `telemetry_fast.ts` or `poll_diagnostics (ts, tier)` PK and be dropped by `ON CONFLICT DO NOTHING`. | Monotonic UTC guard clamps `ts = max(now_utc, last_emitted_ts + 1 ms)` and logs a warning whenever wall time steps backwards. |
| **Accidental `is_active = FALSE` on `power_calibration`** | Energy queries would fail if strictly filtering `WHERE is_active`. | `StorageRepository.get_active_calibration()` queries `ORDER BY is_active DESC, id DESC LIMIT 1`, falling back deterministically to the latest row. |

## Non-Functional Requirements

*   **Safety & Zero-Write Enforcement:** Every Phase 2 module under `src/sprsun_monitor/` uses `ReadOnlyTransport` (`FC01`–`FC04` only) and is checked automatically by `tests/test_readonly_guard.py`.
*   **Security & Secrets:** `docker-compose.yml` binds PostgreSQL to `127.0.0.1` by default, loads credentials solely from `.env` (gitignored; template in `.env.example`), mounts `./config` read-only (`:ro`), and runs the poller container as a non-root `sprsun` user.
*   **Bus Load & Latency:** Fast cycles execute 5 merged Modbus requests every `25.0 s` (~1.2–1.5 s active bus time based on the ~75 ms median RTT in `dumps/full_fc3_probe.jsonl`, ~6% duty cycle) with `timeout_ms=2500`, `delay_ms=200`, and `retries=1`.
*   **Storage Footprint:** At `25.0 s` cadence (`3,456` rows/day, `~1.26M` rows/year), `telemetry_fast` (without redundant `raw_bits JSONB`) and `poll_diagnostics` require roughly `0.6–1.0 GB/year` uncompressed. `config_snapshots` persists only on startup, change, or daily audit (<400 rows/year).
*   **Clock Integrity & Portability:** Containers run in `TZ=UTC`; host UTC timestamps are strictly authoritative (ignoring frozen Carel `FC03 182..187`). Images target `linux/amd64` with pinned tags (`timescale/timescaledb:2.18.2-pg17`, `python:3.13-slim`) for Windows Docker Desktop and Linux x86-64 servers.
*   **Rollout & Rollback:** Phase 2 preserves all Phase 1 CLI commands (`scan`, `diff`, `read`, `record`, `replay`, `compare`, `validate`, `import-csv`). Rolling back stops the `poller` container without affecting Phase 1 tooling; schema migrations are forward-only and checksum-verified via `schema_migrations`.

## Additional Resources

*   `AGENTS.md`: Repository safety constraints, Carel/EW11 bus defaults, and atomic commit rules.
*   `config/registers.yaml`: Canonical FW 2325 register map.
*   `dumps/active_fc3_188-216.jsonl`, `dumps/active_fc3_308-340.jsonl`, `dumps/full_fc1_probe.jsonl`, `dumps/full_fc2_probe.jsonl`, `dumps/full_fc3_probe.jsonl`: Live Carel FW 2325 frame captures verifying contiguous ranges, `dc_fan2_feedback_rpm` (~800 rpm at 100%), inverter output voltage/current scaling (`136 V`, `5.9 A` vs `1.4 kW`), ~75 ms median RTT, and transient Wi-Fi latency spikes.

## Future Improvements

*   **Phase 3 Continuous Aggregates, Live Power Models & Grafana SQL Views:** Add `002_continuous_aggregates.sql` (`cagg_telemetry_15m`/`1h`/`1d`), `003_power_energy_views.sql`, and Python `InstantaneousPower` / `compute_instantaneous_power` helpers additively on top of `telemetry_fast`'s pre-integrated basis columns when Grafana dashboards and API endpoints are introduced.
*   **Correlate unmapped `FC02` outputs (`D09` backup heater, `D08` terminal pump, defrost, 3-way valve):** Once `raw_fc02_0_14_mask` and `raw_fc02_178_186_mask` history captures those transitions, map them in `config/registers.yaml`, wire `D09` into `backup_heater_hours`, and confirm `D05` to set `chassis_heater_w`.
*   **TimescaleDB compression & retention policies:** Add a migration enabling native columnar compression on `telemetry_fast` and `poll_diagnostics` chunks older than 30 days once multi-month data accumulates.
*   **Persistent disk spooling for multi-hour DB outages:** Augment the bounded in-memory buffer with a local JSONL/SQLite spool if the poller is ever deployed on a separate host from TimescaleDB.
*   **Physical 3-phase DIN energy meter integration:** Populate the reserved `ext_power_w` and `ext_energy_kwh` columns (with gap-capped rollover-safe delta integration) to cross-calibrate `power_calibration` against ground-truth mains energy.

--------------------------------------------------------------------------------

## Detailed Implementation Plan

All changes below preserve existing Phase 1 CLI commands (with `config/registers.yaml` metadata updates noted in Stage 1.3) and satisfy the zero-write AST guard (`tests/test_readonly_guard.py`) across `src/`. Implementation is divided into **7 sequential, self-contained stages**; each stage has disjoint file ownership, an exit gate keeping `ruff` and `pytest` passing, and corresponds to one Conventional Commit.

### Stage 1: Configuration, Register Schema & Poll Blocks

**Goal:** Establish `config/registers.yaml` as the single source of truth for both decoded registers and raw-capture poll blocks, update FW 2325 tiers/RTC metadata, refresh `uv.lock`, and add DB/poller settings.
**Atomic Commit:** `chore(config,registers): unify raw_blocks schema and update FW 2325 poll tiers`

#### 1.1 `pyproject.toml` & `uv.lock` (Modify)
*   **Type / Scope:** Package, Lockfile & Test Configuration
*   **Proposed Changes:** Add `psycopg[binary]>=3.2` to `project.dependencies` and regenerate `uv.lock` via `uv lock`. Configure `[tool.pytest.ini_options]` with `markers = ["integration: TimescaleDB end-to-end tests requiring a running Docker TimescaleDB instance"]` and `addopts = "-ra -m 'not integration'"` so default `uv run pytest -v` stays offline. (`[tool.hatch.build.targets.wheel]` already specifies `packages = ["src/sprsun_monitor"]`, which packages `storage/migrations/*.sql` by default; verified explicitly in Stage 6 Exit Gate.)

#### 1.2 `.env.example` (Modify)
*   **Type / Scope:** Environment Template
*   **Proposed Changes:** Add documented `SPRSUN_DB_HOST` (`127.0.0.1`), `SPRSUN_DB_PORT` (`5432`), `SPRSUN_DB_NAME` (`sprsun`), `SPRSUN_DB_USER` (`sprsun`), `SPRSUN_DB_PASSWORD` (placeholder only), `SPRSUN_DB_STATEMENT_TIMEOUT_MS` (`5000`), and `SPRSUN_POLL_FAST_INTERVAL_S` (`25`), `SPRSUN_POLL_SLOW_INTERVAL_S` (`900`), `SPRSUN_POLL_SLOW_AUDIT_INTERVAL_S` (`86400`), `SPRSUN_POLL_MAX_GAP_S` (`300`), `SPRSUN_POLL_BACKOFF_MS` (`300`), `SPRSUN_POLL_BUFFER_MAX_CYCLES` (`120`).

#### 1.3 `config/registers.yaml` (Modify)
*   **Type / Scope:** Canonical Register & Poll-Block Configuration
*   **Proposed Changes:**
    *   Promote `outdoor_temp` (`FC03@190`), `hot_water_temp` (`FC03@195`), and `drive_temp_candidate` (`FC03@208`) to `poll_tier: fast`.
    *   Downgrade `rtc_year`..`rtc_weekday` (`FC03 182..187`) to `verified: false` and `poll_tier: slow`, noting FW 2325 holds these registers frozen and host UTC timestamps are authoritative.
    *   Add top-level `raw_blocks` entries:
        *   `fast`: `raw_fc02_io_0_14` (`fc: 2, start: 0, count: 15`), `raw_fc02_status_178_186` (`fc: 2, start: 178, count: 9`).
        *   `slow`: `raw_fc03_config_0_50` (`fc: 3, start: 0, count: 51`), `raw_fc03_fw_325_329` (`fc: 3, start: 325, count: 5`), `raw_fc01_coils_0_59` (`fc: 1, start: 0, count: 60`).

#### 1.4 `src/sprsun_monitor/registers/schema.py` (Modify)
*   **Type / Scope:** Register Schema Models
*   **Proposed Changes:** Extract `parse_fc(value: object) -> FunctionCode` to a module-level helper (reused by both `RegisterDef` and `RawBlockDef`). Add `RawBlockDef(BaseModel)` (`key: str`, `fc: FunctionCode`, `start: int = Field(ge=0, le=65535)`, `count: int = Field(ge=1)`, `poll_tier: Literal[PollTier.FAST, PollTier.SLOW]`, `purpose: str | None = None`) enforcing `_KEY_RE`, protocol count limits (`1..125` for FC03/04, `1..2000` for FC01/02), and `start + count <= 65536`. Add `raw_blocks: list[RawBlockDef] = Field(default_factory=list)` to `RegisterMap` with unique `raw_blocks` key validation, plus helpers `raw_blocks_for_tier(tier: PollTier) -> list[RawBlockDef]` and `registers_for_tier(tier: PollTier) -> list[RegisterDef]`.

#### 1.5 `src/sprsun_monitor/registers/loader.py` & `src/sprsun_monitor/registers/importer.py` (Modify)
*   **Type / Scope:** YAML Serializer & CSV Importer
*   **Proposed Changes:** Update `save_register_map` to serialize `raw_blocks[*]["fc"]` as `int` and omit `raw_blocks` when empty so YAML files without `raw_blocks` round-trip without emitting an empty `raw_blocks` key. Update `import_csv_to_register_map` to preserve `existing.raw_blocks` when `existing` is provided (`--merge`).

#### 1.6 `src/sprsun_monitor/config.py` (Modify)
*   **Type / Scope:** Application Settings
*   **Proposed Changes:** Add:
    *   `DatabaseConfig(BaseSettings)` with `SettingsConfigDict(env_prefix="SPRSUN_DB_", env_file=".env", env_file_encoding="utf-8", extra="ignore")`: `url: str | None = None`, `host: str = "127.0.0.1"`, `port: int = 5432`, `name: str = "sprsun"`, `user: str = "sprsun"`, `password: str = ""`, `connect_timeout_s: int = 5`, `statement_timeout_ms: int = 5000`, and `build_dsn() -> str` (treating empty/blank strings as absent: `if self.url and self.url.strip(): return self.url.strip()`, never `if self.url is not None:`, so Compose's `SPRSUN_DB_URL: ""` override falls through to component fields assembled with `urllib.parse.quote_plus` on `user` and `password`).
    *   `PollerConfig(BaseSettings)` with `SettingsConfigDict(env_prefix="SPRSUN_POLL_", env_file=".env", env_file_encoding="utf-8", extra="ignore")`: `fast_interval_s: float = 25.0`, `slow_interval_s: float = 900.0`, `slow_audit_interval_s: float = 86400.0`, `max_gap_s: float = 300.0`, `backoff_ms: int = 300`, `require_all_fast_batches: bool = True`, `buffer_max_cycles: int = 120`, `heartbeat_path: Path | None = None`.

#### 1.7 `tests/test_schema_and_importer.py` (Modify)
*   **Type / Scope:** Unit Tests (Schema)
*   **Proposed Changes:** Update expected counts for `config/registers.yaml` (`30` verified, `21` unverified after downgrading frozen `FC03 182..187`) and assert that `outdoor_temp`, `hot_water_temp`, and `drive_temp_candidate` are `fast`, all 5 `raw_blocks` load and pass schema validation, and `import_csv_to_register_map(..., existing=...)` preserves `raw_blocks`.

*   **Stage 1 Exit Gate:** `uv run ruff check src tests; if ($?) { uv run pytest -v }; if ($?) { uv run sprsun validate }`

---

### Stage 2: Virtual Power Model & Trapezoidal Basis Integrator (`energy/`)

**Goal:** Build the pure-Python, DB-independent virtual power model and gap-capped trapezoidal basis-integral engine, verified offline against synthetic FW 2325 traces and JSONL replays.
**Atomic Commit:** `feat(energy): add virtual power model and gap-capped trapezoidal basis integrator`

#### 2.1 `src/sprsun_monitor/energy/__init__.py` (Create)
*   **Type / Scope:** Package Exports
*   **Proposed Changes:** Re-export `PowerSample`, `BasisIntegrals`, `PowerCalibration`, `ComponentEnergy`, `EnergyBucket`, `EnergySummary`, `BasisIntegrator`, `is_compressor_active`, `resolve_fan_rpm`, `evaluate_basis_energy`, and `integrate_jsonl_replay`.

#### 2.2 `src/sprsun_monitor/energy/models.py` (Create)
*   **Type / Scope:** Domain Models (Pydantic)
*   **Proposed Changes:** Define exact field contracts:
    *   `PowerSample`: `ts: datetime`, `compressor_actual_speed_rps: float | None = None`, `motor_power_kw: float | None = None`, `motor_voltage_v: float | None = None`, `motor_current_a: float | None = None`, `dc_fan1_feedback_rpm: float | None = None`, `dc_fan2_feedback_rpm: float | None = None`, `fan_output_pct: float | None = None`, `pump_output_pct: float | None = None`, `do4_pump_candidate: bool | None = None`, `do5_chassis_heater_candidate: bool | None = None`, `do6_crank_heater: bool | None = None`, `do9_backup_heater: bool | None = None`.
    *   `BasisIntegrals`: `interval_s: float | None = None`, `gap_capped: bool = False`, `valid_hours: float = 0.0`, `compressor_run_hours: float = 0.0`, `motor_kwh_raw: float = 0.0`, `motor_vi_kvah: float = 0.0`, `fan_on_hours: float = 0.0`, `fan_cubic_hours: float = 0.0`, `pump_on_hours: float = 0.0`, `pump_cubic_hours: float = 0.0`, `chassis_heater_hours: float = 0.0`, `crank_heater_hours: float = 0.0`, `backup_heater_hours: float = 0.0`.
    *   `PowerCalibration`: `name: str = "default"`, `inverter_efficiency: float = Field(default=0.95, gt=0.0, le=1.0)`, `motor_pf: float = Field(default=0.92, gt=0.0, le=1.0)`, `inverter_active_overhead_w: float = Field(default=25.0, ge=0.0)`, `fan_idle_w: float = Field(default=5.0, ge=0.0)`, `fan_max_w: float = Field(default=120.0, ge=0.0)`, `fan_ref_rpm: float = Field(default=800.0, gt=0.0)`, `pump_min_w: float = Field(default=15.0, ge=0.0)`, `pump_var_w: float = Field(default=60.0, ge=0.0)`, `chassis_heater_w: float = Field(default=0.0, ge=0.0)`, `crank_heater_w: float = Field(default=40.0, ge=0.0)`, `backup_heater_w: float = Field(default=3000.0, ge=0.0)`, `standby_w: float = Field(default=18.0, ge=0.0)`, `default_comp_model: Literal["vi", "direct"] = "vi"`.
    *   `ComponentEnergy`: `comp_kwh_vi: float`, `comp_kwh_direct: float`, `fan_kwh: float`, `pump_kwh: float`, `chassis_heater_kwh: float`, `crank_heater_kwh: float`, `backup_heater_kwh: float`, `standby_kwh: float`, `total_kwh_vi: float`, `total_kwh_direct: float`.
    *   `EnergyBucket`: `bucket_start: datetime`, `bucket_end: datetime`, `energy: ComponentEnergy`, `valid_hours: float`, `coverage_pct: float`, `sample_count: int`, `gap_capped_count: int`, `compressor_run_hours: float`, `avg_inlet_temp_c: float | None = None`, `avg_outlet_temp_c: float | None = None`, `avg_outdoor_temp_c: float | None = None`, `avg_hot_water_temp_c: float | None = None`, `avg_comp_speed_rps: float | None = None`, `avg_poll_latency_ms: float | None = None`.
    *   `EnergySummary`: `start: datetime`, `end: datetime`, `model: Literal["vi", "direct"]`, `bucket: Literal["raw", "15m", "1h", "1d"]`, `totals: ComponentEnergy`, `valid_hours: float`, `coverage_pct: float`, `sample_count: int`, `gap_capped_count: int`, `compressor_run_hours: float`, `avg_inlet_temp_c: float | None = None`, `avg_outlet_temp_c: float | None = None`, `avg_outdoor_temp_c: float | None = None`, `avg_hot_water_temp_c: float | None = None`, `avg_comp_speed_rps: float | None = None`, `avg_poll_latency_ms: float | None = None`, `buckets: list[EnergyBucket] = Field(default_factory=list)`.

#### 2.3 `src/sprsun_monitor/energy/integrator.py` (Create)
*   **Type / Scope:** Virtual Power & Trapezoidal Integration Engine
*   **Proposed Changes:** Implement:
    *   `is_compressor_active(sample: PowerSample) -> bool`: true strictly when `sample.compressor_actual_speed_rps is not None and sample.compressor_actual_speed_rps > 0 and sample.motor_voltage_v is not None and sample.motor_voltage_v > 0`.
    *   `resolve_fan_rpm(sample: PowerSample) -> float`: returns `dc_fan2_feedback_rpm` if `not None and > 0`, else `dc_fan1_feedback_rpm` if `not None and > 0`, else `0.0` if either feedback field is `not None`, else `(fan_output_pct / 100.0) * 800.0` if `fan_output_pct is not None and > 0`, else `0.0`.
    *   `BasisIntegrator(max_gap_s: float = 300.0)` with `seed(sample: PowerSample)` and `step(sample: PowerSample) -> BasisIntegrals` implementing the trapezoidal rule, `None`-coalescing `motor_power_kw` and `motor_current_a` to `0.0` when active, and `max_gap_s` cap (zeroing all basis integrals and setting `gap_capped=True` whenever `prev is None`, `dt <= 0`, or `dt > max_gap_s`; always updating `prev = sample`).
    *   `evaluate_basis_energy(basis: BasisIntegrals, cal: PowerCalibration) -> ComponentEnergy` implementing the Technical Plan §4 equations.
    *   `integrate_jsonl_replay(jsonl_path: Path, reg_map: RegisterMap, cal: PowerCalibration, *, max_gap_s: float = 300.0, start: datetime | None = None, end: datetime | None = None, model: Literal["vi", "direct"] | None = None) -> EnergySummary`: reads `JsonlReader(jsonl_path).frames` directly, groups frames by `cycle`, assigns `ts = max(f.ts)` per cycle, optionally filters `[start, end)` (defaulting to the full `[min_ts, max_ts]` span when omitted; `coverage_pct = 0.0` when `window_hours <= 0`), decodes mapped registers per cycle into `PowerSample` + temperatures, steps `BasisIntegrator`, and returns an `EnergySummary(bucket="raw")`.

#### 2.4 `tests/test_energy_integrator.py` (Create)
*   **Type / Scope:** Unit Tests (Energy Model & Replay)
*   **Proposed Changes:** Test idle current zeroing (both `compressor_actual_speed_rps == 0` with `0.2 A` offset and `motor_voltage_v == 0` cases, plus `None` inputs), VI vs. direct compressor power, fan RPM precedence (`dc_fan2` vs `dc_fan1` vs `0` stopped vs `None` fallback) and `fan_ref_rpm` retroactive recalibration invariance, variable ECM pump `pump_on_hours` + `pump_cubic_hours`, chassis/crank heater integration (including `chassis_heater_w = 0.0` default), `max_gap_s` gap capping (`dt == 300` included, `dt == 301` capped to `0.0` with `gap_capped=True`), restart continuity via `seed()`, and offline `integrate_jsonl_replay` using self-contained synthetic FW 2325 JSONL fixtures in `tmp_path` (independent of gitignored `dumps/`).

*   **Stage 2 Exit Gate:** `uv run ruff check src tests; if ($?) { uv run pytest -v }`

---

### Stage 3: Unified Batch Planner, FW 2325 Mock & Two-Tier Poller (`poller/`)

**Goal:** Build the strictly read-only two-tier poller, shared retry helper, unified YAML batch merger, slow-loop change detector, FW 2325 mock transport, and bounded outage buffer decoupled from PostgreSQL via `StorageSink`.
**Atomic Commit:** `feat(poller): add unified tier batch planner, FW 2325 mock, slow differ, and two-tier poller`

#### 3.1 `src/sprsun_monitor/discovery/reader.py` (Modify)
*   **Type / Scope:** Shared Read-Only Retry Helper
*   **Proposed Changes:** Extract module-level `read_with_retry(transport: ReadOnlyTransport, fc: FunctionCode, address: int, count: int, *, retries: int = 1, backoff_ms: int = 300, reconnect_on_error: bool = False, sleep_fn: Callable[[float], None] = time.sleep) -> tuple[ReadResult, int]`. Have `RegisterReader._read_with_retry` delegate to it. When `reconnect_on_error=True` and a transient transport/timeout error occurs (not a Modbus exception `0x01`–`0x03`), call `transport.close()` and `transport.connect()` before retrying to clear half-open EW11 sockets.

#### 3.2 `src/sprsun_monitor/modbus/replay.py` (Modify)
*   **Type / Scope:** Offline FW 2325 Simulator
*   **Proposed Changes:** Keep existing `MockCarelTransport` unchanged (preserving Phase 1 bisection tests). Add `MockFW2325Transport` implementing `ReadOnlyTransport` + `advance_cycle()` with realistic Carel FW 2325 address spaces matching `config/registers.yaml`: `FC01 0..59`, `FC02 0..14` & `178..186`, `FC03 0..50`, `182..217` (frozen `182..187`), `309`, `325..329` (`fw_version=2325`), and `333..335` (active heating cycle transitioning to idle with `0.2 A` offset on `advance_cycle()`).

#### 3.3 `src/sprsun_monitor/storage/models.py` (Create)
*   **Type / Scope:** Shared Row Contracts & Storage Exceptions (Pydantic)
*   **Proposed Changes:** Define `StorageUnavailableError(RuntimeError)` plus Pydantic models:
    *   `TelemetryFastRow`: `ts: datetime`, all 25 typed verified columns matching `telemetry_fast` (all `| None = None`), `candidates: dict[str, int | float | bool]`, `raw_fc02_0_14_mask: int | None = None`, `raw_fc02_178_186_mask: int | None = None`, `ext_power_w: float | None = None`, `ext_energy_kwh: float | None = None`, flattened `BasisIntegrals` fields, `poll_latency_ms: float`, `recovered_retries: int = 0`, `error_count: int = 0`.
    *   `PollDiagnosticRow`: `ts: datetime`, `tier: Literal["fast", "slow"]`, `ok: bool`, `poll_latency_ms: float`, `batches_count: int`, `recovered_retries: int = 0`, `error_count: int = 0`, `errors: dict[str, str] = Field(default_factory=dict)` (keyed by `"fc{fc}:{start}:{count}"`).
    *   `ConfigSnapshotRow`: `ts: datetime`, `fingerprint: str`, `reason: Literal["startup", "changed", "audit"]`, `blocks: dict[str, list[int] | list[bool]]`, `diff: dict[str, dict[str, int | bool]] = Field(default_factory=dict)`, `poll_latency_ms: float`, `recovered_retries: int = 0`.
    *   `MigrationRecord`: `version: str`, `checksum: str`, `applied: bool`, `applied_at: datetime | None = None`.

#### 3.4 `src/sprsun_monitor/poller/__init__.py` (Create)
*   **Type / Scope:** Package Exports
*   **Proposed Changes:** Re-export `MergedBatch`, `RawBlockSlice`, `plan_tier_batches`, `reassemble_raw_blocks`, `bits_to_mask`, `SlowSnapshotTracker`, `StorageSink`, and `TwoTierPoller`.

#### 3.5 `src/sprsun_monitor/poller/planner.py` (Create)
*   **Type / Scope:** Unified Tier Batch Planner
*   **Proposed Changes:** Define `RawBlockSlice(block_key, block_offset, batch_offset, count)`, `MergedBatch(fc, start, count, registers, raw_slices)`, `plan_tier_batches(reg_map: RegisterMap, tier: PollTier, *, max_block_size: int = 36, max_gap: int = 6, include_registers: bool = True) -> list[MergedBatch]`, `reassemble_raw_blocks(batches, raw_results, block_defs) -> dict[str, list[int] | list[bool]]`, and `bits_to_mask(bits: Sequence[bool]) -> int`. When `include_registers=True`, delegate contiguous register grouping to `discovery.reader.plan_contiguous_batches` and union with tier `RawBlockDef` spans; when `include_registers=False` (used by `run_slow_cycle()`), plan tier `RawBlockDef` spans only so frozen `FC03 182..187` is not polled. Split any span exceeding `max_block_size` uniformly across all FCs (splitting `FC03 0..50` into `0..35` & `36..50` and `FC01 0..59` into `0..35` & `36..59`).

#### 3.6 `src/sprsun_monitor/poller/snapshot.py` (Create)
*   **Type / Scope:** Slow-Tier Change Detection
*   **Proposed Changes:** Implement `SlowSnapshotTracker` operating exclusively on slow `raw_blocks` (`raw_fc03_config_0_50`, `raw_fc03_fw_325_329`, `raw_fc01_coils_0_59`; `FC03 182..187` excluded): `canonical_fingerprint(blocks)` (deterministic SHA-256 over sorted block keys and values), `compute_diff(prev_blocks, curr_blocks, raw_block_defs)` keyed by `"fc{fc}:{addr}"` with `{"old": ..., "new": ...}`, `seed(ts, fingerprint, blocks)`, and `evaluate(ts, blocks, *, audit_interval_s) -> SnapshotDecision(should_persist, reason, fingerprint, diff)` (emitting `changed` or skipping when seeded from an existing DB baseline).

#### 3.7 `src/sprsun_monitor/poller/service.py` (Create)
*   **Type / Scope:** Two-Tier Read-Only Polling Daemon
*   **Proposed Changes:** Define `StorageSink(Protocol)` with `migrate() -> list[str]`, `fetch_latest_power_sample() -> PowerSample | None`, `fetch_latest_timestamp() -> datetime | None`, `fetch_latest_config_snapshot() -> ConfigSnapshotRow | None`, and `persist_batch(telemetry: Sequence[TelemetryFastRow], diagnostics: Sequence[PollDiagnosticRow], snapshots: Sequence[ConfigSnapshotRow]) -> None` (raising `StorageUnavailableError` on connectivity failures). Implement `TwoTierPoller(transport: ReadOnlyTransport, reg_map: RegisterMap, repository: StorageSink | None, poller_cfg: PollerConfig, *, retries: int = 1, clock=time.monotonic, now_fn=lambda: datetime.now(UTC), sleep_fn=time.sleep)`:
    *   `startup()`: runs migrations (retrying transient `StorageUnavailableError` with bounded exponential backoff `2 s -> 30 s`, failing fast on `MigrationChecksumError`), seeds `BasisIntegrator`, `last_emitted_ts`, and `SlowSnapshotTracker`, and runs the initial slow cycle + flush.
    *   `run_fast_cycle()` and `run_slow_cycle()`: execute `plan_tier_batches(reg_map, PollTier.FAST, include_registers=True)` and `plan_tier_batches(reg_map, PollTier.SLOW, include_registers=False)` via `read_with_retry(..., reconnect_on_error=True, backoff_ms=poller_cfg.backoff_ms)`; enforce monotonic UTC timestamp clamping; apply `require_all_fast_batches` (when `False`, require core `FC03 188..217` + `333..335` batches to succeed; leaving `prev_sample` untouched on failure so a missed cycle integrates across `dt <= max_gap_s`); skip `SlowSnapshotTracker` evaluation when any slow batch errors.
    *   `flush()`: drain cycle-bounded fast/diagnostic `deque(maxlen=buffer_max_cycles)` and separate non-evicting pending `ConfigSnapshotRow` queue to `repository.persist_batch(...)`, catching `StorageUnavailableError` and applying exponential reconnect backoff (`5 s -> 60 s` cap).
    *   `run_once()`: calls `startup()` + one `run_fast_cycle()` + `flush()` (no duplicate slow cycle).
    *   `run_forever()`: monotonic loop calling `transport.advance_cycle()` when available, updating `heartbeat_path` (creating parent dirs if configured; skipped when `heartbeat_path is None`), and handling `SIGTERM`/`SIGINT` by completing the active cycle, running a final flush, and exiting with code `0`.

#### 3.8 `tests/conftest.py`, `tests/test_poller_planner.py`, & `tests/test_poller_service.py` (Modify / Create)
*   **Type / Scope:** Unit Tests (Planner, Mock & Poller)
*   **Proposed Changes:**
    *   `tests/conftest.py` (Modify): add `build_fw2325_mock_register_map()` fixture decoupled from `config/registers.yaml`.
    *   `tests/test_poller_planner.py` (Create): test `RawBlockDef` validation (rejecting write FCs, `PollTier.MEDIUM`, invalid counts, duplicate keys), `plan_tier_batches` merging on fixtures and on `config/registers.yaml` (asserting exact 5 fast requests: `FC02 0..14`, `FC02 178..186`, `FC03 188..217`, `FC03 309`, `FC03 333..335`), uniform `max_block_size=36` splitting (`FC03 0..50`, `FC01 0..59`) + `reassemble_raw_blocks`, and `bits_to_mask`.
    *   `tests/test_poller_service.py` (Create): test `TwoTierPoller` with `MockFW2325Transport` and an in-memory fake `StorageSink`: fast/slow scheduling, `run_once()` executing slow cycle once, slow SHA-256 skip/diff/audit, skipping slow snapshot on partial slow error, preserving `prev_sample` on failed fast read, monotonic UTC clamp on backward clock step, `StorageUnavailableError` buffering + exponential backoff + recovery flush, `advance_cycle()` progression, and heartbeat file creation.

*   **Stage 3 Exit Gate:** `uv run ruff check src tests; if ($?) { uv run pytest -v }` (including AST zero-write guard across `poller/` and `discovery/`).

---

### Stage 4: TimescaleDB Schema, Transactional Migrations & Repository (`storage/`)

**Goal:** Implement the ordered transactional SQL migration runner, TimescaleDB hypertables (`001_initial_schema.sql`), and synchronous `psycopg` v3 repository evaluating energy rollups via `energy/integrator.py`.
**Atomic Commit:** `feat(storage): add TimescaleDB transactional migrations and repository`

#### 4.1 `src/sprsun_monitor/storage/__init__.py` (Create)
*   **Type / Scope:** Package Exports
*   **Proposed Changes:** Re-export `StorageUnavailableError`, `TelemetryFastRow`, `PollDiagnosticRow`, `ConfigSnapshotRow`, `MigrationRecord`, `MigrationChecksumError`, `MigrationRunner`, and `StorageRepository`.

#### 4.2 `src/sprsun_monitor/storage/migrations/__init__.py` & `001_initial_schema.sql` (Create)
*   **Type / Scope:** Package Marker & SQL Migration (Transactional)
*   **Proposed Changes:** Create an empty `src/sprsun_monitor/storage/migrations/__init__.py` (eliminating namespace-package surprises during wheel builds and static analysis). In `001_initial_schema.sql`, enable `CREATE EXTENSION IF NOT EXISTS timescaledb;`. Create `telemetry_fast` and `poll_diagnostics` hypertables (`by_range('ts', INTERVAL '7 days'), if_not_exists => TRUE`) with all typed columns, `candidates`, `raw_fc02_0_14_mask`, `raw_fc02_178_186_mask`, nullable `ext_power_w` / `ext_energy_kwh`, basis columns, and link stats defined in Technical Plan §5. Create `config_snapshots` with `UNIQUE (ts, reason)` and `idx_config_snapshots_ts_desc`. Create `power_calibration` with metadata columns (`id`, `name`, `is_active`, `updated_at`, `notes`), `CHECK` constraints, partial unique index `uq_power_calibration_active`, and idempotent `INSERT ... ON CONFLICT (name) DO NOTHING` for `default` (`chassis_heater_w = 0.0`).

#### 4.3 `src/sprsun_monitor/storage/migrator.py` (Create)
*   **Type / Scope:** Ordered Transactional SQL Migration Runner
*   **Proposed Changes:** Implement `MigrationRunner`: discovers sorted `*.sql` files under `sprsun_monitor.storage.migrations` via `importlib.resources`, computes SHA-256 checksums, acquires `pg_advisory_xact_lock` inside the migration transaction, creates `schema_migrations` if missing, verifies applied checksums (raising `MigrationChecksumError` on drift), applies pending files inside the transaction, records applied versions, and exposes `status() -> list[MigrationRecord]`.

#### 4.4 `src/sprsun_monitor/storage/repository.py` (Create)
*   **Type / Scope:** TimescaleDB Data Access Layer (`psycopg` v3)
*   **Proposed Changes:** Implement `StorageRepository(dsn: str, *, connect_timeout_s: int = 5, statement_timeout_ms: int = 5000)` satisfying `StorageSink` (setting `options=f"-c statement_timeout={statement_timeout_ms}"`, wrapping both `psycopg.OperationalError` and `psycopg.InterfaceError` in `StorageUnavailableError`, and closing/reopening broken connections on reconnect):
    *   `migrate() -> list[str]` and `migration_status() -> list[MigrationRecord]`.
    *   `fetch_latest_power_sample() -> PowerSample | None` (reconstructing `do4_pump_candidate` from `(raw_fc02_0_14_mask >> 8) & 1` and `do5_chassis_heater_candidate` from `(raw_fc02_0_14_mask >> 9) & 1` when mask is not `None`).
    *   `fetch_latest_timestamp() -> datetime | None` (`max(MAX(telemetry_fast.ts), MAX(poll_diagnostics.ts))`).
    *   `fetch_latest_config_snapshot() -> ConfigSnapshotRow | None`.
    *   `persist_batch(telemetry, diagnostics, snapshots) -> None` using parameterized `INSERT ... ON CONFLICT DO NOTHING` inside one transaction.
    *   `get_active_calibration() -> PowerCalibration` (querying `ORDER BY is_active DESC, id DESC LIMIT 1`).
    *   `query_energy(start: datetime, end: datetime, *, bucket: Literal["raw", "15m", "1h", "1d"] = "raw", model: Literal["vi", "direct"] | None = None) -> EnergySummary`: aggregates basis columns with `COALESCE(SUM(...), 0.0)` and averages directly from `telemetry_fast` (using `time_bucket(...)` and clipped bucket `window_hours` when bucketed; `coverage_pct = 0.0` when `window_hours <= 0`; computing overall `EnergySummary` averages via `sample_count`-weighted averaging across buckets or a separate full-window aggregate query rather than an unweighted average of bucket averages), fetches active `PowerCalibration`, and evaluates kWh via `energy.integrator.evaluate_basis_energy`.

#### 4.5 `tests/test_storage_offline.py` (Create)
*   **Type / Scope:** Unit Tests (Migrations & Repository Offline)
*   **Proposed Changes:** Test `MigrationRunner` discovery order, checksum mismatch error, idempotent skip, and `status()` using stub connections/cursors; test `StorageRepository.fetch_latest_power_sample()` bitmask reconstruction (`do4` bit 8, `do5` bit 9), `OperationalError`/`InterfaceError` -> `StorageUnavailableError` wrapping, empty-range `COALESCE` handling, and `query_energy` SQL routing (`raw` vs `15m`/`1h`/`1d`) + Python evaluation.

*   **Stage 4 Exit Gate:** `uv run ruff check src tests; if ($?) { uv run pytest -v }`

---

### Stage 5: CLI Integration (`poll`, `db`, `energy`)

**Goal:** Expose the poller, migration lifecycle, and energy queries (both DB-backed and offline JSONL replay) through the `sprsun` Typer CLI.
**Atomic Commit:** `feat(cli): add poll, db migrate/status, and energy commands`

#### 5.1 `src/sprsun_monitor/cli/app.py` (Modify)
*   **Type / Scope:** Typer CLI Commands
*   **Proposed Changes:** Add:
    *   `sprsun poll` (`--mock` using `MockFW2325Transport`, `--once`, `--dry-run` passing `repository=None` and `heartbeat_path=None`, `--fast-interval`, `--slow-interval`, `--max-gap`, `--db-url`, plus standard connection/registers overrides).
    *   `sprsun db` sub-app with `sprsun db migrate` and `sprsun db status` (supporting `--db-url`).
    *   `sprsun energy` (`--since <N>m|<N>h|<N>d`, `--from`, `--to`, `--bucket raw|15m|1h|1d`, `--model vi|direct`, `--db-url`, `--replay <file.jsonl>`, `--json`) rendering Rich summary + optional bucket table (component kWh, total kWh, coverage %, gap count, avg inlet/outlet/outdoor temps). Defaults to `--since 24h` in DB mode and full `[min_ts, max_ts]` span in `--replay` mode when no time bounds are passed; rejects `--bucket != raw` with `--replay` via `typer.BadParameter`.

#### 5.2 `tests/test_cli.py` (Modify)
*   **Type / Scope:** Unit Tests (CLI Offline)
*   **Proposed Changes:** Add `CliRunner` tests covering `sprsun poll --mock --once --dry-run` (verifying zero errors against default `config/registers.yaml`), `sprsun energy --replay <fixture.jsonl>` (table and `--json`), and argument validation errors (`--since` combined with `--from`, invalid `--since` format, `--replay` combined with `--bucket 1h`).

*   **Stage 5 Exit Gate:** `uv run ruff check src tests; if ($?) { uv run pytest -v }; if ($?) { uv run sprsun poll --mock --once --dry-run }`

---

### Stage 6: Docker Compose Stack & Documentation

**Goal:** Package the poller and TimescaleDB into a portable Docker Compose stack for Windows development hosts and Linux x86-64 servers, and document Phase 2 operations.
**Atomic Commit:** `chore(docker,docs): add Dockerfile, .dockerignore, docker-compose.yml, and Phase 2 docs`

#### 6.1 `Dockerfile` (Create)
*   **Type / Scope:** Container Build
*   **Proposed Changes:** Multi-stage `python:3.13-slim` build with `WORKDIR /app`, copying `pyproject.toml`, `uv.lock`, `README.md`, and `src/`, installing locked dependencies via `uv sync --frozen --no-dev` (`psycopg[binary]` bundles `libpq`, requiring no `libpq5`), adding `ENV PATH="/app/.venv/bin:$PATH"` (so both `sprsun` and the virtualenv's `python` are accessible), running as non-root `sprsun` user with `TZ=UTC`, `ENTRYPOINT ["sprsun"]`, `CMD ["poll"]`.

#### 6.2 `.dockerignore` (Create)
*   **Type / Scope:** Container Build Hygiene
*   **Proposed Changes:** Exclude `.git`, `.venv`, `dumps/`, `.env`, `tests/`, `.pytest_cache/`, `.ruff_cache/`, `__pycache__/`, `docs/`.

#### 6.3 `docker-compose.yml` (Create)
*   **Type / Scope:** Local Dev & Server Orchestration
*   **Proposed Changes:** Define on bridge network `sprsun_net`:
    *   `timescaledb`: `timescale/timescaledb:2.18.2-pg17`, `restart: unless-stopped`, `127.0.0.1:${SPRSUN_DB_PORT:-5432}:5432`, named volume `timescaledb_data`, `POSTGRES_USER`/`POSTGRES_PASSWORD`/`POSTGRES_DB` mapped from `SPRSUN_DB_*`, `pg_isready -U ${SPRSUN_DB_USER:-sprsun} -d ${SPRSUN_DB_NAME:-sprsun}` healthcheck.
    *   `poller`: builds `.`, `restart: unless-stopped`, `depends_on: timescaledb (condition: service_healthy)`, mounts `./config:/app/config:ro`, `env_file: .env`, overrides `SPRSUN_DB_URL: ""`, `SPRSUN_DB_HOST: timescaledb`, `SPRSUN_DB_PORT: 5432`, and `SPRSUN_POLL_HEARTBEAT_PATH: /tmp/poller.healthy`, `python -c` healthcheck (`start_period: 60s`) verifying `/tmp/poller.healthy` age `< max(120, 4 * SPRSUN_POLL_FAST_INTERVAL_S)` seconds.

#### 6.4 `README.md` (Modify)
*   **Type / Scope:** Project Documentation
*   **Proposed Changes:** Add Phase 2 quickstart (`docker compose up -d`, `.env` configuration, `sprsun db migrate`, `sprsun db status`, `sprsun energy`), SQL calibration update example, single-client Elfin-EW11 contention warning, virtual power calibration notes (including unmapped `D09`/`D08` and unverified `D05` defaulting to `0 W`), and offline vs. integration test instructions.

*   **Stage 6 Exit Gate:** `docker compose config -q; if ($?) { docker compose build poller }; if ($?) { docker compose run --rm --no-deps --entrypoint python poller -c "import importlib.resources as r; assert (r.files('sprsun_monitor.storage.migrations') / '001_initial_schema.sql').is_file()" }`

---

### Stage 7: Opt-In TimescaleDB End-to-End Integration Suite

**Goal:** Verify real PostgreSQL 17 + TimescaleDB 2.18 transactional migrations, hypertables, `query_energy` across `raw`/`15m`/`1h`/`1d`, instant retroactive calibration via SQL, and `sprsun energy` CLI queries against Docker.
**Atomic Commit:** `test(integration): add opt-in TimescaleDB end-to-end integration suite`

#### 7.1 `tests/test_timescaledb_integration.py` (Create)
*   **Type / Scope:** Integration Tests (`@pytest.mark.integration`)
*   **Proposed Changes:** Connect to `SPRSUN_TEST_DB_URL` (calling `pytest.skip` when unset), apply migrations twice (verifying idempotency), insert multi-cycle synthetic `telemetry_fast` + `poll_diagnostics` + `config_snapshots` (using isolated test timestamp windows and cleaning up inserted rows + restoring `power_calibration` in `finally`), verify `query_energy` across `raw`/`15m`/`1h`/`1d`, update `power_calibration` via SQL (e.g., `pump_var_w` and `fan_ref_rpm`) and assert `query_energy` and `sprsun energy --db-url $SPRSUN_TEST_DB_URL` immediately reflect the updated constants.

*   **Stage 7 Exit Gate:**
    ```powershell
    docker compose up -d --wait timescaledb; if ($?) { $env:SPRSUN_TEST_DB_URL = "postgresql://sprsun:<password>@127.0.0.1:5432/sprsun"; uv run pytest -m integration -v }
    ```

### Verification Plan

All commands below follow Windows PowerShell 5.1 syntax (`; if ($?) { ... }`):

*   **Static Analysis & Linting:**
    ```powershell
    uv run ruff check src tests
    ```
*   **Offline Unit Tests & AST Zero-Write Guard (default, no Docker or live hardware):**
    ```powershell
    uv run ruff check src tests; if ($?) { uv run pytest -v }
    ```
    *   All tests must pass, including `tests/test_readonly_guard.py` verifying zero Modbus write symbols across `src/sprsun_monitor/`.
*   **Offline CLI Smoke Verification (no DB / no live hardware):**
    ```powershell
    uv run sprsun validate; if ($?) { uv run sprsun poll --mock --once --dry-run }
    ```
*   **Container Build & Opt-In TimescaleDB Integration Tests (local Docker):**
    ```powershell
    docker compose config -q; if ($?) { docker compose build poller }; if ($?) { docker compose up -d --wait timescaledb }; if ($?) { $env:SPRSUN_TEST_DB_URL = "postgresql://sprsun:<password>@127.0.0.1:5432/sprsun"; uv run pytest -m integration -v }
    ```
    *   Verifies real PostgreSQL 17 + TimescaleDB 2.18 hypertables, transactional migrations, `query_energy` rollups (`raw`/`15m`/`1h`/`1d`), instant retroactive calibration via SQL, and `sprsun energy` CLI output.

--------------------------------------------------------------------------------

*Drafted with EGM*
