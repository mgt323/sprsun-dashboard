# Phase 4b: Safe Modbus Write Gate, Control Queue & DB Calibration Editing (Backend + CLI)

*   **Author:** mgt323
*   **Status:** Proposed
*   **Date:** 2026-12-28

---

## Overview

Phases 1 through 4a built a strictly read-only monitoring stack for the **Sprsun Select CGK-025V3L** heat pump (Carel controller, firmware `2325`) over a local **Elfin-EW11** RS485-to-Modbus-TCP gateway (`192.168.0.207:502`, Unit ID `1`). Phase 4a mapped 122 configuration registers and coils into `config/registers.yaml`, expanded `config_snapshots` to 10 slow-tier blocks, and added `GET /api/v1/settings` and a read-only Settings UI tab.

Phase 4b introduces the **backend and CLI control foundation** required before exposing write controls in the browser (Phase 4c) or wiring automated recommendations (Phase 5). It adds:

1.  A **quarantined Modbus write gate** inside the `poller` process (`FC05` / `FC06`; `FC16` deferred until live-tested), gated by a default-off kill-switch (`SPRSUN_CONTROL_ENABLED=false`), a strict `verified`-only allowlist with explicit bounds, no-op write suppression, command TTL, zero blind write retries, and read-after-write verification.
2.  A **PostgreSQL-backed command queue and immutable control audit log** (migration `003`) so `api` and CLI enqueue write requests without opening a second TCP connection to Elfin-EW11, keeping `poller` as the sole RS485 bus owner enforced by a PostgreSQL session advisory lock.
3.  An **explicit preview-and-confirm HTTP contract** (no password/PIN/session layer on trusted LAN/Tailscale) and **CLI commands** (`sprsun set`, `sprsun control`, `sprsun calibration`) so Phase 4b writes can be tested safely from the terminal and Phase 4c can drive a confirmation modal directly.
4.  **Database-backed editing of `power_calibration` and COP thermal constants** (`estimated_flow_lpm`, `glycol_heat_cap_wh_per_l_k`) in migration `003` so all electrical and hydraulic COP calculations share one live-editable source of truth with no further `power_calibration` schema migrations required for electrical or COP thermal constants in Phase 4c.

---

## Domain & Phase 4b Terminology

| Term | Definition in This System |
| :--- | :--- |
| **Elfin-EW11 (`EW11`)** | Single-client RS485-to-Modbus-TCP gateway (`192.168.0.207:502`, `19200 8N2 Half-Duplex`, Unit ID `1`). Concurrent clients cause RS485 framing collisions; `poller` remains the sole live owner. |
| **Carel `pGD1` & Screens** | Physical wall keypad on the controller exposing Usermask screens (`U00`–`U14`, including `U11`–`U13` Eco weather curves) and clock/timer screens (`C101`–`C108`, including `C105`/`C106` Timezone 1–2 setpoints). |
| **`A/B-verified` vs. `panel-matched`** | `A/B-verified` (`verified: true`): register or coil physically toggled or `ENTER`-committed on the Carel `pGD1` panel and observed transitioning in a live Modbus capture. `panel-matched` (`verified: false`): value matched against a panel screen snapshot without an individual A/B write test. |
| **`FC03@217` (`unit_status_candidate`)** | Unverified holding register observed transitioning `1=ON/Active` ↔ `6=OFF/Standby` when `unit_power_on` (`FC01@40`) is toggled. |
| **Carel EEPROM Wear** | Carel `FC01`/`FC03` configuration registers persist to non-volatile controller memory (EEPROM/flash) with finite write endurance. Redundant identical writes and blind retries after timeouts accelerate wear and risk unintended double-commits. |
| **Write Allowlist** | Subset of `config/registers.yaml` entries that are `verified: true`, `poll_tier: slow`, single-register (`register_count == 1`), and explicitly enabled via `write_policy` with schema-validated bounds or allowed values—excluding `FC02`, `FC04`, fast telemetry, `metadata` firmware registers (`FC03@325..329`), and `rtc` registers (`FC03@182..187`). |
| **No-Op Write Suppression** | Pre-write live Modbus read comparing the controller's current raw value against the encoded target value; if identical, `poller` skips the write PDU and records `skipped_noop` without touching controller EEPROM. |
| **Read-After-Write Verification** | Mandatory Modbus read of the target register/coil after a write PDU (waiting `max(delay_ms, post_write_settle_ms)` after the write PDU completes) to confirm the controller committed the requested value rather than silently clamping or ignoring it. |
| **Kill-Switch (`SPRSUN_CONTROL_ENABLED`)** | Process-level boolean flag defaulting to `false`. When `false`, live Modbus write PDUs are refused in both `api` (HTTP `403` unless `dry_run=true`) and `poller` (`rejected_disabled`). |
| **Confirmation Contract (`CAS`)** | Two-step flow (impact preview → explicit confirm with compare-and-swap [`CAS`] precondition) required for every mutation so neither accidental single HTTP requests nor hasty CLI commands mutate state without inspecting current vs. proposed values first. |
| **RO vs. RW Pool Split** | `api` keeps its existing `default_transaction_read_only=on` PostgreSQL connection pool for every `GET` endpoint and `POST /api/v1/control/preview`, and adds a separate 1–2 connection RW pool strictly for `POST /api/v1/control/commands`, `POST /api/v1/control/commands/{command_id}/cancel`, and `PUT /api/v1/calibration`. |
| **`COP`, `eSCOP`, & `VI` / `Direct`** | Coefficient of Performance (`COP`): estimated hydraulic thermal output $Q_{\text{th}} = \dot{V} \cdot c_p \cdot \Delta T$ (from `estimated_flow_lpm` in L/min and `glycol_heat_cap_wh_per_l_k` in Wh/(L·K)) divided by electrical input power; `eSCOP` is estimated Seasonal COP over multi-sample windows. `default_comp_model` selects virtual electrical power model `"vi"` ($\sqrt{3} \cdot U \cdot I \cdot \cos\varphi$) or `"direct"` (`motor_power_kw`). |
| **`manual_hardware`** | Boiler-room and hydraulic settings not exposed over Carel Modbus, returned in `GET /api/v1/settings` (fixed Speed 3 pump wattage `93 W`, standalone `2 kW` immersion timer, `estimated_flow_lpm`, `glycol_heat_cap_wh_per_l_k`, and series loop topology). |

---

## The Problem

1.  **No controlled path to change heat pump setpoints remotely:** Adjusting setpoints, schedules, or modes currently requires walking to the Carel `pGD1` wall panel. Opening a direct Modbus write tool from the CLI or `api` container would collide with the running `poller` on the single-client Elfin-EW11 RS485 link and bypass safety checks.
2.  **Unconstrained Modbus writes risk hardware misconfiguration and EEPROM wear:** Writing an unverified address, an out-of-range temperature, an unconfirmed enum value (`work_mode` `FC03@0`, `pump_work_mode` `FC03@11`), or the RTC buffer (`FC03@182..187`) can put the unit into an unintended mode or fail silently. Retrying a timed-out write PDU or writing an unchanged value wastes EEPROM write cycles.
3.  **Calibration constants are split between PostgreSQL and `.env`:** Electrical model constants live in `power_calibration` (currently requiring manual `psql` `UPDATE` statements), while COP thermal constants (`estimated_flow_lpm = 16.5`, `glycol_heat_cap_wh_per_l_k = 1.07`) live on `ApiConfig` (`.env`) and require container recreation to adjust. Phase 4c needs a single DB-backed calibration API with no further `power_calibration` schema migrations for electrical or COP thermal constants.
4.  **Read-only safety guards are currently binary:** `tests/test_readonly_guard.py` bans all Modbus write symbols anywhere in `src/`, and `tests/test_api.py` bans all non-`GET` HTTP routes. Enabling controlled writes requires narrowing these guards to explicit quarantined modules and explicit route allowlists rather than removing them.

---

## Goals

*   **Serialized single-owner RS485 execution:**
    *   Enforce single-poller ownership via a dedicated PostgreSQL session advisory lock held by `TwoTierPoller`.
    *   Store queued control commands in PostgreSQL (migration `003`) and have `poller` claim and execute at most one command at a time between poll cycles, using the same `delay_ms` bus pacing and connection lifecycle as fast/slow polling.
    *   Refresh `config_snapshots` immediately **before** completing a live write (and whenever live pre-reads or post-timeout probes detect controller state drift) so `GET /api/v1/settings` and subsequent `/preview` calls reflect controller state and Carel side-effect mutations.
*   **Defense-in-depth write safety and EEPROM protection:**
    *   Enforce `SPRSUN_CONTROL_ENABLED=false` by default in both `api` and `poller`.
    *   Support end-to-end queued `dry_run=true` through `api` -> PostgreSQL -> `poller` -> live pre-read -> `control_audit_log` (issuing zero write PDUs, isolated on its own active-register unique index and separate hourly rate cap so dry runs never block live writes or flood Elfin-EW11).
    *   Enforce a strict allowlist derived from `config/registers.yaml`: only `verified: true`, `poll_tier: slow`, `register_count == 1`, explicitly writable entries covered by slow `raw_blocks` with validated numeric bounds / step / enum whitelist may be written; `rtc` (`FC03@182..187`), `metadata` (`FC03@325..329`), `FC02`, `FC04`, fast telemetry, and all `verified: false` registers are unconditionally rejected.
    *   Perform pre-write live read for no-op suppression and live CAS, enforce command TTL (auto-expiring overdue queued rows on both enqueue and poller ticks), forbid blind retries on write PDUs, execute read-after-write verification on every live write, recover interrupted commands unconditionally on `poller` startup, and record every state transition in `control_audit_log`.
*   **Narrowed automated safety guards:**
    *   Narrow `tests/test_readonly_guard.py` so only `write_coil` and `write_register` may appear inside `src/sprsun_monitor/modbus/write_gate.py`, while `ReadOnlyModbusClient` and non-control packages (`api/`, `discovery/`, `weather/`, `storage/`, `registers/`, `energy/`, `recording/`) remain strictly zero-write and never import `write_gate`. Keep `MockWritableFW2325Transport` and control protocol types in a separate zero-write module (`modbus/control_protocol.py`) so `sprsun set --mock` does not import `write_gate.py`.
    *   Keep `api`'s dedicated `default_transaction_read_only=on` pool for all `GET` routes and `POST /api/v1/control/preview`, and narrow `tests/test_api.py`'s route guard to the exact 4 Phase 4b non-`GET` routes.
*   **Explicit confirmation contract without password/PIN auth:**
    *   Provide a stateless CAS preview + explicit confirm contract for Modbus writes and `expected_updated_at` CAS for calibration updates, usable identically by Phase 4c UI modals and the Phase 4b CLI.
*   **Unified DB-backed power & COP calibration (migration `003`):**
    *   Add `estimated_flow_lpm` and `glycol_heat_cap_wh_per_l_k` columns to `power_calibration` with `CHECK` constraints in migration `003` (without altering applied `001` or `002` migration files).
    *   Route `/api/v1/calibration`, `/api/v1/live`, `/api/v1/energy`, `/api/v1/energy/temperature-profile`, `/api/v1/metadata`, `/api/v1/settings`, and `sprsun energy` to read active thermal constants from `power_calibration` (with graceful `ApiConfig` / `PowerCalibration` fallback before migration `003` is applied).
    *   Expose validated `PUT /api/v1/calibration` and `sprsun calibration set` (`--set key=value`) so edits take effect immediately on live and historical queries.
*   **Offline-first testing and scoped container deployment:**
    *   Keep default `uv run pytest -v` 100% offline with zero live Modbus or DB connections.
    *   Add `@pytest.mark.integration` tests targeting `sprsun_test` covering migration `003`, RO-pool rejection vs. RW-pool queue/calibration writes, TTL expiration, crash recovery, and atomic claim semantics.
    *   Deploy via scoped rebuild/restart of `poller` and `api` only, leaving `timescaledb` and `weather` running untouched.

---

## Non-Goals

*   **No browser control UI in Phase 4b:** Setpoint edit forms, confirmation modals, calibration editor forms, and audit log tables in `src/sprsun_monitor/api/static/` are deferred to Phase 4c.
*   **No user accounts, passwords, PINs, or session cookies:** The dashboard runs on a trusted local LAN/Tailscale network; safety relies on the kill-switch, allowlist, bounds, and explicit preview/confirm contract.
*   **No automatic A/B verification of `verified: false` registers:** Phase 4b does not bulk-enable unverified registers. Expanding the allowlist happens incrementally by A/B-verifying registers on hardware and updating `config/registers.yaml`.
*   **No multi-register batch transactions across unrelated parameters:** Each queued command targets one logical single-register parameter.
*   **No AI recommendation engine or scheduled automatic setpoint changes:** Automated tuning belongs to Phase 5.
*   **No modifications to applied SQL migrations (`001_initial_schema.sql`, `002_weather_hourly.sql`) or the `weather` container.**

---

## Open Questions

None. See `Alternatives Considered` below for evaluated design trade-offs.

---

## Critical User Journeys (CUJs)

### CUJ 1: Safe Default Lockdown (`SPRSUN_CONTROL_ENABLED=false`)

*   **Given**: Phase 4b is deployed with default configuration (`SPRSUN_CONTROL_ENABLED=false`) on both `api` and `poller`.
*   **When**: An HTTP client calls `POST /api/v1/control/commands` with `dry_run=false` for `heating_setpoint` (`28.5 → 29.0 °C`), or a live command row was queued while `SPRSUN_CONTROL_ENABLED=true` prior to a lockdown restart.
*   **Then**: `api` rejects live enqueue requests with HTTP `403` stating control writes are disabled, and `poller` refuses to transmit any Modbus write PDU (marking any pre-existing live command `rejected_disabled` in `control_commands` and `control_audit_log`). A `dry_run=true` request for the same allowlisted register is permitted (within its separate dry-run hourly budget and isolated active-register index) to exercise validation, encoding, live pre-read, and auditing without emitting a write PDU.

### CUJ 2: Verified Live Setpoint Change via CLI (`sprsun set`)

