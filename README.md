# Sprsun Select CGK-025V3L — Read-Only Discovery & Core Pipeline

Strictly **read-only** Python 3.13 (`pymodbus`) monitoring toolkit and Phase 2 core pipeline for a
**Sprsun Select CGK-025V3L** (3-phase, R32, Carel controller, FW 2325) accessed via an
**Elfin-EW11/EW11A** RS485↔Modbus TCP gateway (`192.168.0.207:502`, Unit ID `1`).

## Safety Guarantee (Zero Writes)

- `ReadOnlyModbusClient` exposes only `FC01`–`FC04` read methods (`read_coils`,
  `read_discrete_inputs`, `read_holding_registers`, `read_input_registers`).
- `tests/test_readonly_guard.py` parses every source file under `src/` with `ast` and fails if any
  `write_*`, `mask_write_*`, or `readwrite_*` symbol appears.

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

Opt-in TimescaleDB end-to-end integration tests require Docker:

```powershell
docker compose up -d --wait timescaledb; if ($?) { $env:SPRSUN_TEST_DB_URL = "postgresql://sprsun:<password>@127.0.0.1:5432/sprsun"; uv run pytest -m integration -v }
```

## Roadmap

- **Phase 1:** Safe discovery, live diff, JSONL recording/replay, canonical `registers.yaml`.
- **Phase 2 (this repo):** Two-tier read-only `poller/`, `storage/` (TimescaleDB hypertables + migrations), `energy/` (virtual power model + gap-capped trapezoidal basis integration), Docker Compose stack.
- **Phase 3:** Continuous Aggregates, Grafana dashboards & API.
- **Phase 4:** AI diagnostics & efficiency analysis.
