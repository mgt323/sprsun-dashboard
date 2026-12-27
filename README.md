# Sprsun Select CGK-025V3L — Read-Only Monitor & Dashboard

Strictly **read-only** Python 3.13 (`pymodbus`) monitoring toolkit, Phase 2 core pipeline, and
Phase 3 FastAPI + static Apache ECharts dashboard for a **Sprsun Select CGK-025V3L** (3-phase, R32,
Carel controller, FW 2325) accessed via an **Elfin-EW11/EW11A** RS485↔Modbus TCP gateway
(`192.168.0.207:502`, Unit ID `1`).

## Safety Guarantee (Zero Writes)

- `ReadOnlyModbusClient` exposes only `FC01`–`FC04` read methods (`read_coils`,
  `read_discrete_inputs`, `read_holding_registers`, `read_input_registers`).
- `tests/test_readonly_guard.py` parses every source file under `src/` with `ast` and fails if any
  `write_*`, `mask_write_*`, or `readwrite_*` symbol appears.
- The Phase 3 FastAPI service exposes `GET`-only routes (verified by `tests/test_api.py`) over a
  PostgreSQL pool configured with `default_transaction_read_only = on`.

## Setup

```powershell
uv sync --all-groups
Copy-Item .env.example .env
```

Edit `.env` and set a strong `SPRSUN_DB_PASSWORD`. Default Modbus settings target
`192.168.0.207:502`, Unit ID `1`, standard Modbus TCP (`tcp`), `timeout=2500ms`, and `delay=200ms`
between every request.

## Phase 2 Quickstart (Docker Compose)

> **Single-client Elfin-EW11 warning:** Stop the `poller` container (`docker compose stop poller`)
> before running live Phase 1 CLI commands (`sprsun scan`, `sprsun read`, `sprsun diff`) to avoid
> RS485 framing collisions on the Elfin-EW11 gateway. Query TimescaleDB with `sprsun energy` while
> the poller is running.

```powershell
docker compose up -d
uv run sprsun db status
uv run sprsun energy --since 24h --bucket 1h
```

The `poller` service runs pending transactional migrations automatically on startup, captures
two-tier telemetry (`fast` every `25 s`, `slow` config snapshots at startup and every `15 min`),
and exposes a heartbeat healthcheck at `/tmp/poller.healthy`.

To run migrations manually:

```powershell
uv run sprsun db migrate
uv run sprsun db status
```

## Phase 3 Dashboard & Query API

Phase 3 adds a strictly read-only **FastAPI** service and zero-build static **Apache ECharts 5.6.0**
dashboard (`api` container on `sprsun_net`, port `8080`) with no external CDN requests. It reuses
`energy/integrator.py` and `storage/` directly over a pooled PostgreSQL connection configured with
`default_transaction_read_only = on` and `statement_timeout = 15000 ms`.

- **Docker Compose (full stack):** `docker compose up -d` starts `timescaledb`, `poller`, and `api`.
  To rebuild/start only the dashboard while leaving a live `poller` untouched:
  ```powershell
  docker compose build api; if ($?) { docker compose up -d api }
  ```
- **Access:** Open `http://<host>:8080` from desktop or mobile browsers on your home LAN (or
  remotely over Tailscale VPN; do **not** port-forward port `8080` to the public internet).
- **Local dev server:**
  ```powershell
  uv run sprsun serve --host 127.0.0.1 --port 8080 --display-tz Europe/Warsaw
  ```
- **Local-time daily CLI energy rollups:**
  ```powershell
  uv run sprsun energy --since 7d --bucket 1d --tz Europe/Warsaw
  ```