*   **Given**: `SPRSUN_CONTROL_ENABLED=true` is enabled on `api` and `poller`; `heating_setpoint` (`FC03@1`) is currently `28.5 °C`, `verified: true`, writable, and bounded (`15.0–45.0 °C`, step `0.1`).
*   **When**: The operator runs `sprsun set heating_setpoint 29.0`, inspects the displayed preview (current `28.5 °C` raw `285` → target `29.0 °C` raw `290`, FC06, EEPROM write warning), and confirms.
*   **Then**: The command is enqueued with a `60 s` TTL, `poller` claims it between poll cycles, reads `FC03@1` (`285`), sends a single `FC06` write (`290`, zero write retries), waits `max(delay_ms, post_write_settle_ms)` after the write PDU returns, reads `FC03@1` back (`290`), runs an immediate slow snapshot refresh and flushes `config_snapshots`, then transitions the command to `succeeded` with before/after raw & decoded values in `control_audit_log`. `sprsun set` prints the verified result and exits `0`, and `GET /api/v1/settings` immediately shows `29.0 °C`.

### CUJ 3: No-Op Write Suppression & Unverified / Out-of-Bounds Rejection

*   **Given**: `SPRSUN_CONTROL_ENABLED=true`; `heating_setpoint` is already `29.0 °C`; `cooling_setpoint` (`FC03@2`) is `verified: false`; `rtc_hour` (`FC03@185`) is in group `rtc`.
*   **When**: Requests are submitted to set `heating_setpoint` to `29.0`, `heating_setpoint` to `70.0`, `cooling_setpoint` to `24.0`, and `rtc_hour` to `12`.
*   **Then**: `cooling_setpoint`, `rtc_hour`, and `heating_setpoint=70.0` are rejected synchronously at preview/enqueue with HTTP `422` (or CLI exit `2`) and never enter the Modbus write path. `heating_setpoint=29.0` is flagged `is_noop=true` at preview; if submitted anyway, `poller`'s live pre-read confirms no change, emits zero Modbus write PDUs, and records `skipped_noop` (refreshing `config_snapshots` if the live controller value differed from the stored snapshot).

### CUJ 4: Write Failure, Timeout Ambiguity, and TTL Expiration

*   **Given**: `SPRSUN_CONTROL_ENABLED=true`, and Elfin-EW11 experiences a Wi-Fi timeout during a write PDU or `poller` is temporarily stopped past the command's TTL.
*   **When**: Case A: `FC06` times out with no response; Case B: a command's `expires_at` passes before `poller` claims it.
*   **Then**: In Case A, `poller` performs **zero blind write retries**, reconnects and executes a single read-after-write probe to observe whether the controller actually applied the value, records `failed_ambiguous` (with `post_read_raw` and full transport error detail), skips full 10-block slow refresh if the probe failed or saw no change (or runs a guarded refresh if the probe succeeded and observed `post_read_raw != pre_read_raw`), and continues normal fast polling. In Case B, overdue `queued` rows are marked `expired` (either by `poller` or eagerly on the next `enqueue_command()` for that register) without touching Elfin-EW11.

### CUJ 5: DB-Backed Power & COP Calibration Editing

*   **Given**: Migration `003` has added `estimated_flow_lpm` and `glycol_heat_cap_wh_per_l_k` to `power_calibration`, and the operator adjusts `pump_min_w` or `estimated_flow_lpm` based on clamp-meter / flow measurements.
*   **When**: The operator runs `sprsun calibration set --set pump_min_w=93.0 --set estimated_flow_lpm=15.5 --notes "Measured flow"`, inspects the locally rendered diff computed from `GET /api/v1/calibration`, and confirms.
*   **Then**: `PUT /api/v1/calibration` locks the active row (`FOR UPDATE`), verifies `expected_updated_at` CAS and `confirm=True`, updates the active `power_calibration` row atomically (`updated_at = now()`), and `GET /api/v1/calibration`, `GET /api/v1/metadata`, `GET /api/v1/settings`, `GET /api/v1/live`, `GET /api/v1/energy`, and `GET /api/v1/energy/temperature-profile` immediately reflect the new constants without restarting any container, while all `GET` routes continue executing exclusively on the `default_transaction_read_only=on` pool.

---

## Technical Plan (Architecture)

### 1. System Topology & Single-Link RS485 Ownership

`poller` remains the sole process holding a Modbus TCP connection to Elfin-EW11 (`192.168.0.207:502`), enforced at startup via a dedicated PostgreSQL session advisory lock (`pg_try_advisory_lock`). `api` never imports `modbus/write_gate.py` or opens a Modbus socket, and `sprsun set` / `control` / `calibration` CLI commands talk only to `api` over `httpx` (with `--mock` using the zero-write `MockWritableFW2325Transport` from `modbus/control_protocol.py`, never `write_gate.py`). All write requests flow through PostgreSQL (`control_commands`), where `poller` claims and executes at most one command at a time between poll cycles. `api` keeps its existing `default_transaction_read_only=on` pool for every `GET` endpoint and `POST /api/v1/control/preview`, and adds a 1–2 connection RW pool strictly for `POST /api/v1/control/commands`, `POST /api/v1/control/commands/{command_id}/cancel`, and `PUT /api/v1/calibration`. `timescaledb` and `weather` remain untouched during deployment.

```mermaid
flowchart LR
    CLI["Phase 4b CLI\n(sprsun set / control / calibration\nvia httpx)"]
    UI["Phase 4c UI\n(Deferred)"]
    EW11["Elfin-EW11\n(192.168.0.207:502\nSingle-Client RS485)"]

    subgraph Compose["Docker Compose (sprsun_net)"]
        subgraph API["api container (sprsun serve)"]
            RO["RO Pool (1-6 conns)\n(default_transaction_read_only=on)\nGET routes + POST /control/preview"]
            RW["RW Pool (1-2 conns)\n(timeout=5000ms)\n/commands, /cancel, PUT /calibration"]
        end

        DB[("timescaledb\ntelemetry_fast, config_snapshots\npower_calibration [+2 cols]\ncontrol_commands [new]\ncontrol_audit_log [new]")]

        subgraph POLLER["poller container (sprsun poll)"]
            LOOP["TwoTierPoller\n(leader advisory lock,\n25s fast / 900s slow / 1s queue,\n1-slot pending completion)"]
            GATE["ControlledModbusClient\n(modbus/write_gate.py\nFC05/FC06 only, 0 write retries)"]
        end

        WEATHER["weather container\n(UNCHANGED)"]
    end

    CLI -->|"HTTP JSON\n(--api-url)"| API
    UI -.->|"HTTP JSON\n(Phase 4c)"| API
    RO -->|"SELECT only"| DB
    RW -->|"SELECT/INSERT/UPDATE\n(queue + calibration)"| DB
    LOOP -->|"Migration 003 +\nleader lock / claim / audit / flush"| DB
    LOOP --> GATE
    GATE <-->|"FC01-FC04 reads +\ngated FC05/FC06 writes"| EW11
    WEATHER -->|"UPSERT weather_hourly"| DB
```

### 2. Configuration & Kill-Switch (`ControlConfig`)

Add `ControlConfig(BaseSettings)` in `src/sprsun_monitor/config.py` (`env_prefix="SPRSUN_CONTROL_"`, `env_file=".env"`) exposing strictly three environment-configurable settings:

| Env Var | Field | Default | Bounds | Purpose |
| :--- | :--- | :---: | :---: | :--- |
| `SPRSUN_CONTROL_ENABLED` | `enabled` | `false` | bool | Global kill-switch checked independently in `api` (live enqueue) and `poller` (live execution). |
| `SPRSUN_CONTROL_MAX_WRITES_PER_HOUR` | `max_writes_per_hour` | `30` | `1..500` | Rolling 1-hour EEPROM live write budget enforced in both `api` and `poller`. |
| `SPRSUN_CONTROL_POST_WRITE_SETTLE_MS` | `post_write_settle_ms` | `250` | `0..5000` | Minimum post-write settle wait before read-after-write verification (effective wait `max(delay_ms, post_write_settle_ms)` after write completion); tunable during live smoke checks without rebuilding images. |

