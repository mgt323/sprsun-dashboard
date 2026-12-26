# Sprsun Select CGK-025V3L — Phase 1 Read-Only Discovery Toolkit

Strictly **read-only** Python 3.13 (`pymodbus`) toolkit for discovering, verifying, and recording
Modbus telemetry from a **Sprsun Select CGK-025V3L** (3-phase, R32, Carel controller) via an
**Elfin-EW11/EW11A** RS485↔Modbus TCP gateway.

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

Default `.env` targets `192.168.0.207:502`, Unit ID `1`, standard Modbus TCP (`tcp`), `timeout=1000ms`,
and `delay=200ms` between every request. Use `--framer rtu-over-tcp` if your EW11 is configured for
transparent RTU-over-TCP.

## Offline Demo (Built-in Carel Simulator)

```powershell
uv run sprsun validate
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
2. Run a cautious first probe against the EW11:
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

## Roadmap

- **Phase 1 (this repo):** Safe discovery, live diff, JSONL recording/replay, canonical `registers.yaml`.
- **Stage 2:** `poller/` + `storage/` (TimescaleDB + kWh energy integration) reusing `modbus/`, `registers/`, and `recording/`.
- **Stage 3:** Grafana dashboards & API.
- **Stage 4:** AI diagnostics & efficiency analysis.
