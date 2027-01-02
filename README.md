# Sprsun Select CGK-025V3L — Monitor, Analytics & Gated Control Dashboard

Python 3.13 (`pymodbus`) monitoring pipeline, local web dashboard, and gated control/calibration
stack for a **Sprsun Select CGK-025V3L** (3-phase, R32, Carel FW 2325) accessed via an
**Elfin-EW11/EW11A** RS485↔Modbus TCP gateway (`192.168.0.207:502`, Unit ID `1`).

See [docs/STATUS.md](docs/STATUS.md) for full engineering history, physical hydraulic topology,
Modbus register caveats, and open items, [docs/registers_reference.md](docs/registers_reference.md)
for the complete Carel FW 2325 register map (`FC01`/`FC02`/`FC03`) and unconfirmed items, and the
CLI references for [Bash](docs/cli_reference_bash.md) and [PowerShell](docs/cli_reference_powershell.md).

## Safety Guarantee (Quarantined Write Gate)

- `ReadOnlyModbusClient` exposes strictly `FC01`–`FC04` read methods.
- Single-register `write_coil` / `write_register` (`FC05`/`FC06`) are quarantined solely inside
  `src/sprsun_monitor/modbus/write_gate.py` (`ControlledModbusClient`, gated by default-off
  `SPRSUN_CONTROL_ENABLED=false`).
- `tests/test_readonly_guard.py` enforces the AST write-symbol & import-isolation guards across `src/`.
- The FastAPI service keeps its `default_transaction_read_only = on` pool for every `GET` endpoint
  and `POST /api/v1/control/preview`, uses a separate narrow RW pool only for enqueuing/cancelling
  queued commands and calibration updates, and enforces the exact 4-route non-`GET` OpenAPI allowlist
  in `tests/test_api.py`.

## Quickstart (Docker Compose)

```bash
uv sync --all-groups
cp .env.example .env
```

Set a strong `SPRSUN_DB_PASSWORD` in `.env`, then start the full stack (`timescaledb`, `poller`,
`weather`, `api`, `aux`):

```bash
docker compose up -d
uv run sprsun db status
uv run sprsun energy --since 7d --bucket 1d --tz Europe/Warsaw
```

> **Single-client Elfin-EW11 warning:** Stop `poller` (`docker compose stop poller`) before running
> live Phase 1 CLI commands (`scan`, `read`, `diff`). Querying TimescaleDB (`sprsun energy`) or
> using the web UI is safe while `poller` runs.

- **Dashboard:** Open `http://<host>:8080` on your LAN (or over Tailscale; do **not** expose port
  `8080` to the public internet).
- **Scoped dashboard redeploy** (leaves `poller`, `timescaledb`, and `weather` untouched; if you
  change `SPRSUN_CONTROL_ENABLED` in `.env`, also recreate `poller` with
  `docker compose up -d --no-deps --force-recreate poller`):
  ```bash
  docker compose build api && docker compose up -d --no-deps api
  ```
- **Local dev server:**
  ```bash
  uv run sprsun serve --host 127.0.0.1 --port 8080 --display-tz Europe/Warsaw
  ```
- **Manual DB migration:** `uv run sprsun db migrate` (also runs automatically on startup).

### Key Environment Variables (`.env`)

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `SPRSUN_API_HOST` / `SPRSUN_API_PORT` | `0.0.0.0` / `8080` | FastAPI listen address |
| `SPRSUN_API_DISPLAY_TIMEZONE` | `Europe/Warsaw` | Local-time `1d` buckets and UI formatting |
| `SPRSUN_API_STATEMENT_TIMEOUT_MS` | `15000` | Read-only query timeout (separate from poller) |

## Dashboard Highlights

Zero-build, **100% offline** frontend (vendored **Apache ECharts 5.6.0**, system/tabular font
stack, inline SVGs, no external requests) with Polish default and live `PL | EN` switching:

- **Live overview:** Graphite instrument console (dark default, persisted light theme) with a
  single sticky translucent header, collapsible desktop sidebar / mobile floating pill bottom nav,
  `Supply / Return & ΔT` KPI card with verified read-only active setpoint (`FC03@488`), interactive
  `VI | Direct` toggle inside the power KPI card, animated series hydraulic schematic (impeller &
  flow direction reverse during defrost), live actuator strip, collapsible refrigerant/EEV drawer,
  estimated COP / daily SCOP / Carnot ratio, current Open-Meteo conditions with 48 h frost-risk
  forecast, and 3 synchronized charts (`Temperatures`, `ΔT`, `Power & Modulation`).
- **Energy:** Local-day kWh breakdown, monthly/yearly energy consumption & average outdoor
  temperature combo chart (`GET /api/v1/energy/calendar`, Open-Meteo with clean `B3` fallback),
  active heating power vs. outdoor temperature, and daily energy signature (`Total` / `Compressor`
  toggle).
- **Fouling ΔT:** Seasonal steady-state median `ΔT` trend across calibrated compressor power bands
  (excludes defrost and 3-min post-defrost soak).
- **Diagnostics:** EW11/poller latency & retry stats, relay timelines, error log, slow-tier config
  snapshot diffs, and read-only active `power_calibration` view.