Operational queue, advisory-lock, and pool parameters are fixed module constants (reusing `DatabaseConfig.statement_timeout_ms` = `5000 ms` and `ApiConfig.pool_timeout_s` = `2.5 s` for `api`'s RW pool):

*   `MIN_COMMAND_TTL_S = 10`, `DEFAULT_COMMAND_TTL_S = 60`, `MAX_COMMAND_TTL_S = 300`
*   `QUEUE_POLL_INTERVAL_S = 1.0`
*   `MAX_DRY_RUNS_PER_HOUR = 60` (separate rolling 1-hour cap on `dry_run=true` enqueues)
*   `RW_POOL_MIN_SIZE = 1`, `RW_POOL_MAX_SIZE = 2`
*   `POLLER_LEADER_LOCK_KEY = 0x53505253_00040001` (distinct from `_MIGRATION_LOCK_KEY = 0x53505253_00020001`)
*   `CONTROL_ENQUEUE_LOCK_KEY = 0x53505253_00040002` (transaction-scoped lock serializing rolling rate-budget checks inside `enqueue_command()`)

Add a small `CliConfig(BaseSettings)` (`env_prefix="SPRSUN_"`, `env_file=".env"`) with `api_url: str = "http://127.0.0.1:8080"` so `SPRSUN_API_URL` is loaded consistently from both `.env` and process environment variables (since `typer.Option(envvar=...)` ignores `.env`).

`ApiConfig` retains `estimated_flow_lpm` (`16.5`) and `glycol_heat_cap_wh_per_l_k` (`1.07`) strictly as fallback defaults when migration `003` has not yet been applied or the DB is unreachable on `/api/v1/metadata`.

### 3. Declarative Allowlist (`write_policy`) & Value Encoding

#### 3.1 Schema Rules (`src/sprsun_monitor/registers/schema.py`)

Add `WritePolicy(BaseModel)` as an optional field (`write_policy: WritePolicy | None = None`) on `RegisterDef` with fields: `enabled: bool = False`, `min_value: float | None = None`, `max_value: float | None = None`, `step: float | None = None`, `allowed_values: list[int] | None = None`, `side_effect_note: str | None = None`.

A `model_validator` on `RegisterDef` enforces hard invariants whenever `write_policy` is present with `enabled=True` (failing closed in `sprsun validate` and at startup):

1.  `verified` must be `True`.
2.  `poll_tier` must be `PollTier.SLOW`.
3.  `fc` must be `FunctionCode.COILS` (`1`) or `FunctionCode.HOLDING_REGISTERS` (`3`).
4.  `register_count` must be `1` (structurally blocks `uint32`, `int32`, and `float32` / `FC16`).
5.  `group` must not be `"rtc"` or `"metadata"`, and if `fc == 3`, `address` must not be in `182..187` or `325..329`.
6.  Type-specific bounds:
    *   `DataType.BOOL` (`FC01`): `min_value`, `max_value`, `step`, and `allowed_values` must all be `None`.
    *   `DataType.INT16` / `DataType.UINT16` (`FC03`): `reg.scale > 0` required; `min_value`, `max_value`, and `step` are required (`min_value <= max_value`, `step > 0`), `allowed_values` must be `None`; `(min_value - offset) / scale`, `(max_value - offset) / scale`, and `step / scale` must each satisfy `abs(x - round(x)) <= 1e-6` with `round(step / scale) >= 1`; the rounded raw min/max integers must fall within signed `int16` (`-32768..32767`) or `uint16` (`0..65535`).
    *   `DataType.ENUM` (`FC03`): `allowed_values` is required and non-empty, every entry must exist in `enum_values`, and `min_value`/`max_value`/`step` must be `None`.
    *   `DataType.BITMASK`: cannot be enabled for direct writes.

A `model_validator` on `RegisterMap` verifies that every register with `reg.is_writable` is covered (`block.fc == reg.fc and block.start <= reg.address < block.start + block.count`) by at least one `PollTier.SLOW` `RawBlockDef`, preventing runtime `409` failures from uncaptured slow addresses.

Expose `@property def is_writable(self) -> bool` on `RegisterDef` and `writable_registers(self) -> list[RegisterDef]` on `RegisterMap`.

#### 3.2 Initial Phase 4b Allowlist in `config/registers.yaml`

Of the 31 `verified: true` slow-tier entries currently in `config/registers.yaml`:

*   **Permanently excluded (7):** `rtc_hour` (`185`), `rtc_minute` (`186`), `fw_code_1..3` (`325..327`), `fw_version` (`328`), `fw_subversion` (`329`).
*   **Deferred / `write_policy` omitted (3):**
    *   `work_mode` (`FC03@0`, enum): remaining mode integers unconfirmed on panel.
    *   `pump_work_mode` (`FC03@11`, enum): label for value `1` (`Interval` vs `Demand`) unconfirmed.
    *   `antilegionella_temp_setpoint` (`FC03@471..472`, `float32`, 2 registers): deferred until `FC16` is live-tested on Carel FW 2325.
*   **Enabled in Phase 4b (21 single-register `FC05`/`FC06` entries):**
    *   8 `FC01` coils (`FC05`): `chassis_crank_heater_enable` (`1`), `auto_start_enable` (`2`), `timezone_onoff_enable` (`38`), `timezone_setpoint_enable` (`39`), `unit_power_on` (`40`, `side_effect_note`: stops/starts compressor and transitions `FC03@217` `1 <-> 6`), `pump_auto_enable` (`47`, `side_effect_note`: boiler-room pump is fixed 3-speed AC; keep disabled unless hardware changes), `amb_temp_switch_enable` (`52`, `side_effect_note`: enabling switches `work_mode` `FC03@0` `1 -> 4`), `antilegionella_enable` (`109`).
    *   13 `FC03` holding registers (`FC06`):
        *   `heating_setpoint` (`1`): `min: 15.0, max: 45.0, step: 0.1` (`°C`).
        *   `eco_heat_y1_temp` (`291`): `min: 15.0, max: 50.0, step: 0.1` (`°C`).
        *   `eco_hot_water_y4_temp` (`338`): `min: 20.0, max: 55.0, step: 0.1` (`°C`).
        *   `timer1_tue_on_hour` (`220`), `timer2_mon_on_hour` (`432`), `timer2_fri_on_hour` (`440`), `timer2_mon_off_hour` (`446`): `min: 0, max: 23, step: 1` (`h`).
        *   `tz1_cooling_temp` (`246`), `tz1_heating_temp` (`248`), `tz1_tank_temp` (`249`), `tz2_cooling_temp` (`250`), `tz2_heating_temp` (`252`), `tz2_tank_temp` (`253`): `min: -10.0, max: 50.0, step: 0.1` (`°C`, `side_effect_note`: `C105`/`C106` start times are not mapped over Modbus; verify panel schedule before changing).

#### 3.3 Pure Wire Encoder & Strict Raw Comparison (`src/sprsun_monitor/registers/codec.py`)

*   `encode_register_value(reg: RegisterDef, value: bool | int | float) -> int | bool`:
    *   Rejects any register where `not reg.is_writable` with `ValueError`.
    *   For `DataType.BOOL`: requires `isinstance(value, bool)`; returns `value` (`FC05`).
    *   For `DataType.INT16` / `DataType.UINT16`: rejects `bool`, requires finite `int | float`, enforces `min_value <= value <= max_value`, enforces step alignment (`abs((value - min_value) / step - round((value - min_value) / step)) <= 1e-6`), computes signed/unsigned integer `raw_int = round((value - reg.offset) / reg.scale)`, validates exact round-trip against `decode_register`, and masks `int16` to unsigned 16-bit wire integer (`raw_int & 0xFFFF`).
    *   For `DataType.ENUM`: API values are integer codes only (`isinstance(value, int) and not isinstance(value, bool)` and `value in write_policy.allowed_values`).
*   `parse_cli_value(data_type: DataType, raw_text: str, *, enum_values: dict[int, str] | None = None) -> bool | int | float`: parses `true/false/on/off/1/0` for `BOOL`, numeric strings for `INT16`/`UINT16`, and integer codes or case-insensitive `enum_values` labels for `ENUM`. Accepts `DataType` directly so it works with both a local `RegisterDef` and an `AllowlistItem` fetched from `GET /api/v1/control/status`.
*   `raw_values_equal(a: int | bool, b: int | bool) -> bool`: enforces `isinstance(a, bool) is isinstance(b, bool) and a == b` so Python's `True == 1` / `False == 0` never causes cross-type matches during CAS or no-op checks.

### 4. Database Schema — Migration `003_control_and_calibration.sql`

Migration `003` is strictly additive and transactional (applied by `MigrationRunner` under its existing advisory lock). `001_initial_schema.sql` and `002_weather_hourly.sql` remain unmodified. No `calibration_audit_log` table is created; `power_calibration` edits rely on `expected_updated_at` CAS and `notes`.

```sql
-- 1. Extend power_calibration with COP thermal constants
ALTER TABLE power_calibration
    ADD COLUMN IF NOT EXISTS estimated_flow_lpm DOUBLE PRECISION NOT NULL DEFAULT 16.5
        CHECK (estimated_flow_lpm > 0 AND estimated_flow_lpm <= 200),
    ADD COLUMN IF NOT EXISTS glycol_heat_cap_wh_per_l_k DOUBLE PRECISION NOT NULL DEFAULT 1.07
        CHECK (glycol_heat_cap_wh_per_l_k > 0.5 AND glycol_heat_cap_wh_per_l_k <= 1.5);

-- 2. Single-owner RS485 write command queue & execution record
CREATE TABLE IF NOT EXISTS control_commands (
    id BIGSERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    claimed_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    register_key TEXT NOT NULL,
    fc SMALLINT NOT NULL CHECK (fc IN (1, 3)),
    address INTEGER NOT NULL CHECK (address >= 0 AND address <= 65535),
    write_fc SMALLINT NOT NULL CHECK (write_fc IN (5, 6)),
    target_value JSONB NOT NULL,
    target_raw JSONB NOT NULL,
    expected_current_raw JSONB NOT NULL,
    pre_read_raw JSONB,
    post_read_raw JSONB,
    dry_run BOOLEAN NOT NULL DEFAULT FALSE,
    source TEXT NOT NULL DEFAULT 'api',
    reason TEXT,
    status TEXT NOT NULL CHECK (status IN (
        'queued', 'executing',
        'succeeded', 'dry_run_ok', 'skipped_noop',
        'cancelled', 'expired', 'rejected_disabled', 'rejected_rate_limit',
        'failed_stale_state', 'failed_validation', 'failed_modbus',
        'failed_verify_mismatch', 'failed_ambiguous', 'failed_interrupted'
    )),
    error_code INTEGER,
    error_message TEXT,
    write_latency_ms DOUBLE PRECISION,
    verify_latency_ms DOUBLE PRECISION
);

-- Isolated active-register uniqueness: dry runs never block live writes
CREATE UNIQUE INDEX IF NOT EXISTS uq_control_commands_active_live_register
    ON control_commands (register_key)
    WHERE NOT dry_run AND status IN ('queued', 'executing');

CREATE UNIQUE INDEX IF NOT EXISTS uq_control_commands_active_dry_run_register
    ON control_commands (register_key)
    WHERE dry_run AND status IN ('queued', 'executing');

CREATE INDEX IF NOT EXISTS idx_control_commands_queued
    ON control_commands (created_at ASC, id ASC)
    WHERE status = 'queued';

CREATE INDEX IF NOT EXISTS idx_control_commands_created_desc
    ON control_commands (created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_control_commands_live_rate
    ON control_commands ((COALESCE(completed_at, created_at)) DESC)
    WHERE NOT dry_run AND status IN (
        'queued', 'executing', 'succeeded', 'failed_verify_mismatch', 'failed_ambiguous'
    );

CREATE INDEX IF NOT EXISTS idx_control_commands_dry_run_rate
    ON control_commands (created_at DESC)
    WHERE dry_run;

-- 3. Immutable append-only control state-transition audit log
CREATE TABLE IF NOT EXISTS control_audit_log (
    id BIGSERIAL PRIMARY KEY,
    ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    command_id BIGINT NOT NULL REFERENCES control_commands(id) ON DELETE RESTRICT,
    event_type TEXT NOT NULL CHECK (event_type IN (
        'enqueued', 'claimed',
        'succeeded', 'dry_run_ok', 'skipped_noop',
        'cancelled', 'expired', 'rejected_disabled', 'rejected_rate_limit',
        'failed_stale_state', 'failed_validation', 'failed_modbus',
        'failed_verify_mismatch', 'failed_ambiguous', 'failed_interrupted'
    )),
    register_key TEXT NOT NULL,
    fc SMALLINT NOT NULL CHECK (fc IN (1, 3)),
    address INTEGER NOT NULL CHECK (address >= 0 AND address <= 65535),
    dry_run BOOLEAN NOT NULL,
    source TEXT NOT NULL,
    before_raw JSONB,
    target_raw JSONB,
    after_raw JSONB,
    details JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_control_audit_log_ts_desc
    ON control_audit_log (ts DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_control_audit_log_command_id
    ON control_audit_log (command_id, id ASC);
```

*   `source` omits a `CHECK (source IN ('api', 'cli'))` constraint so Phase 5 recommendations (e.g., `source='recommender'`) require no schema migration.
*   **Nullable `JSONB` encoding invariant:** All repository SQL bindings for nullable `JSONB` columns (`pre_read_raw`, `post_read_raw`, `before_raw`, `after_raw`) must pass `Jsonb(val) if val is not None else None` (because `psycopg` v3 `Jsonb(None)` serializes SQL JSON `'null'` instead of SQL `NULL`).
*   **Canonical `control_audit_log` payload mapping:**
    *   `enqueued`, `claimed`, `cancelled`, `expired`, `rejected_disabled`, `rejected_rate_limit`, `failed_validation`, `failed_interrupted`: `before_raw = expected_current_raw`, `target_raw = target_raw`, `after_raw = None`.
    *   `skipped_noop`, `dry_run_ok`, `failed_stale_state`, `failed_modbus`: `before_raw = pre_read_raw` (or `expected_current_raw` if pre-read failed), `target_raw = target_raw`, `after_raw = None`.
    *   `succeeded`, `failed_verify_mismatch`, `failed_ambiguous`: `before_raw = pre_read_raw`, `target_raw = target_raw`, `after_raw = post_read_raw`.
    *   Canonical `details JSONB` keys: `client_host`, `reason`, `error_code`, `error_message`, `write_latency_ms`, `verify_latency_ms`, `snapshot_refreshed`, `drift_detected`.

### 5. Quarantined Modbus Write Gate & Zero-Write Control Protocol

Split the write contract across two modules so offline mocks and CLI tools never import Modbus write code:

1.  **Zero-write control protocol & mock (`src/sprsun_monitor/modbus/control_protocol.py`):**
    *   Contains **zero** `pymodbus` write symbols.
    *   Defines `WriteOutcomeStatus` (`Literal["succeeded", "dry_run_ok", "skipped_noop", "rejected_disabled", "failed_stale_state", "failed_validation", "failed_modbus", "failed_verify_mismatch", "failed_ambiguous"]`), `WriteExecutionResult(BaseModel)` (`status`, `pre_read_raw`, `post_read_raw`, `error_code`, `error_message`, `write_latency_ms`, `verify_latency_ms`), and `@runtime_checkable class ControlledWriteTransport(ReadOnlyTransport, Protocol)` exposing `execute_gated_write(...)`.
    *   Defines shared pure orchestration helper `run_gated_write_sequence(...)` parameterized by callbacks for read, single-shot raw write, reconnect, `clock`, and `sleep_fn` so `ControlledModbusClient` and `MockWritableFW2325Transport` share the exact same 8-step state machine with zero logic duplication and deterministic fake-clock tests.
    *   Defines `MockWritableFW2325Transport(MockFW2325Transport)` implementing `ControlledWriteTransport`. In `MockWritableFW2325Transport.__init__`, override `_holding[0] = 1` (`work_mode=Heating`), `_holding[1] = 285` (`heating_setpoint=28.5 °C`, inside `15.0..45.0 °C`), and `_coils[40] = True` (`unit_power_on=ON`) **without modifying `MockFW2325Transport`** (preserving `tests/test_poller_service.py`). Supports fault-injection flags (`fail_pre_read`, `fail_write_timeout`, `fail_write_exception_code`, `clamp_value`, `drift_before_write`, `fail_post_read`).
2.  **Quarantined live write gate (`src/sprsun_monitor/modbus/write_gate.py`):**
    *   The **only** file in `src/` permitted to reference `write_coil` and `write_register` (`write_coils`, `write_registers`, `mask_write_register`, `readwrite_registers`, and write PDU classes remain globally banned everywhere, including inside `write_gate.py`). Do **not** re-export from `src/sprsun_monitor/modbus/__init__.py`.
    *   `ReadOnlyModbusClient` and `ReadOnlyTransport` in `modbus/client.py` remain strictly read-only (`FC01`–`FC04`) with zero changes. `ReadOnlyModbusClient` constructs `ModbusTcpClient(..., retries=0)`; application-level `read_with_retry` (`retries = 1`) applies strictly to read batches, never writes.
    *   `ControlledModbusClient(ReadOnlyModbusClient)` subclasses `ReadOnlyModbusClient` so `poller` shares **one** TCP socket and **one** monotonic `delay_ms` throttle across fast polling, slow snapshots, and gated writes. It exposes **no public raw write methods**; its sole control entrypoint is `execute_gated_write(...)` delegating to `run_gated_write_sequence(...)`.

**8-step sequence inside `run_gated_write_sequence(...)`:**
1.  **Structural validation:** Verify `reg.is_writable`, `reg.register_count == 1`, and strict wire-type match (`FC01` requires `bool`; `FC03` requires non-bool `int` in `0..65535` for both `target_raw` and `expected_current_raw`). Fail closed with `failed_validation`.
2.  **Kill-switch check:** If `not dry_run and not control_enabled`, return `rejected_disabled` immediately (zero Modbus traffic).
3.  **Live pre-read:** Call `read_fc(reg.fc, reg.address, 1)` (respecting `delay_ms`). On error, close/reconnect once (sleep `delay_ms`; if `connect()` returns `False`, return `failed_modbus`) and retry the **read** once (never a write); if it still fails, return `failed_modbus`.
4.  **No-op suppression:** If `raw_values_equal(pre_read_raw, target_raw)`, return `skipped_noop` (zero write PDUs; EEPROM untouched).
5.  **End-to-end CAS:** If `not raw_values_equal(pre_read_raw, expected_current_raw)`, return `failed_stale_state` (zero write PDUs).
6.  **Dry-run stop:** If `dry_run` is `True`, return `dry_run_ok` with `pre_read_raw` and `target_raw` (zero write PDUs).
7.  **Single write PDU (zero blind retries):** Acquire bus throttle (`self._throttle()`) and invoke `self._client.write_coil(address=reg.address, value=bool(target_raw), device_id=self.unit_id)` (`FC05`) or `self._client.write_register(address=reg.address, value=int(target_raw), device_id=self.unit_id)` (`FC06`) **exactly once** (`pymodbus >= 3.10` `device_id=`), catching `(ModbusException, OSError, TimeoutError)` and updating `self._last_request_at = self._clock()` on return:
    *   Modbus exception response (`response.isError()`): record `error_code` / `error_message` and return `failed_modbus`. Do not retry.
    *   Transport timeout / exception / `None` response: do **not** retry the write. Close/reconnect (`self.close()`, sleep `max(delay_ms, post_write_settle_ms) / 1000.0`, if `self.connect()` succeeds run one `read_fc` probe so `post_read_raw` records whether the controller applied the value), then return `failed_ambiguous`.
8.  **Read-after-write verification:** Sleep `post_write_settle_ms / 1000.0`, then call `self.read_fc(reg.fc, reg.address, 1)` (because `_last_request_at` was updated at write completion, effective wait is `max(delay_ms, post_write_settle_ms)`). If this safe read fails, close/reconnect once and retry the **read** once (never retrying the write PDU):
    *   If post-read still fails: return `failed_ambiguous`.
    *   If `not raw_values_equal(post_read_raw, target_raw)`: return `failed_verify_mismatch`.
    *   If `raw_values_equal(post_read_raw, target_raw)`: return `succeeded`.

### 6. Poller Command Queue Loop & State Machine (`src/sprsun_monitor/poller/service.py`)

```mermaid
stateDiagram-v2
    [*] --> queued: POST /api/v1/control/commands
    queued --> cancelled: POST .../cancel
    queued --> expired: expires_at <= now_utc
    queued --> executing: poller atomic claim
    executing --> rejected_disabled: control_enabled=false & !dry_run
    executing --> rejected_rate_limit: live write budget exceeded
    executing --> failed_validation: allowlist/wire mismatch
    executing --> skipped_noop: live pre_read == target_raw
    executing --> failed_stale_state: live pre_read != expected_current_raw
    executing --> dry_run_ok: dry_run=true
    executing --> failed_modbus: pre-read error or Modbus exception
    executing --> failed_ambiguous: write timeout or post-read error
    executing --> failed_verify_mismatch: post_read != target_raw
    executing --> succeeded: write ACK + post_read == target_raw
    executing --> failed_interrupted: poller startup crash recovery
```

*   **Default config isolation:** When `TwoTierPoller(..., control_cfg=None)`, default to `ControlConfig(_env_file=None, enabled=False)` so offline tests never leak a developer's local `.env`.
*   **Single-leader advisory lock & unconditional startup recovery:**
    *   Define `@runtime_checkable class ControlQueueSink(Protocol)` on `poller/service.py` so `isinstance(repository, ControlQueueSink)` works cleanly while Phase 2 minimal fakes remain compatible.
    *   In `TwoTierPoller.startup()`, when `isinstance(repository, ControlQueueSink)`:
        1.  Apply migrations (`repository.migrate()`, retrying `StorageUnavailableError` with bounded backoff).
        2.  Acquire `pg_try_advisory_lock(POLLER_LEADER_LOCK_KEY)` on a **dedicated long-lived PostgreSQL connection** (`_leader_conn`, never borrowed from transient pool checkouts). Retry transient `StorageUnavailableError` with bounded backoff; if `pg_try_advisory_lock` returns `False`, close `_leader_conn` and raise `RuntimeError` immediately so two pollers never contend on Elfin-EW11.
        3.  Unconditionally transition **all** existing `status = 'executing'` rows to `'failed_interrupted'` (appending `'failed_interrupted'` audit events), retrying transient `StorageUnavailableError` rather than swallowing it. Under the leader lock, any pre-existing `'executing'` row is orphaned from a prior crash or restart.
    *   **Reconnect & anti-split-brain:** `ensure_leader_lock()` checks `_leader_conn` liveness with `SELECT 1` (never re-calling `pg_try_advisory_lock` on an already-locked session, because PostgreSQL session locks are re-entrant). Only if `_leader_conn` is closed or `SELECT 1` fails does it reconnect and re-acquire `pg_try_advisory_lock(POLLER_LEADER_LOCK_KEY)`. If re-acquisition returns `False` (another `poller` became leader), close `_leader_conn`, call `self.request_stop()`, and abort before running any control step or fast/slow Elfin-EW11 poll cycle.
    *   **Clean shutdown:** Add `TwoTierPoller.close()` (releasing `_leader_conn` via `repository.release_leader_lock()`), called from `run_forever()` / `run_once()` `finally:` blocks and from `StorageRepository.close()`.
*   **1-slot pending-completion & pending-slow-refresh state:**
    *   `self._pending_completion: PendingCommandCompletion | None = None`: if `complete_command()` raises `StorageUnavailableError`, retain the completion and retry at the start of every subsequent `run_control_step()` — flushing `self.flush(force=True)` (`_snapshot_buffer`) **before** `complete_command()` so `config_snapshots` still precedes terminal completion, and never calling `claim_next_command()` while `self._pending_completion is not None`.
    *   `self._slow_refresh_pending: bool = False`: if Step 8's post-write `run_slow_cycle()` fails (`error_count > 0`) or `flush(force=True)` fails, set `self._slow_refresh_pending = True` so subsequent queue ticks retry refreshing `config_snapshots` instead of leaving `/preview` stale for 15 minutes.
    *   Promote `self._next_slow` to an instance attribute on `TwoTierPoller` and expose a public `last_blocks` property on `SlowSnapshotTracker` (`poller/snapshot.py`).
*   **Inter-cycle queue polling (`run_control_step()`):**
    *   If `not isinstance(transport, ControlledWriteTransport)` or `not isinstance(repository, ControlQueueSink)`, `run_control_step()` returns `None` immediately (fail-closed).
    *   In `TwoTierPoller.run_forever()`, schedule `next_queue_check` at `QUEUE_POLL_INTERVAL_S = 1.0 s` and bound loop sleep to `min(0.5, max(0.01, min(next_fast - now_mono, next_queue_check - now_mono)))`.
    *   Each `run_control_step()` executes at most **one** command:
        1.  Verify leader lock (`ensure_leader_lock()`); if leadership was lost (`False`), stop the poller and return.
        2.  If `self._pending_completion is not None`: flush `self.flush(force=True)` then retry `complete_command()`; return without claiming new work if DB is still unavailable.
        3.  If `self._slow_refresh_pending`: attempt `run_slow_cycle()` + `flush(force=True)` (clearing the flag and resetting `self._next_slow` on success).
        4.  Expire overdue `queued` commands (`expires_at <= now_utc`, appending `'expired'` audit rows).
        5.  Claim oldest `queued` command (`FOR UPDATE SKIP LOCKED`, set `status='executing'`, `claimed_at=now_utc`, append `'claimed'` audit row).
        6.  Look up `RegisterDef` in `reg_map`. If missing or `not reg.is_writable`, complete as `failed_validation`.
        7.  If `not cmd.dry_run`: check `control_cfg.enabled` (`rejected_disabled` if `False`) and check `repository.count_recent_live_writes(now_utc - timedelta(hours=1), exclude_command_id=cmd.id, include_queued=False) >= control_cfg.max_writes_per_hour` (`rejected_rate_limit` if exceeded). Excluding `cmd.id` and `'queued'` rows prevents the currently claimed command from self-counting or being blocked by waiting queued rows.
        8.  Invoke `transport.execute_gated_write(...)`.
        9.  **Ordered slow-snapshot refresh & drift self-heal (BEFORE `complete_command()`):**
            *   Compare `pre_read_raw` (and `post_read_raw` on `failed_ambiguous`) against the in-memory baseline from `build_address_lookup(self._snapshot_tracker.last_blocks, reg_map)`.
            *   Trigger refresh when: `status in ('succeeded', 'failed_verify_mismatch')`, OR (`status == 'failed_ambiguous'` and `post_read_raw is not None` and `not raw_values_equal(post_read_raw, pre_read_raw)`), OR (`pre_read_raw is not None` and `pre_read_raw` differs from the stored `last_blocks` value, covering `failed_stale_state`, `skipped_noop`, and `dry_run_ok` panel drift). Skip immediate refresh on `failed_ambiguous` when the reconnect probe failed or observed no mutation.
            *   Run `self.run_slow_cycle()` + `self.flush(force=True)` inside `try/except`: on success reset `self._next_slow = self._clock() + self._cfg.slow_interval_s` and set `snapshot_refreshed = True`; on failure set `self._slow_refresh_pending = True` (never trapping the row in `'executing'`).
        10. Call `repository.complete_command(...)` (updating `control_commands` + appending terminal `control_audit_log` row with `snapshot_refreshed` and `drift_detected` in `details`); on `StorageUnavailableError`, store in `self._pending_completion`.

### 7. HTTP API Contracts & Dual DB Pool Split (`src/sprsun_monitor/api/`)

#### 7.1 RO vs. RW Connection Pool Isolation (`api/app.py`, `storage/control_repository.py`)

*   `app.state.repo` (`ReadOnlyStorageRepository`) stays bound to the existing `ro_pool` (`-c default_transaction_read_only=on -c statement_timeout=15000`). Every `GET` endpoint plus `POST /api/v1/control/preview` uses `app.state.repo` exclusively.
*   `app.state.write_repo` (`ControlWriteRepository` in `src/sprsun_monitor/storage/control_repository.py`) uses a dedicated 1–2 connection `rw_pool` (`min_size=1`, `max_size=2`, `timeout=api_cfg.pool_timeout_s`, `-c statement_timeout=<db_cfg.statement_timeout_ms>`). It exposes strictly three transactional write methods: `enqueue_command(...)`, `cancel_command(...)`, and `update_active_calibration(...)`. Shared row-mapper and overdue-expiry SQL helpers live in `storage/repository.py` and are reused across repositories.
*   **Offline test wiring:** In `create_app()`, `lifespan` opens `ro_pool` and `rw_pool` **only** when `repo is None and write_repo is None`. Existing offline tests passing `create_app(repo=FakeReadRepository())` without `write_repo` open zero DB connections; mutation routes return HTTP `503` if `app.state.write_repo is None`.
*   **Pre-migration `003` graceful fallback:**
    *   `ReadOnlyStorageRepository` catches `psycopg.errors.UndefinedTable` **inside** each `_op(conn)` callback (around the `control_commands` / `control_audit_log` query specifically—not around `poll_diagnostics` in `get_control_queue_summary`, so `latest_fast_diag` and `poller_alive` still populate pre-003): `GET /api/v1/control/status` returns `200` with `pending_count=0, writes_last_hour=0, dry_runs_last_hour=0`; `GET /api/v1/control/commands` and `/api/v1/control/audit` return `200` with `items: []`; `GET /api/v1/control/commands/{command_id}` returns `404`.
    *   `_fetch_active_calibration(conn)` catches `psycopg.errors.UndefinedColumn` safely (using autocommit or a savepoint `conn.transaction()` so outer transactions never abort) and falls back to `PowerCalibration` defaults (`16.5` / `1.07`).
    *   Mutation endpoints raise `ControlSchemaNotReadyError` -> HTTP `503` (`"Migration 003 not applied yet"`).
*   **Shared snapshot address lookup:** Extract `build_address_lookup(blocks: Mapping[str, Sequence[int | bool]], reg_map: RegisterMap) -> tuple[dict[tuple[FunctionCode, int], int | bool], list[str]]` (returning `(address_lookup, missing_slow_block_keys)`) into `src/sprsun_monitor/poller/snapshot.py`, reused by `api/settings.py`, `POST /api/v1/control/preview`, `ControlWriteRepository.enqueue_command()`, and `TwoTierPoller.run_control_step()`.

#### 7.2 Control Endpoints & Exact Wire Schemas (`api/control_routes.py`, `api/schemas.py`)

| Method & Path | Pool | Request / Query | Response & Status Codes |
| :--- | :---: | :--- | :--- |
| `GET /api/v1/control/status` | RO | — | `200`: `ControlStatusResponse` |
| `POST /api/v1/control/preview` | RO | `ControlPreviewRequest` | `200`: `ControlPreviewResponse`; `422` invalid/unallowlisted; `409` missing baseline snapshot block |
| `POST /api/v1/control/commands` | RW | `ControlCommandCreateRequest` | `201`: `ControlCommandItem`; `422` validation/`confirm!=true` (checked **before** `403`); `403` live write while `control_enabled=false`; `409` snapshot CAS mismatch, missing snapshot, or active duplicate in same `dry_run` lane; `429` rolling 1-hour live or dry-run budget exceeded; `503` schema not ready |
| `GET /api/v1/control/commands` | RO | `limit=30 (1..200)`, `status: CommandStatus \| None`, `register_key: str \| None` | `200`: `ControlCommandsListResponse` (`{ items: list[ControlCommandItem] }`); `422` invalid `status` |
| `GET /api/v1/control/commands/{command_id}` | RO | — | `200`: `ControlCommandDetailResponse`; `404` unknown id |
| `POST /api/v1/control/commands/{command_id}/cancel` | RW | — | `200`: `ControlCommandItem` (`status="cancelled"`); `404` unknown id; `409` already executing or terminal; `503` schema not ready |
| `GET /api/v1/control/audit` | RO | `limit=50 (1..500)`, `register_key: str \| None`, `event_type: AuditEventType \| None` | `200`: `ControlAuditListResponse` (`{ items: list[ControlAuditItem] }`); `422` invalid `event_type` |

**Canonical Pydantic contracts (`api/schemas.py`):**

*   `WritePolicySchema`: `{ enabled: bool, min_value: float | None, max_value: float | None, step: float | None, allowed_values: list[int] | None, side_effect_note: str | None }`
*   `AllowlistItem`: `{ register_key: str, name: str, fc: int, address: int, write_fc: Literal[5, 6], data_type: str, unit: str | None, scale: float, offset: float, enum_values: dict[int, str] | None, write_policy: WritePolicySchema }` (ordered in `reg_map.writable_registers()` YAML order)
*   `ControlStatusResponse`: `{ control_enabled: bool, poller_alive: bool, latest_fast_age_s: float | None, pending_count: int, writes_last_hour: int, max_writes_per_hour: int, dry_runs_last_hour: int, max_dry_runs_per_hour: int, allowlist: list[AllowlistItem] }`
    *   `latest_fast_age_s = max(0.0, (now_utc - latest_fast_diag.ts).total_seconds())` from `poll_diagnostics WHERE tier = 'fast'` (or `None` if no fast diagnostic row exists).
    *   `poller_alive = latest_fast_diag is not None and latest_fast_diag.ok and latest_fast_age_s <= api_cfg.stale_threshold_s` (`90.0 s`).
    *   `pending_count` counts `status = 'queued' AND expires_at > now_utc`.
*   `ControlPreviewRequest`: `{ register_key: str, value: StrictBool | StrictInt | StrictFloat, dry_run: bool = False }`
*   `ControlPreviewResponse`: `{ register_key: str, name: str, fc: int, address: int, write_fc: Literal[5, 6], unit: str | None, current_raw: bool | int, current_value: bool | int | float | str | None, target_raw: bool | int, target_value: bool | int | float, is_noop: bool, dry_run: bool, control_enabled: bool, can_execute: bool, expected_current_raw: bool | int, snapshot_ts: datetime, snapshot_age_s: float, warnings: list[str] }`
    *   Reads latest `config_snapshots` via `ReadOnlyStorageRepository.fetch_latest_config_snapshot()` and `build_address_lookup(...)`.
    *   `can_execute = (dry_run or control_enabled) and (dry_run or not is_noop) and (dry_runs_last_hour < MAX_DRY_RUNS_PER_HOUR if dry_run else writes_last_hour < max_writes_per_hour) and not has_active_command_in_lane`.
    *   `warnings` emits messages for: EEPROM write notice (`not dry_run and not is_noop`), `reg.write_policy.side_effect_note`, `snapshot_age_s > 900`, `not poller_alive`, `not control_enabled`, `is_noop`, `has_active_command_in_lane`, and hourly budget exhaustion.
*   `ControlCommandCreateRequest`: `{ register_key: str, value: StrictBool | StrictInt | StrictFloat, expected_current_raw: StrictBool | StrictInt, confirm: Literal[True], dry_run: bool = False, ttl_s: int | None = Field(default=None, ge=10, le=300), source: str = Field(default="api", min_length=1, max_length=32), reason: str | None = Field(default=None, max_length=500) }` (defaults `ttl_s` to `60`; validates strict `bool` vs `int` type of `expected_current_raw` against `reg.fc`).
*   `ControlCommandItem`: `{ id: int, created_at: datetime, expires_at: datetime, claimed_at: datetime | None, completed_at: datetime | None, register_key: str, fc: int, address: int, write_fc: int, target_value: bool | int | float, target_raw: bool | int, expected_current_raw: bool | int, pre_read_raw: bool | int | None, post_read_raw: bool | int | None, dry_run: bool, source: str, reason: str | None, status: CommandStatus, error_code: int | None, error_message: str | None, write_latency_ms: float | None, verify_latency_ms: float | None }`
*   `ControlAuditItem`: `{ id: int, ts: datetime, command_id: int, event_type: AuditEventType, register_key: str, fc: int, address: int, dry_run: bool, source: str, before_raw: bool | int | None, target_raw: bool | int | None, after_raw: bool | int | None, details: dict[str, Any] }`
*   `ControlCommandDetailResponse`: `{ command: ControlCommandItem, events: list[ControlAuditItem] }`

**Route vs. Repository responsibilities on `POST /api/v1/control/commands`:**
1.  Route validates `RegisterDef` allowlist, encodes `target_raw` via `encode_register_value`, validates `expected_current_raw` wire type (`422` first), then checks `if not body.dry_run and not control_cfg.enabled: raise HTTPException(403, ...)`.
2.  `ControlWriteRepository.enqueue_command()` runs in one transaction:
    *   Acquires `SELECT pg_advisory_xact_lock(CONTROL_ENQUEUE_LOCK_KEY)` to serialize rolling rate-budget checks across concurrent API requests.
    *   Eagerly expires overdue `queued` rows (`expires_at <= now_utc`) for `register_key` in the matching `dry_run` lane (appending `'expired'` audit rows).
    *   Verifies latest `config_snapshots` raw value equals `expected_current_raw` using `raw_values_equal` (else `ControlStaleStateError` -> HTTP `409`).
    *   Checks rolling 1-hour budget (`NOT dry_run`: `COALESCE(completed_at, created_at) >= now_utc - 1h` over `status IN ('queued', 'executing', 'succeeded', 'failed_verify_mismatch', 'failed_ambiguous')` against `max_writes_per_hour`; `dry_run`: `created_at >= now_utc - 1h` over `dry_run` against `MAX_DRY_RUNS_PER_HOUR`), raising `ControlRateLimitError` -> HTTP `429`.
    *   Inserts `control_commands` (`status='queued'`) and `control_audit_log` (`event_type='enqueued'`, recording `client_host` in `details`); maps active-register unique violation to `ControlQueueConflictError` -> HTTP `409`.
3.  `ControlWriteRepository.cancel_command(command_id, now_utc, client_host)`: executes `UPDATE control_commands SET status='cancelled', completed_at=%s WHERE id=%s AND status='queued' RETURNING ...`. If 0 rows updated, runs `SELECT status FROM control_commands WHERE id=%s` to disambiguate `None` -> HTTP `404` vs existing non-queued row -> `ControlQueueConflictError` (`409`).

#### 7.3 DB-Backed Power & COP Calibration Endpoint + Unified Consumers

| Method & Path | Pool | Request / Query | Response & Status Codes |
| :--- | :---: | :--- | :--- |
| `PUT /api/v1/calibration` | RW | `CalibrationUpdateRequest` | `200`: `CalibrationResponse`; `422` validation/empty patch/null on `NOT NULL` field; `404` no active `power_calibration` row; `409` `expected_updated_at` CAS mismatch; `503` schema not ready / `write_repo` unavailable |

*   **Unified read path:** `PowerCalibration` in `src/sprsun_monitor/energy/models.py` adds `estimated_flow_lpm: float = Field(default=16.5, gt=0.0, le=200.0)` and `glycol_heat_cap_wh_per_l_k: float = Field(default=1.07, gt=0.5, le=1.5)`. `CalibrationResponse(PowerCalibration)` exposes both fields on `GET /api/v1/calibration`. All consumers read active DB calibration:
    1.  `GET /api/v1/calibration` (`CalibrationResponse` via `repo.get_active_calibration()`).
    2.  `GET /api/v1/live` (reads `snapshot.calibration.estimated_flow_lpm` and `glycol_heat_cap_wh_per_l_k`).
    3.  `GET /api/v1/energy` (`api/routes.py` omits `api_cfg` thermal overrides so `_query_energy_on_conn` uses `cal.estimated_flow_lpm` and `cal.glycol_heat_cap_wh_per_l_k` on its single checkout).
    4.  `GET /api/v1/energy/temperature-profile` (`api/routes.py` omits `api_cfg` thermal overrides so `query_energy_temperature_profile` uses active DB calibration on its single checkout).
    5.  `GET /api/v1/metadata` (fetches active calibration via RO pool, falling back to `ApiConfig` defaults on `StorageUnavailableError`).
    6.  `GET /api/v1/settings` (`fetch_latest_settings_snapshot` fetches active calibration on the same single DB checkout so `manual_hardware` reflects live DB thermal constants; `SettingParamItem` derives `write_candidate = reg.is_writable`, attaches `write_policy` when `reg.is_writable`, and preserves `control_mode="readonly_status"` for `rtc` and `active_target_temp_candidate`).
    7.  `sprsun energy` CLI (`StorageRepository.query_energy` defaults `flow_lpm` and `glycol_heat_cap_wh_per_l_k` to active DB calibration).
*   **`PUT /api/v1/calibration` semantics (DB-only; independent of `SPRSUN_CONTROL_ENABLED`):**
    *   Accepts `CalibrationUpdateRequest` (`{ patch: CalibrationPatch, expected_updated_at: datetime, confirm: Literal[True] }`).
    *   `CalibrationPatch` covers all **16** editable `power_calibration` columns (**15** `NOT NULL` numeric/enum fields plus nullable `notes`): `inverter_efficiency (0,1]`, `motor_pf (0,1]`, `inverter_active_overhead_w >= 0`, `fan_idle_w >= 0`, `fan_max_w >= 0`, `fan_ref_rpm > 0`, `pump_min_w >= 0`, `pump_var_w >= 0`, `chassis_heater_w >= 0`, `crank_heater_w >= 0`, `backup_heater_w >= 0`, `standby_w >= 0`, `default_comp_model: Literal["vi", "direct"]`, `estimated_flow_lpm (0,200]`, `glycol_heat_cap_wh_per_l_k (0.5,1.5]`, `notes: str | None = Field(default=None, max_length=1000)`.
    *   A `model_validator` on `CalibrationPatch` rejects empty `model_fields_set` (`422`) and rejects explicit `None` (`null`) on any of the **15** `NOT NULL` columns when present in `model_fields_set` (`422`, preventing PostgreSQL `NotNullViolation` `500`), while allowing `"notes": null` to clear `notes`.
    *   Inside `update_active_calibration()`, lock `SELECT ... FROM power_calibration WHERE is_active = TRUE FOR UPDATE` (raising `CalibrationNotFoundError` -> `404` if no active row exists), validate `row.updated_at == expected_updated_at` **before** checking no-op (`ControlStaleStateError` -> `409` on mismatch), and return idempotent `200 CalibrationResponse` without bumping `updated_at` if all supplied fields already equal the locked row.

### 8. CLI Design (`src/sprsun_monitor/cli/app.py`)

All remote CLI control and calibration commands talk to `api` over `httpx` (`--api-url`, defaulting to `CliConfig().api_url` loaded from `SPRSUN_API_URL` in `.env` / env or `http://127.0.0.1:8080`). No CLI command opens a live Modbus TCP write socket. Exit codes across all HTTP CLI commands: `0` on success/user-cancel/no-op, `2` on HTTP `4xx` / validation / lockdown rejection, `1` on HTTP `5xx` / connection error / execution failure / wait timeout.

*   **`sprsun set <register_key> <value>`**
    *   Options: `--dry-run`, `--yes`, `--ttl <seconds>`, `--reason <text>`, `--api-url <url>`, `--wait / --no-wait` (default `--wait`), `--wait-timeout <seconds>` (default `60`, matching `DEFAULT_COMMAND_TTL_S`), `--json`, `--mock` (offline in-process mode), `--locked` (with `--mock`, simulates `SPRSUN_CONTROL_ENABLED=false`).
    *   Flow (API mode):
        1.  Resolve `data_type` / `enum_values` from local `config/registers.yaml` if present; if absent locally (remote LAN/Tailscale host), fetch `GET /api/v1/control/status` and look up `register_key` in `allowlist`. Parse `<value>` using `parse_cli_value(...)`.
        2.  Call `POST /api/v1/control/preview`. On HTTP `4xx`, print the API error detail and exit `2`.
        3.  Render Rich impact table (Register, FC05/FC06 @ addr, Current → Target, Raw wire value, Snapshot age, No-op flag, Warnings).
        4.  If `not dry_run and not preview.control_enabled`: print lockdown notice and exit `2` without prompting.
        5.  Prompt `Proceed with write? [y/N]` unless `--yes` is passed (exit `0` on `n`).
        6.  Call `POST /api/v1/control/commands` with `confirm=True`, `expected_current_raw=preview.expected_current_raw`, `source="cli"`.
        7.  If `--no-wait`, print queued command ID/status (or `ControlCommandItem` JSON with `--json`) and exit `0`. If `--wait`, poll `GET /api/v1/control/commands/{command_id}` every `0.5 s` until terminal status or `--wait-timeout`. On `--wait-timeout` or `SIGINT`, issue best-effort `POST /api/v1/control/commands/{command_id}/cancel` (if `409`, fetch and display final server status) and exit `1`. When `--json` is passed, emit `ControlCommandDetailResponse` JSON. Exit `0` on `succeeded`, `dry_run_ok`, `skipped_noop`; exit `1` on failure.
    *   Flow (`--mock` offline mode): loads `config/registers.yaml`, instantiates `MockWritableFW2325Transport` from `modbus/control_protocol.py` (never importing `write_gate.py`), reads live `current_raw` from the mock transport for the preview table, exits `2` without prompting if `--locked` and not `--dry-run`, prompts `Proceed with write? [y/N]` unless `--yes`, executes `execute_gated_write(...)` in-process with zero network or DB calls, and emits `WriteExecutionResult` JSON if `--json`.
*   **`sprsun control` command group (all accept `--api-url` and `--json`):**
    *   `sprsun control status` — shows kill-switch state, poller health, rolling live/dry-run budgets, and allowlisted registers with bounds.
    *   `sprsun control list [--status ...] [--key ...] [--limit 20]` — recent command queue history.
    *   `sprsun control show <command_id>` — command details + ordered audit timeline.
    *   `sprsun control cancel <command_id>` — cancels a `queued` command.
    *   `sprsun control audit [--limit 30] [--key ...] [--event-type ...]` — immutable `control_audit_log` view.
*   **`sprsun calibration` command group (all accept `--api-url` and `--json`):**
    *   `sprsun calibration show` — fetches `GET /api/v1/calibration` and prints all electrical + COP thermal constants.
    *   `sprsun calibration set [--set key=value ...] [--notes "..."] [--clear-notes] [--yes]` — repeatable `--set key=value` (splitting on `=`, trimming whitespace, rejecting unknown keys or invalid types with exit `2`) covers all **15** `PowerCalibration` numeric/enum fields. Rejects conflicting `--notes` + `--clear-notes` or empty updates with exit `2`. Fetches `GET /api/v1/calibration`, computes and prints the field-by-field diff table locally, prompts `[y/N]` unless `--yes`, and submits `PUT /api/v1/calibration` with `expected_updated_at` and `confirm=True`.

### 9. Narrowed Automated Safety Guards

*   **`tests/test_readonly_guard.py` (narrowed, not removed):**
    1.  Keep full AST scan of `_FORBIDDEN_SUBSTRINGS` across every `.py` file under `src/` **except** `src/sprsun_monitor/modbus/write_gate.py`. Because the scan inspects `ast.Constant` string literals (including docstrings and error/log strings) as well as identifiers, never embed `"write_coil"` or `"write_register"` anywhere outside `write_gate.py`.
    2.  Scan `src/sprsun_monitor/modbus/write_gate.py` with a stricter rule: only `write_coil` and `write_register` are permitted; `write_coils`, `write_registers`, `mask_write_register`, `readwrite_registers`, and all write PDU classes remain checked and banned inside `write_gate.py` as well as everywhere else in `src/`.
    3.  Add an AST import-boundary test proving `api/`, `discovery/`, `weather/`, `storage/`, `registers/`, `energy/`, and `recording/` never import `write_gate` or `ControlledModbusClient` (only `poller/` and `cli/app.py`'s `sprsun poll` live constructor may import `ControlledModbusClient`, while `sprsun set --mock` uses `modbus/control_protocol.py`).
    4.  Keep `test_function_code_enum_strictly_fc01_to_fc04()` and `test_readonly_client_exposes_no_write_methods()` unchanged.
*   **`tests/test_api.py` (exact 4-route non-`GET` allowlist):**
    1.  Replace the blanket non-`GET` ban with an exact-set assertion: non-`GET` methods may exist **only** on the **4 Phase 4b non-`GET` routes** — 3 mutations (`POST /api/v1/control/commands`, `POST /api/v1/control/commands/{command_id}/cancel`, `PUT /api/v1/calibration`) plus 1 read-only preview (`POST /api/v1/control/preview`).
    2.  Verify `GET` routes and `POST /api/v1/control/preview` never touch `app.state.write_repo`.

### 10. Scoped Deployment & Rollback Plan

*   `docker-compose.yml` passes `SPRSUN_CONTROL_ENABLED=${SPRSUN_CONTROL_ENABLED:-false}` explicitly to both `poller` and `api` (defaulting to `false` even if absent from `.env`).
*   Scoped rollout (PowerShell 5.1):
    ```powershell
    docker compose build poller api; if ($?) { docker compose up -d --no-deps poller api }
    ```
    `timescaledb` and `weather` remain running with zero restarts.
*   Verification order after rollout:
    1.  Confirm `poller` acquires the leader advisory lock, applies `003_control_and_calibration.sql`, stays healthy, and reports `control_enabled=false`.
    2.  Verify lockdown: `sprsun set heating_setpoint 28.6 --yes` exits `2` after `/preview`, a direct `POST /api/v1/control/commands` (`dry_run=false`) returns HTTP `403`, and `sprsun set heating_setpoint 28.5 --dry-run --yes` completes `dry_run_ok` (or `skipped_noop`) through `poller` with zero write PDUs and expected `control_audit_log` events (`enqueued`, `claimed`, and `dry_run_ok` or `skipped_noop`).
    3.  Exercise `sprsun calibration show` and a reversible `notes` edit (verifying `GET /api/v1/calibration`), plus an optional reversible numeric adjustment (e.g., `estimated_flow_lpm`) verifying propagation to `/api/v1/metadata`, `/api/v1/settings`, and `/api/v1/live`.
    4.  Only after explicit user approval to enable live control, set `SPRSUN_CONTROL_ENABLED=true` in `.env`, recreate `poller` and `api`, run one bounded reversible `+0.1 °C` check (`heating_setpoint`: `28.5 → 28.6 → 28.5 °C`), confirm `succeeded` in `control_audit_log`, immediate `config_snapshots` refresh before completion, and physical Carel panel agreement (calibrating `SPRSUN_CONTROL_POST_WRITE_SETTLE_MS` if needed).
*   Configuration-only lockdown rollback: set `SPRSUN_CONTROL_ENABLED=false` and recreate `poller` and `api` (`docker compose up -d --no-deps poller api`); no DB schema rollback is required because migration `003` is backward-compatible.

---

## Alternatives Considered

### Alternative A: Direct Modbus TCP Writes from `api` or CLI

*   **Pros:** Lower end-to-end latency (~300 ms instead of ~1–2 s queue pickup); no `control_commands` table needed.
*   **Cons:** Elfin-EW11 bridges a half-duplex RS485 link (`19200 8N2`) that expects a single master. Opening a second Modbus TCP connection from `api` or CLI while `poller` is running causes RS485 collisions, timeouts, and broken fast-poll cycles; it also forces `api` to import Modbus write code and hold gateway network state.
*   **Reason for Rejection:** Keeping `poller` as the sole Elfin-EW11 owner (enforced by a PostgreSQL advisory lock) and serializing writes through PostgreSQL eliminates RS485 bus contention and keeps `api` strictly free of Modbus write code.

### Alternative B: Code-Owned Python Allowlist or Enabling `FC16` (`float32`) in Phase 4b

*   **Pros:** A hardcoded Python allowlist cannot be changed via host-mounted `config/registers.yaml` without rebuilding containers; enabling `FC16` (`write_registers`) immediately covers `antilegionella_temp_setpoint` (`FC03@471..472`).
*   **Cons:** Duplicating register metadata in Python slows down unlocking the remaining unverified Eco curve points and weekly timer slots as they are A/B-verified; `FC16` has not been live-tested on Carel FW 2325, and falling back to two `FC06` writes risks leaving a half-written IEEE-754 float if the second write times out.
*   **Reason for Rejection:** Declarative `write_policy` on `RegisterDef` keeps one schema-validated source of truth (guarded by `verified: true`, `poll_tier: slow`, slow-block coverage, and `register_count == 1`), and `FC16` stays deferred until live-tested.

### Alternative C: Password/PIN Auth or Server-Stored / HMAC Confirmation Tokens

*   **Pros:** Passwords/PINs block unauthorized LAN users; DB-stored preview tokens guarantee every write passed through `/preview`; HMAC tokens enforce preview round-trips without writing preview rows.
*   **Cons:** Login/PIN/session plumbing adds UI and CLI friction unnecessary on a trusted local LAN/Tailscale network; DB preview tables require RW pool access on `/preview` and abandoned-row cleanup; ephemeral HMAC keys break open modals across `api` restarts or multi-worker processes.
*   **Reason for Rejection:** Stateless CAS (`expected_current_raw` / `expected_updated_at` + `confirm: true`) paired with PostgreSQL active-register uniqueness and `poller`'s live Modbus CAS check protects against stale overwrites and double-clicks while keeping `/preview` strictly on the RO pool.

### Alternative D: Direct PostgreSQL CLI (`--db-url`) or Dual-Mode CLI

*   **Pros:** Direct DB access works even if the `api` container is stopped and matches `sprsun energy` / `sprsun db`.
*   **Cons:** PostgreSQL is bound to `127.0.0.1:5432` in `docker-compose.yml`, so a DB-direct CLI cannot run from another LAN/Tailscale machine; maintaining both HTTP and direct-DB paths duplicates error handling and kill-switch checks.
*   **Reason for Rejection:** An `httpx`-based CLI targeting `api` works over LAN/Tailscale, exercises the exact HTTP contract Phase 4c UI will call, and supports offline testing via `--mock` in-process using the zero-write `control_protocol` mock.

### Alternative E: Preview-Only `--dry-run`, Separate `calibration_audit_log`, or Removing Read-Only Guards

*   **Pros:** Stopping `--dry-run` at `/preview` removes `dry_run` from PostgreSQL and `poller`; adding `calibration_audit_log` + `/calibration/preview` gives calibration its own audit table; removing AST/DB guards reduces test changes.
*   **Cons:** Preview-only `--dry-run` cannot smoke-test the live `api -> PostgreSQL -> poller -> EW11 pre-read -> control_audit_log` path while `SPRSUN_CONTROL_ENABLED=false`; `power_calibration` is a single reversible DB row with zero hardware risk, so a dedicated calibration audit table and preview endpoint add unnecessary surface area; removing AST and RO-pool guards removes automated enforcement of the write-module and read-only-pool boundaries.
*   **Reason for Rejection:** End-to-end queued `dry_run` (isolated index + separate rate cap) preserves live queue verification under default lockdown, `PUT /api/v1/calibration` with CAS + `notes` covers calibration without redundant tables/routes, and narrowed AST/RO-pool guards retain strong safety isolation.

---

## Risks & Mitigations

| Risk | Impact | Mitigation |
| :--- | :--- | :--- |
| **Unauthenticated HTTP mutations on `0.0.0.0:8080`** | Any device on the local LAN/Tailscale can reach `api` endpoints if `SPRSUN_CONTROL_ENABLED=true`. | Default-off kill-switch (`SPRSUN_CONTROL_ENABLED=false`), `CORSMiddleware` omitted entirely, explicit CAS + `confirm=True` requirement, strict `verified`-only bounded allowlist, hourly write budgets, server-recorded `client_host` in `control_audit_log.details`, and optional host port-binding restriction in `docker-compose.yml` (`127.0.0.1:8080:8080` or Tailscale IP) when control is enabled. |
| **Carel `post_write_settle_ms` (`250 ms`) timing & side-effect reactions** | Read-after-write could read a pre-commit value (`failed_verify_mismatch`) if Carel commits slower than 250 ms or updates side-effect registers asynchronously. | Keep `SPRSUN_CONTROL_POST_WRITE_SETTLE_MS` env-configurable without image rebuilds; verify on staged reversible `+0.1 °C` live smoke test; run immediate slow-block refresh before marking commands complete to capture side-effect register changes. |
| **`poller` offline/stalled past command TTL** | Expired `queued` rows could block `uq_control_commands_active_*_register` or skew `pending_count`. | `enqueue_command()` eagerly expires overdue `queued` rows for the target register before inserting, `pending_count` filters `expires_at > now_utc`, and `poller` expires overdue rows on every queue tick. |
| **DB disconnect right after live Modbus write or during leader lock** | Hardware value changed while `complete_command()` fails, or a disconnected poller loses its advisory lock. | `TwoTierPoller` holds a 1-slot `self._pending_completion` retry buffer (flushed after `_snapshot_buffer`) and `self._slow_refresh_pending` retry flag; if `ensure_leader_lock()` fails to re-acquire the lock after a disconnect, `poller` stops immediately (`request_stop()`); on restart, `startup()` unconditionally marks leftover `'executing'` rows `'failed_interrupted'`. |
| **Multi-worker Uvicorn DB connection math** | Multiple API workers multiply RO + RW pools (`6 + 2 = 8` connections per worker). | `sprsun serve` runs single-worker Uvicorn (`max 8` API connections + `poller` + `weather` << PostgreSQL default `max_connections=100`). |

---

## Non-Functional Requirements

*   **Safety & Blast Radius:**
    *   Default-off kill-switch (`SPRSUN_CONTROL_ENABLED=false`) enforced in both `api` and `poller`.
    *   Zero Modbus write symbols outside `src/sprsun_monitor/modbus/write_gate.py`; zero imports of `write_gate` from `api/`, `discovery/`, `weather/`, `storage/`, `registers/`, `energy/`, or `recording/`.
    *   All `GET` routes and `POST /api/v1/control/preview` execute strictly on `default_transaction_read_only=on`.
    *   Rolling 1-hour live write cap (`SPRSUN_CONTROL_MAX_WRITES_PER_HOUR=30`), separate dry-run cap (`60/hr`), no-op suppression, zero blind write retries, single-leader advisory lock, and unconditional startup crash recovery protect Carel EEPROM endurance.
*   **Performance & RS485 Bus Hygiene:**
    *   Queue polling in `poller` runs every `1.0 s` against partial index `idx_control_commands_queued` (design target `< 1 ms` when idle, emitting zero Modbus traffic when empty).
    *   Each live command uses at most 3 single-register Modbus transactions (pre-read, single write PDU, post-read) paced by `delay_ms=200 ms` and `post_write_settle_ms=250 ms` (calculated estimate `~1–2 s`), followed by one slow snapshot refresh (estimated `~2.3 s` from Phase 4a baseline), fitting well inside the `25 s` fast-poll interval.
    *   `poller` processes at most one command per tick so a backlog of queued commands cannot delay consecutive fast-poll cycles.
*   **Rollout & Rollback:**
    *   Strictly additive migration `003_control_and_calibration.sql`; `001` and `002` checksums unchanged.
    *   Scoped container deployment rebuilds/restarts only `poller` and `api` (`docker compose build poller api; if ($?) { docker compose up -d --no-deps poller api }`), leaving `timescaledb` and `weather` running untouched.
    *   Configuration-only lockdown rollback: set `SPRSUN_CONTROL_ENABLED=false` and recreate `poller` and `api` with no DB schema rollback.

---

## Future Improvements

*   **Phase 4c Control & Calibration UI:** Wire the Phase 4b preview/confirm/queue/audit and calibration endpoints into browser forms, confirmation modal, and live command status indicators in `src/sprsun_monitor/api/static/`.
*   **Incremental Allowlist Expansion:** A/B-verify remaining `panel-matched` Eco curve points (`U11`–`U13`), `TIMER1`/`TIMER2` slots, and unconfirmed enums (`work_mode`, `pump_work_mode`), then unlock them via `write_policy` in `config/registers.yaml`.
*   **`FC16` Support for `antilegionella_temp_setpoint`:** After live-testing Carel FW 2325's handling of `FC16` (`write_registers`) on `FC03@471..472`, evaluate enabling 2-register `float32` writes.
*   **Phase 5 Analytics & Recommendations:** Feed weather-enriched multi-week telemetry into advisory setpoint proposals submitted through the Phase 4b preview-and-confirm contract (e.g., `source='recommender'`).

---

## Detailed Implementation Plan

### Target Files to Create / Modify

#### 1. `src/sprsun_monitor/config.py` (Modify)
*   **Type / Scope:** Configuration (`pydantic-settings`)
*   **Proposed Changes:** Add `ControlConfig(BaseSettings)` (`env_prefix="SPRSUN_CONTROL_"`) with 3 env-configurable fields: `enabled: bool = False`, `max_writes_per_hour: int = Field(default=30, ge=1, le=500)`, and `post_write_settle_ms: int = Field(default=250, ge=0, le=5000)`. Add `CliConfig(BaseSettings)` (`env_prefix="SPRSUN_"`) with `api_url: str = "http://127.0.0.1:8080"`. Define module constants `MIN_COMMAND_TTL_S = 10`, `DEFAULT_COMMAND_TTL_S = 60`, `MAX_COMMAND_TTL_S = 300`, `QUEUE_POLL_INTERVAL_S = 1.0`, `MAX_DRY_RUNS_PER_HOUR = 60`, `RW_POOL_MIN_SIZE = 1`, `RW_POOL_MAX_SIZE = 2`, `POLLER_LEADER_LOCK_KEY = 0x53505253_00040001`, and `CONTROL_ENQUEUE_LOCK_KEY = 0x53505253_00040002`. Retain `ApiConfig.estimated_flow_lpm` and `glycol_heat_cap_wh_per_l_k` as fallback defaults.

#### 2. `src/sprsun_monitor/registers/schema.py` (Modify)
*   **Type / Scope:** Register Schema & Allowlist Validation
*   **Proposed Changes:** Add `WritePolicy(BaseModel)` (`enabled`, `min_value`, `max_value`, `step`, `allowed_values`, `side_effect_note`) and optional `write_policy` on `RegisterDef`. Add `RegisterDef` `model_validator` enforcing `verified=True`, `poll_tier=slow`, `fc in (1, 3)`, `register_count == 1`, `scale > 0`, excluding `rtc`/`metadata` groups and addresses `182..187` / `325..329`, strict `1e-6` integer grid alignment on `(min_value - offset) / scale`, `(max_value - offset) / scale`, and `step / scale` within `int16`/`uint16` bounds, and `allowed_values` subset of `enum_values`. Add `RegisterMap` `model_validator` verifying every `reg.is_writable` is covered by at least one `PollTier.SLOW` `RawBlockDef`. Expose `RegisterDef.is_writable` and `RegisterMap.writable_registers()`.

#### 3. `src/sprsun_monitor/registers/codec.py` (Modify)
*   **Type / Scope:** Pure Wire Encoding, Strict Raw Equality & CLI Value Parsing
*   **Proposed Changes:** Add `encode_register_value(reg: RegisterDef, value: bool | int | float) -> int | bool` (enforcing `reg.is_writable`, strict bool vs numeric separation, finite checks, min/max/step checks, exact decode round-trip, and `int16` two's-complement `u16` masking), `parse_cli_value(data_type: DataType, raw_text: str, *, enum_values: dict[int, str] | None = None) -> bool | int | float` (bool/numeric/enum parsing before sending the API request), and `raw_values_equal(a, b) -> bool` (enforcing `isinstance(a, bool) is isinstance(b, bool) and a == b`).

#### 4. `config/registers.yaml` (Modify)
*   **Type / Scope:** Carel FW 2325 Register Catalog
*   **Proposed Changes:** Attach `write_policy` blocks to the 21 enabled single-register `verified: true` slow-tier entries (8 `FC01` coils + 13 `FC03` registers with bounds, steps, and `side_effect_note` per Technical Plan §3.2). Leave `work_mode`, `pump_work_mode`, `antilegionella_temp_setpoint`, `rtc`, `metadata`, and all `verified: false` entries without enabled `write_policy`.

#### 5. `src/sprsun_monitor/energy/models.py` (Modify)
*   **Type / Scope:** Energy & COP Domain Models
*   **Proposed Changes:** Add `estimated_flow_lpm: float = Field(default=16.5, gt=0.0, le=200.0)` and `glycol_heat_cap_wh_per_l_k: float = Field(default=1.07, gt=0.5, le=1.5)` to `PowerCalibration` so electrical and COP thermal constants are grouped in one domain model.

#### 6. `src/sprsun_monitor/modbus/control_protocol.py` (Create)
*   **Type / Scope:** Zero-Write Control Protocol, Shared State Machine & Offline Mock
*   **Proposed Changes:** Define `WriteOutcomeStatus`, `WriteExecutionResult(BaseModel)`, `@runtime_checkable class ControlledWriteTransport(ReadOnlyTransport, Protocol)`, shared `run_gated_write_sequence(...)` (using injected `clock`/`sleep_fn`, zero blind write retries, single read-only reconnect retry on pre-read and Step 8 post-read verification, and post-write `_last_request_at` update so settle wait is `max(delay_ms, post_write_settle_ms)`), and `MockWritableFW2325Transport(MockFW2325Transport)` overriding `_holding[0]=1`, `_holding[1]=285`, `_coils[40]=True` without mutating `MockFW2325Transport`. Contains zero `pymodbus` write symbols.

#### 7. `src/sprsun_monitor/modbus/write_gate.py` (Create)
*   **Type / Scope:** Quarantined Modbus Write Gate (sole `src/` file allowed to reference `write_coil` / `write_register`)
*   **Proposed Changes:** Define `ControlledModbusClient(ReadOnlyModbusClient)` delegating `execute_gated_write(...)` to `run_gated_write_sequence(...)` with single-shot `write_coil(..., device_id=self.unit_id)` / `write_register(..., device_id=self.unit_id)` and zero public raw write methods. Do **not** re-export from `src/sprsun_monitor/modbus/__init__.py`.

#### 8. `src/sprsun_monitor/poller/snapshot.py` (Modify)
*   **Type / Scope:** Shared Snapshot Block Address Lookup & Public Baseline Accessor
*   **Proposed Changes:** Add shared `build_address_lookup(blocks, reg_map)` helper (reused by `api/settings.py`, `/control/preview`, `enqueue_command()`, and `run_control_step()`) and expose a public `last_blocks` property on `SlowSnapshotTracker`. Keep a temporary `_build_address_lookup` import alias in `api/settings.py` during Commit 3 (removed in Commit 5) so every commit remains green.

#### 9. `src/sprsun_monitor/storage/migrations/003_control_and_calibration.sql` (Create)
*   **Type / Scope:** Additive PostgreSQL Migration
*   **Proposed Changes:** Apply the exact SQL DDL from Technical Plan §4: extend `power_calibration` with `estimated_flow_lpm` and `glycol_heat_cap_wh_per_l_k` + `CHECK` constraints; create `control_commands` (15 statuses incl. `rejected_rate_limit`, unconstrained `source TEXT NOT NULL`, separate `uq_control_commands_active_live_register` and `uq_control_commands_active_dry_run_register` indexes, `idx_control_commands_queued`, `idx_control_commands_created_desc`, `idx_control_commands_live_rate`, `idx_control_commands_dry_run_rate`); create `control_audit_log` (canonical `event_type` `CHECK` constraint, named `ts` and `command_id` indexes). Leave `001` and `002` untouched.

#### 10. `src/sprsun_monitor/storage/models.py` (Modify)
*   **Type / Scope:** Storage Row Contracts & Exceptions
*   **Proposed Changes:** Add `CommandStatus`, `AuditEventType`, `ControlCommandRow`, `ControlAuditRow`, `ControlQueueSummary`, `CalibrationPatch` (covering all **16** editable `power_calibration` columns — **15** `NOT NULL` numeric/enum fields + nullable `notes`, with `model_validator` rejecting empty patches and explicit `None` on the 15 `NOT NULL` columns in `model_fields_set`), `PendingCommandCompletion`, `ControlQueueConflictError(RuntimeError)`, `ControlStaleStateError(RuntimeError)`, `ControlRateLimitError(RuntimeError)`, `CalibrationNotFoundError(RuntimeError)`, and `ControlSchemaNotReadyError(StorageUnavailableError)`. Extend `SettingsSnapshotData` with `calibration: PowerCalibration = Field(default_factory=PowerCalibration)`.

#### 11. `src/sprsun_monitor/storage/repository.py` (Modify)
*   **Type / Scope:** Poller & CLI Synchronous RW Repository + Shared Control SQL Helpers
*   **Proposed Changes:** Update `_fetch_active_calibration(conn)` to read `estimated_flow_lpm` and `glycol_heat_cap_wh_per_l_k` with safe `UndefinedColumn` fallback (autocommit or savepoint). Update `_query_energy_on_conn` and `StorageRepository.query_energy` to accept `flow_lpm: float | None = None` and `glycol_heat_cap_wh_per_l_k: float | None = None`, defaulting to active DB calibration. Extract shared control row-mapper and overdue-expiry helpers (`Jsonb(val) if val is not None else None` for all nullable JSONB columns). Add leader-lock and queue lifecycle methods: `acquire_leader_lock()` (dedicated `_leader_conn`, closes on `False`), `ensure_leader_lock()` (`SELECT 1` liveness check; reconnect + re-acquire only on disconnect, never re-calling `pg_try_advisory_lock` on an already-locked session), `release_leader_lock()` (also called in `StorageRepository.close()`), `recover_interrupted_commands(now_utc)` (unconditional `executing -> failed_interrupted`), `expire_queued_commands(now_utc)`, `claim_next_command(now_utc)` (`FOR UPDATE SKIP LOCKED`), `count_recent_live_writes(since_utc, *, exclude_command_id=None, include_queued=True)`, and `complete_command(...)`.

#### 12. `src/sprsun_monitor/storage/read_repository.py` (Modify)
*   **Type / Scope:** API Pooled Read-Only Repository (`default_transaction_read_only=on`)
*   **Proposed Changes:** `get_active_calibration()` returns `estimated_flow_lpm` and `glycol_heat_cap_wh_per_l_k` via `_fetch_active_calibration`. Update `fetch_latest_settings_snapshot()` to load active `power_calibration` on the same checkout. Add `fetch_latest_config_snapshot() -> ConfigSnapshotRow | None` for `POST /api/v1/control/preview`. Widen `query_energy` and `query_energy_temperature_profile` thermal parameters from `float` to `float | None = None` (defaulting to DB calibration). Add read-only control queries catching `UndefinedTable` **inside** each `_op(conn)` callback (scoped around `control_commands` in `get_control_queue_summary` so `latest_fast_diag` still populates pre-003): `get_control_queue_summary(now_utc)`, `list_control_commands(limit, status, register_key)`, `get_control_command_with_events(command_id) -> tuple[ControlCommandRow, list[ControlAuditRow]] | None`, and `list_control_audit(limit, register_key, event_type)`.

#### 13. `src/sprsun_monitor/storage/control_repository.py` (Create)
*   **Type / Scope:** API Narrow RW Pooled Repository
*   **Proposed Changes:** Create `ControlWriteRepository(pool)` exposing strictly three transactional write methods reusing `repository.py`'s row mappers and `Jsonb(None)` guard: `enqueue_command(...)` (acquires `pg_advisory_xact_lock(CONTROL_ENQUEUE_LOCK_KEY)`, eagerly expires overdue `queued` rows for `register_key` in the same `dry_run` lane, verifies latest `config_snapshots` value via `build_address_lookup` + `raw_values_equal`, enforces live/dry-run hourly budgets raising `ControlRateLimitError`, maps active unique-index violation to `ControlQueueConflictError`, inserts `control_commands` + `control_audit_log` with `client_host` in `details`), `cancel_command(command_id, now_utc, client_host)` (atomic `UPDATE ... WHERE id=%s AND status='queued'`, follow-up `SELECT status` to disambiguate `None` -> `404` vs `ControlQueueConflictError` -> `409`), and `update_active_calibration(patch, expected_updated_at, now_utc)` (`SELECT ... WHERE is_active = TRUE FOR UPDATE`, raising `CalibrationNotFoundError` -> `404`, checking `expected_updated_at` CAS before idempotent no-op check). Map `UndefinedTable` / `UndefinedColumn` to `ControlSchemaNotReadyError`.

#### 14. `src/sprsun_monitor/poller/service.py` (Modify)
*   **Type / Scope:** Two-Tier Poller + Serialized Command Executor
*   **Proposed Changes:** Accept optional `control_cfg: ControlConfig | None = None` (defaulting to `ControlConfig(_env_file=None, enabled=False)` so tests never leak `.env`) and define `@runtime_checkable class ControlQueueSink(Protocol)`. In `startup()`, acquire the dedicated leader lock and unconditionally run `recover_interrupted_commands()` (retrying transient `StorageUnavailableError` with bounded backoff; failing fast only when `pg_try_advisory_lock` returns `False`). Add `TwoTierPoller.close()` (invoked in `run_forever()` / `run_once()` `finally:`), `self._next_slow`, `self._pending_completion`, and `self._slow_refresh_pending`. In `run_control_step()`, verify `ensure_leader_lock()` (calling `request_stop()` if leadership is lost), flush `_snapshot_buffer` before `_pending_completion`, call `count_recent_live_writes(..., exclude_command_id=cmd.id, include_queued=False)`, run `run_slow_cycle()` + `flush(force=True)` **before** `complete_command()` on `succeeded` / `failed_verify_mismatch` / drift / `failed_ambiguous`-with-probe-delta (setting `self._slow_refresh_pending = True` on failure), bound `run_forever()` `sleep_s` against `next_queue_check - now_mono`, and fail-closed when `transport` does not satisfy `ControlledWriteTransport`.

#### 15. `src/sprsun_monitor/api/schemas.py` (Modify)
*   **Type / Scope:** FastAPI Request / Response Contracts
*   **Proposed Changes:** Add `WritePolicySchema` and optional `write_policy` on `SettingParamItem`. `CalibrationResponse(PowerCalibration)` exposes `estimated_flow_lpm` and `glycol_heat_cap_wh_per_l_k`. Add exact control & calibration Pydantic models from Technical Plan §7.2–§7.3 (`AllowlistItem`, `ControlStatusResponse`, `ControlPreviewRequest`, `ControlPreviewResponse`, `ControlCommandCreateRequest`, `ControlCommandItem`, `ControlAuditItem`, `ControlCommandDetailResponse`, `ControlCommandsListResponse`, `ControlAuditListResponse`, `CalibrationUpdateRequest`).

#### 16. `src/sprsun_monitor/api/metadata.py` (Modify)
*   **Type / Scope:** Metadata Adapter
*   **Proposed Changes:** Update `build_metadata_response()` to accept optional `calibration: PowerCalibration | None = None` and populate `cop_estimation.estimated_flow_lpm` / `glycol_heat_cap_wh_per_l_k` from DB calibration when present, falling back to `api_cfg`.

#### 17. `src/sprsun_monitor/api/settings.py` (Modify)
*   **Type / Scope:** Settings Snapshot Decoder
*   **Proposed Changes:** Import shared `build_address_lookup` from `poller/snapshot.py` (removing Commit 3's temporary alias), derive `SettingParamItem.write_candidate = reg.is_writable` (preserving `control_mode="readonly_status"` for `rtc` and `active_target_temp_candidate`), attach `write_policy` when `reg.is_writable`, and update `_build_manual_hardware()` to read `estimated_flow_lpm` and `glycol_heat_cap_wh_per_l_k` from `data.calibration`.

#### 18. `src/sprsun_monitor/api/routes.py` (Modify)
*   **Type / Scope:** Existing Read-Only `GET` Routes
*   **Proposed Changes:** Update `get_live` to use `snapshot.calibration` thermal constants; do not pass `api_cfg` thermal overrides to `get_energy` and `get_energy_temperature_profile` so `ReadOnlyStorageRepository` resolves DB calibration on its single checkout; update `get_metadata` to fetch active calibration (falling back to `api_cfg` on `StorageUnavailableError`). `get_calibration` returns the expanded `CalibrationResponse`.

#### 19. `src/sprsun_monitor/api/control_routes.py` (Create)
*   **Type / Scope:** Phase 4b Control & Calibration HTTP Routes
*   **Proposed Changes:** Implement `control_router` with `GET /api/v1/control/status`, `POST /api/v1/control/preview`, `POST /api/v1/control/commands`, `GET /api/v1/control/commands`, `GET /api/v1/control/commands/{command_id}`, `POST /api/v1/control/commands/{command_id}/cancel`, `GET /api/v1/control/audit`, and `PUT /api/v1/calibration`. Route all `GET` endpoints and `POST /api/v1/control/preview` strictly to `app.state.repo` (RO pool), and the 3 mutation endpoints strictly to `app.state.write_repo` (RW pool, returning HTTP `503` if `write_repo is None`). Enforce `422` validation before `403` lockdown on `/commands`, validate `?status=` / `?event_type=` via typed enums, record `request.client.host` in audit `details`, and reuse `build_address_lookup` in `/preview`.

#### 20. `src/sprsun_monitor/api/app.py` (Modify)
*   **Type / Scope:** FastAPI Lifespan & Dual Pool Wiring
*   **Proposed Changes:** Accept optional `write_repo` and `control_cfg` in `create_app()`. Open and close the narrow 1–2 connection RW pool (`timeout=resolved_api_cfg.pool_timeout_s`, `statement_timeout=resolved_db_cfg.statement_timeout_ms`) inside `lifespan` **only** when `repo is None and write_repo is None`. Register `control_router` and exception handlers mapping `ControlQueueConflictError` / `ControlStaleStateError` to HTTP `409`, `ControlRateLimitError` to HTTP `429`, `CalibrationNotFoundError` to HTTP `404`, and `ControlSchemaNotReadyError` to HTTP `503`.

#### 21. `src/sprsun_monitor/cli/app.py` (Modify)
*   **Type / Scope:** Typer + Rich CLI
*   **Proposed Changes:** Update `sprsun poll` to pass `ControlConfig` and instantiate `ControlledModbusClient` (live, importing from `write_gate.py`) or `MockWritableFW2325Transport` (`--mock`, from `control_protocol.py`). Add `sprsun set` (fetching `GET /api/v1/control/status` `allowlist` when local `config/registers.yaml` is absent, `--wait-timeout=60` with best-effort `/cancel` on timeout/`SIGINT`, `--no-wait`, `--mock` / `--locked` using `control_protocol.py`, `--json`), `sprsun control` (`status`, `list`, `show <command_id>`, `cancel <command_id>`, `audit`), and `sprsun calibration` (`show`, `set --set key=value ... [--notes ...] [--clear-notes] [--yes]`, factoring `_parse_kv_pairs` from `_parse_panel_readings`), all reading default `--api-url` via `CliConfig`.

#### 22. `docker-compose.yml` & `.env.example` (Modify)
*   **Type / Scope:** Deployment & Environment Configuration
*   **Proposed Changes:** Pass `SPRSUN_CONTROL_ENABLED: "${SPRSUN_CONTROL_ENABLED:-false}"` explicitly to `poller` and `api` in `docker-compose.yml` (leaving `timescaledb` and `weather` definitions unchanged). Document `SPRSUN_CONTROL_ENABLED`, `SPRSUN_CONTROL_MAX_WRITES_PER_HOUR`, `SPRSUN_CONTROL_POST_WRITE_SETTLE_MS`, and `SPRSUN_API_URL` in `.env.example`.

#### 23. `tests/conftest.py` (Modify)
*   **Type / Scope:** Shared Offline Test Fixtures
*   **Proposed Changes:** Add `build_control_mock_register_map()` / `control_mock_register_map` fixture with representative allowlisted (`FC01` coil, `FC03` int16/uint16/enum), unverified, `rtc`, `metadata`, and 2-register `float32` entries covered by slow `raw_blocks`, decoupled from live `config/registers.yaml`.

#### 24. `tests/test_readonly_guard.py` (Modify)
*   **Type / Scope:** Automated AST Safety Guard
*   **Proposed Changes:** Narrow AST write-symbol scan so only `write_coil` and `write_register` are allowed inside `src/sprsun_monitor/modbus/write_gate.py`; keep `write_coils`, `write_registers`, `mask_write_register`, `readwrite_registers`, and write PDU classes checked and banned everywhere in `src/` (including inside `write_gate.py`); add AST import guard verifying `api/`, `discovery/`, `weather/`, `storage/`, `registers/`, `energy/`, and `recording/` never import `write_gate` or `ControlledModbusClient`; keep `FunctionCode` and `ReadOnlyModbusClient` assertions intact.

#### 25. `tests/test_schema_and_importer.py`, `tests/test_codec.py`, & `tests/test_api.py` (Modify)
*   **Type / Scope:** Schema, Codec, Config & Existing API Tests
*   **Proposed Changes:** Assert the exact 21 writable entries, `RegisterMap` slow-block coverage, `scale > 0`, and 3-field `ControlConfig` + `CliConfig` defaults/bounds in `tests/test_schema_and_importer.py`. Add `encode_register_value`, `parse_cli_value`, and `raw_values_equal` tests in `tests/test_codec.py`. Narrow `test_api_routes_are_strictly_get_only` in `tests/test_api.py` to the exact **4 non-`GET` routes** (3 mutations + 1 read-only preview), widen `FakeReadRepository.query_energy` / `query_energy_temperature_profile` thermal params to `float | None = None`, add `fetch_latest_config_snapshot()` + control read stubs & `SettingsSnapshotData.calibration`, and assert `GET` routes and `POST /api/v1/control/preview` never touch `write_repo`.

#### 26. `tests/test_write_gate.py`, `tests/test_control_poller.py`, `tests/test_control_and_calibration_api.py`, `tests/test_control_cli.py` (Create)
*   **Type / Scope:** Phase 4b Offline Unit & Contract Test Suites
*   **Proposed Changes:**
    *   `tests/test_write_gate.py`: `WritePolicy` rejections, `ControlledModbusClient` & `MockWritableFW2325Transport` (fake clock/sleep) covering kill-switch, `dry_run`, no-op suppression, stale-state CAS, strict `bool`/`int` rejection, zero blind retries on timeout + post-read probe, Step 8 post-read single reconnect+retry, `connect() == False`, exception codes, verification mismatch, and happy-path `FC05`/`FC06`.
    *   `tests/test_control_poller.py`: leader advisory lock exclusion, `SELECT 1` liveness (no re-entrant lock leak), stop-on-lost-leadership, unconditional startup `failed_interrupted` crash recovery, `TwoTierPoller.close()`, `control_cfg=None` `.env` isolation, `exclude_command_id` rate-limit accuracy (`max_writes_per_hour=1` passes 1st write, rejects 2nd), 1-slot `self._pending_completion` + `_snapshot_buffer` flush order, `self._slow_refresh_pending` retry, `failed_ambiguous` probe-delta refresh, `self._next_slow` reset, and plain `ReadOnlyTransport` fail-closed handling.
    *   `tests/test_control_and_calibration_api.py`: FastAPI `TestClient` tests for all control endpoints + `PUT /api/v1/calibration` (`200`, `201`, `403`, `404`, `409`, `422`, `429`, `503`), `422`-before-`403` precedence, separate live vs. dry-run active-register isolation, RO-pool isolation, scoped `UndefinedTable` / `UndefinedColumn` degradation, `CalibrationPatch` `NOT NULL` rejection + `notes=null` + `FOR UPDATE` CAS-before-noop, and DB thermal constants propagating to `/calibration`, `/live`, `/energy`, `/metadata`, and `/settings`.
    *   `tests/test_control_cli.py`: `CliRunner` tests via `httpx.MockTransport` (with and without local `config/registers.yaml`) and `--mock` / `--locked` offline modes covering `sprsun set` (interactive confirm, `--yes`, `--dry-run`, `--no-wait`, `--wait-timeout` auto-cancel, exit `2` on `4xx`/lockdown, exit `1` on `5xx`/failure, `--json`), `sprsun control`, and `sprsun calibration` (`--set key=value`, `--notes`, `--clear-notes`, conflict/empty exit `2`).

#### 27. `tests/test_timescaledb_integration.py` (Modify)
*   **Type / Scope:** Opt-In `sprsun_test` PostgreSQL/TimescaleDB Integration Tests
*   **Proposed Changes:** Add `@pytest.mark.integration` test verifying migration `003` idempotency and `CHECK` constraints, RO-pool `ReadOnlySqlTransaction` rejection vs. RW-pool queue & calibration writes, separate live vs. dry-run active-register partial unique indexes, eager overdue-row expiration on enqueue, `Jsonb(None)` SQL `NULL` fidelity, leader advisory lock exclusion, atomic `FOR UPDATE SKIP LOCKED` claim + unconditional startup crash recovery, `max_writes_per_hour=1` end-to-end execution without self-counting, and updating `estimated_flow_lpm` / `glycol_heat_cap_wh_per_l_k` in `power_calibration` immediately recalculating `/api/v1/live` and historical `/api/v1/energy` queries. In `finally` cleanup, delete `control_audit_log` before `control_commands` (`ON DELETE RESTRICT`) and restore `power_calibration` thermal columns.

#### 28. `docs/STATUS.md` & `AGENTS.md` (Modify)
*   **Type / Scope:** Project Journal & Agent Safety Guidelines
*   **Proposed Changes:** Append Phase 4b completion entry to `docs/STATUS.md` and update `AGENTS.md` Hard Safety Constraints to document the narrowed `modbus/write_gate.py` boundary while retaining the ban on unprompted live hardware queries/writes.

---

### Atomic Commit Sequence

1.  `feat(config): add ControlConfig, CliConfig, WritePolicy schema, wire encoder, and FW 2325 allowlist` (Files 1–5, 23, `tests/test_schema_and_importer.py`, `tests/test_codec.py`).
2.  `feat(modbus): add zero-write control_protocol, quarantined ControlledModbusClient (FC05/FC06), and narrow AST guard` (Files 6–7, 24, `tests/test_write_gate.py`).
3.  `feat(storage): add migration 003, shared snapshot lookup, control queue/audit repos, and DB thermal constants` (Files 8–13, temporary `_build_address_lookup` alias in `api/settings.py`).
4.  `feat(poller): add leader-locked control queue execution, crash recovery, and ordered snapshot sync` (File 14, `tests/test_control_poller.py`).
5.  `feat(api): add dual RO/RW pools, control & calibration endpoints, and unified DB COP consumers` (Files 15–20, `tests/test_api.py`, `tests/test_control_and_calibration_api.py`).
6.  `feat(cli): add httpx-backed sprsun set, control, and calibration commands with mock mode` (Files 21–22, `tests/test_control_cli.py`).
7.  `test(integration): add sprsun_test coverage for migration 003, queue CAS/TTL, and calibration` (File 27).
8.  `docs: update STATUS.md and AGENTS.md for Phase 4b write gate` (File 28).

---

### Verification Plan

*   **Static Analysis & Linting:**
    ```powershell
    uv run ruff check src tests
    ```
*   **Offline Unit, Guard & Packaging Checks (100% offline, zero live Modbus or DB):**
    ```powershell
    uv run sprsun validate; if ($?) { uv run pytest -v }; if ($?) { uv build --wheel }
    ```
    Confirm `003_control_and_calibration.sql`, `sprsun_monitor/modbus/control_protocol.py`, and `sprsun_monitor/modbus/write_gate.py` are packaged in the wheel, AST write/import guards pass, and the 4-route non-`GET` allowlist guard passes.
*   **Isolated TimescaleDB Integration Tests (`sprsun_test` only):**
    ```powershell
    $env:SPRSUN_TEST_DB_URL = "postgresql://sprsun:<pw>@127.0.0.1:5432/sprsun_test"
    uv run pytest -v -m integration
    ```
*   **Scoped Live Deployment (leaving `timescaledb` and `weather` running untouched):**
    ```powershell
    docker compose build poller api; if ($?) { docker compose up -d --no-deps poller api }
    ```
*   **Staged Live Smoke Verification (requires explicit user approval before live writes):**
    1.  Verify `timescaledb` and `weather` `RestartCount` unchanged and all 4 containers `healthy`.
    2.  With default `SPRSUN_CONTROL_ENABLED=false`: run `sprsun control status`, verify `sprsun set heating_setpoint 28.6 --yes` exits `2` after `/preview` (when `preview.control_enabled=false`), verify a direct `POST /api/v1/control/commands` (`dry_run=false`) returns HTTP `403`, and verify `sprsun set heating_setpoint 28.5 --dry-run --yes` completes `dry_run_ok` (or `skipped_noop`) through `poller` with zero write PDUs and `control_audit_log` events (`enqueued`, `claimed`, and `dry_run_ok` or `skipped_noop`).
    3.  Exercise `sprsun calibration show` and a reversible `notes` edit (`GET /api/v1/calibration` updated); optionally test a reversible numeric adjustment (e.g., `estimated_flow_lpm`) to verify live propagation to `/api/v1/metadata`, `/api/v1/settings`, and `/api/v1/live`.
    4.  Only after explicit user approval to set `SPRSUN_CONTROL_ENABLED=true`, run one reversible `+0.1 °C` live check (`heating_setpoint`: `28.5 -> 28.6 -> 28.5 °C`), confirm `succeeded` in `control_audit_log`, immediate `config_snapshots` refresh before completion, and physical Carel panel agreement.

--------------------------------------------------------------------------------

*Drafted with EGM*