- **Environment variables (`.env`):**
  - `SPRSUN_API_HOST` (default `0.0.0.0`)
  - `SPRSUN_API_PORT` (default `8080`)
  - `SPRSUN_API_DISPLAY_TIMEZONE` (default `Europe/Warsaw`, used for local-time `1d` buckets and UI formatting)
  - `SPRSUN_API_STATEMENT_TIMEOUT_MS` (default `15000`, separate from the poller's `5000 ms` timeout)
- **Key Phase 3.1 dashboard & API capabilities:**
  - Server-side operating-state classification (`heating`, `defrost`, `standby`, `shutdown`) and trailing 60-min OLS DHW slope (`°C/h`) on `GET /api/v1/live`, plus columnar `series.operating_state` on raw `GET /api/v1/telemetry`.
  - Simplified Overview: 4 KPI cards (including local-day `Today kWh`), 6-pill live actuator strip, collapsible `<details>` technical drawer (`B4`–`B7`, `B9`, superheat, EEV steps), and 3 synchronized ECharts panels (`Temperatures °C` with toggleable **Heating / Defrost** bands + `Shutdown` shading, dedicated `Hydraulic ΔT (K)`, and `Power & Modulation`).
  - `FC02` discrete inputs & relays timeline (`stepped` / `duty_cycle %`) relocated to the **Diagnostics & System** tab; `query_fouling_daily()` excludes defrost rows and the 3-minute post-defrost `B3` thermal-soak tail.
  - Energy tab adds `GET /api/v1/energy/temperature-profile` driving side-by-side **Active Heating Power vs. Outdoor Temp** (`15m`/`1h` clean active-heating buckets colored by Return `B1`) and **Daily Energy Signature (1d)** (client-side `Total kWh | Compressor kWh` toggle, defrost-count coloring, and gated OLS fit at `≥5` complete days & `≥4.0 °C` spread).

## Retroactive Virtual Power Calibration

`telemetry_fast` stores linear pre-integrated trapezoidal basis columns with a gap cap
(`SPRSUN_POLL_MAX_GAP_S=300`), so Wi-Fi/host outages never fabricate kWh. Calibration constants live
in `power_calibration` and apply immediately across all historical rows without rewriting history:

```sql
UPDATE power_calibration
SET pump_var_w = 55.0,
    fan_ref_rpm = 820.0,
    motor_pf = 0.90,
    updated_at = now(),
    notes = 'Updated after clamp-meter check'
WHERE is_active = TRUE;
```

### Virtual Power Accuracy Notes & Caveats

- **Idle current offset:** `compressor_actual_speed_rps == 0` or `motor_voltage_v == 0` zeroes
  compressor basis energy to eliminate the Carel ~0.2 A idle offset.
- **Unverified `D05` (chassis heater, `FC02@9`):** `chassis_heater_w` defaults to `0.0` until
  physically confirmed to avoid ~1.92 kWh/day phantom draw.
- **Unmapped auxiliary loads:** `D09` (backup electric heater, 3–6 kW) and `D08` (terminal pump)
  remain estimation blind spots until correlated from `raw_fc02_0_14_mask` /
  `raw_fc02_178_186_mask`.
- **Frozen controller clock:** `FC03 182..187` stays frozen on FW 2325; host UTC timestamps are
  strictly authoritative.

## Offline CLI & Demo Commands

```powershell
uv run sprsun validate
uv run sprsun poll --mock --once --dry-run
uv run sprsun energy --replay dumps/session.jsonl
uv run sprsun read --mock
uv run sprsun scan --mock --fc 3 --range 0:120 --record dumps/mock_scan.jsonl --note "Offline demo" --panel "supply_c=38.5"
uv run sprsun replay dumps/mock_scan.jsonl
uv run sprsun diff --mock --fc 3 --range 0:120 --cycles 3 --interval 0.2
```

## Live Discovery Workflow

1. Drop the `remcovn/ha-sprsun-modbus` CSV into `reference/` and seed `config/registers.yaml`:
   ```powershell
   uv run sprsun import-csv reference/<file>.csv --out config/registers.yaml
   ```
2. Run a cautious first probe against the EW11 (with `poller` stopped):
   ```powershell
   uv run sprsun scan --fc 3 --range 0:50 --delay-ms 250 --record dumps/first_live_probe.jsonl --note "Initial EW11 check"
   ```
3. Run live-diff while observing the physical panel:
   ```powershell
   uv run sprsun diff --fc 3 --range 0:120 --delay-ms 250 --record dumps/live_diff.jsonl
   ```
4. Mark confirmed addresses `verified: true` in `config/registers.yaml` and check them with:
   ```powershell
   uv run sprsun read --verified-only
   ```

## Testing

Default unit tests are strictly offline (no Docker or live hardware required):

```powershell
uv run ruff check src tests; if ($?) { uv run pytest -v }
```

Opt-in TimescaleDB end-to-end integration tests require Docker and MUST target an isolated
`sprsun_test` database (never the live `sprsun` database actively written by `poller`; the test
suite includes a safety guard that fails if the target DB name is `sprsun` unless
`SPRSUN_ALLOW_LIVE_DB_TEST=1` is explicitly set):

```powershell
docker compose exec timescaledb psql -U sprsun -d postgres -c "CREATE DATABASE sprsun_test;"
$env:SPRSUN_TEST_DB_URL = "postgresql://sprsun:<password>@127.0.0.1:5432/sprsun_test"
uv run pytest -m integration -v
```

## Roadmap

- **Phase 1:** Safe discovery, live diff, JSONL recording/replay, canonical `registers.yaml`.
- **Phase 2:** Two-tier read-only `poller/`, `storage/` (TimescaleDB hypertables + migrations), `energy/` (virtual power model + gap-capped trapezoidal basis integration), Docker Compose stack.
- **Phase 3 (merged):** Read-only FastAPI query layer (`api/`, pooled `ReadOnlyStorageRepository`, local-time DST-safe daily rollups, season ΔT fouling watchpoint) and zero-build static dashboard with locally vendored Apache ECharts 5.6.0.
- **Phase 3.1 (PR #4):** Operating-state classification & DHW trend, 3-minute post-defrost fouling exclusion, simplified Overview with toggleable Heating/Defrost bands and dedicated `ΔT (K)` chart, relocated `FC02` Diagnostics timeline, and `GET /api/v1/energy/temperature-profile` side-by-side Energy scatter charts.
- **Phase 4:** Interactive calibration tuning, multivariate COP/fouling analytics, AI diagnostics & alerting.