- **Settings (`Ustawienia`):** Carel configuration snapshot (`GET /api/v1/settings`) grouped into 6
  sections with verification badges, **3-mode interactive draggable Eco curve editor** (`U12`
  Heating / `U11` Cooling / `U13` DHW with live `B3` operating point marker and two-way sync to
  `P1–P4` inputs in Edit Mode), 7-day `TIMER1`/`TIMER2` matrix, `Timezone 1–4` setpoints, manual
  boiler-room notes, **Control Status & allowlist-gated Modbus Edit Mode** (64 verified `FC05`/`FC06`
  controls incl. `work_mode`/`pump_work_mode`/`fan_mode` enums, `U03` hysteresis, `U04` PID, `U08`
  pump ΔT, `U12` Eco heat curve `X/Y`, `TIMER1` `HH:MM`, consolidated preview/confirm modal,
  sequential runner, `Dry run` toggle), **independent DB Power & COP Calibration editor** (all 16
  fields with local diff confirmation modal and `409` reload), synced **Appearance & Interface**
  card (`PL | EN`, Light/Dark theme, `VI | Direct`, timezone), and a collapsible **Control Queue &
  Audit** drawer (auto-refreshes on open).

## Virtual Power Calibration

`telemetry_fast` stores gap-capped (`SPRSUN_POLL_MAX_GAP_S=300`) linear trapezoidal basis columns,
so updating `power_calibration` (electrical and COP thermal constants) applies retroactively without
rewriting history. Edit it from the **Settings (`Ustawienia`)** tab in the dashboard (independent of
`SPRSUN_CONTROL_ENABLED`) or via the CLI (`uv run sprsun calibration set --set pump_min_w=93.0`), or
directly in SQL:

```sql
UPDATE power_calibration
SET pump_var_w = 0.0,
    fan_ref_rpm = 820.0,
    motor_pf = 0.90,
    updated_at = now(),
    notes = 'Updated after clamp-meter check'
WHERE is_active = TRUE;
```

See [docs/STATUS.md](docs/STATUS.md#3-physical-system--ground-truth-topology) for hardware
ground truth and modeling caveats (idle current offset, `D05`/`D08`/`D09`, frozen controller RTC).

## CLI & Testing

Offline commands (no Docker or live hardware required):

```bash
uv run sprsun validate
uv run sprsun poll --mock --once --dry-run
uv run sprsun energy --replay dumps/session.jsonl
uv run ruff check src tests && uv run pytest -v
```

Opt-in TimescaleDB integration tests **must** target an isolated `sprsun_test` database:

```bash
docker compose exec timescaledb psql -U sprsun -d postgres -c "CREATE DATABASE sprsun_test;"
SPRSUN_TEST_DB_URL="postgresql://sprsun:<password>@127.0.0.1:5432/sprsun_test" \
  uv run pytest -m integration -v
```

## Status & Roadmap

| Phase | Scope | Status |
| :--- | :--- | :--- |
| **1** | Read-only discovery, live diff, JSONL record/replay, `config/registers.yaml` | Done |
| **2** | Two-tier `poller/`, TimescaleDB `storage/`, `energy/` virtual power integrator | Done |
| **3** | Read-only FastAPI query layer & vendored ECharts static dashboard | Done (merged) |
| **3.1** | Operating-state classification, fouling soak exclusion, energy temp profile | Done (merged) |
| **3.2** | Polish default localization & live `PL \| EN` switcher | Done (merged) |
| **3.3** | Open-Meteo `weather` service, frost risk, estimated COP / Carnot analytics | Done (merged) |
| **3.4** | Graphite UI rework, animated schematic, 48 h forecast, chart theming & polish | Done (merged) |
| **4a — Configuration Map (RO)** | Read/map Carel setpoint registers (`FC01`/`FC03`: curve, hysteresis, pump mode, defrost, RTC, `Timezone`), full `config_snapshots`, read-only Settings UI tab (zero risk; resolves `Timezone`, builds catalog for 4b/AI) | Done (merged / PR #9) |
| **4b — Write Gateway (Backend + CLI)** | Write auth, `poller` command queue, verified-register `allowlist`, read-after-write, `control_audit_log`, DB power/COP calibration editing, `sprsun set` CLI | Done (merged / PR #10) |
| **4c — Control & Calibration UI** | Allowlist-gated Modbus Edit Mode + batch preview/confirm modal, independent DB power/COP calibration editor, live queue status & audit history | Done (merged / PR #11) |
| **4d — UI Upgrade & Settings Extension** | Audit drawer auto-refresh, expanded verified register allowlist (`64` writable / `97` verified incl. `U12` Eco curve `X/Y`, `TIMER1` `HH:MM`, `U03` hysteresis, `U04` PID, `U08` pump ΔT, and `work_mode`/`pump_work_mode`/`fan_mode` enum `<select>` support) | Done (merged / PR #12, deployed) |
| **4e — Auxiliary LAN Devices (Read-Only Tuya Telemetry via `aux`)** | Local LAN Tuya Protocol 3.3 read-only telemetry (`aux`) for Moes BHT-002 indoor thermostat & LSP-16DL DHW immersion heater plug, `004_aux_devices.sql`, read-only API & trapezoidal heater accounting, and UI integration | Done (deployed) |
| **4f — Smart Plug Control & Power Calibration** | Gated relay control for `dhw_heater_plug` (LSP-16DL), BL0937 power readout calibration (noise/offset/scale), and UI updates | Planned (deferred pending ≥14 days of `aux` baseline data) |
| **5 — Analytics & AI Recommendations** | Analysis of ≥2–3 weeks of weather-enriched data, periodic reports, setpoint adjustment proposals with rationale (optional approval via 4c modal) | Planned |
