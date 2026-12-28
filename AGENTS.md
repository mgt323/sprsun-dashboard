# Repository Agent Guidelines (`sprsun-dashboard`)

## Project Purpose
Local monitoring and analysis for a **Sprsun Select CGK-025V3L** (3-phase, R32, Carel controller, FW 2325) accessed via an **Elfin-EW11/EW11A** RS485↔Modbus TCP gateway (`192.168.0.207:502`, Unit ID `1`).

Read `docs/STATUS.md` at the start of a session for current phase context, physical topology, and open items. Append a concise journal entry to `docs/STATUS.md` when completing major milestones.

## Hard Safety Constraints
1. **Quarantined Write Gate (Phase 4b):**
   - `write_coil` and `write_register` (single-register `FC05`/`FC06`) are permitted **solely** inside `src/sprsun_monitor/modbus/write_gate.py` (`ControlledModbusClient`, gated by default-off `SPRSUN_CONTROL_ENABLED=false`).
   - `write_coils`, `write_registers`, `mask_write_register`, `readwrite_registers`, and all write PDU request classes remain banned everywhere in `src/`.
   - `ReadOnlyModbusClient` exposes strictly `FC01`–`FC04` read methods; `api/`, `discovery/`, `weather/`, `storage/`, `registers/`, `energy/`, and `recording/` must never import `write_gate`.
   - `tests/test_readonly_guard.py` enforces the AST write-symbol & import-isolation guards, and `tests/test_api.py` enforces the exact 4-route non-`GET` OpenAPI allowlist (`POST /api/v1/control/preview`, `POST /api/v1/control/commands`, `POST /api/v1/control/commands/{command_id}/cancel`, `PUT /api/v1/calibration`). Both must pass before every commit.
2. **Never poll or write to live hardware unprompted:**
   - Do not send live Modbus queries or writes to the Elfin-EW11 unless explicitly requested by the user. Use `--mock`, `--replay <file.jsonl>`, or unit tests for offline development and verification.
3. **Carel + Elfin-EW11 Bus Hygiene:**
   - Respect conservative defaults: `timeout_ms = 2500` (Wi-Fi link can exhibit 600–1000 ms latency spikes), `delay_ms = 200` (monotonic inter-request pacing), `retries = 1`, and compact coalesced block reads.

## Git & Commit Discipline
- **Atomic commits required:** Each logical step or change MUST be committed as a separate, self-contained atomic commit using Conventional Commits (e.g., `feat(reader): ...`, `chore(config): ...`, `test: ...`, `docs: ...`).
- Every commit should leave the repository in a clean, passing state (`uv run ruff check src tests` and `uv run pytest -v`).
- Never commit `.env` or raw `dumps/*.jsonl` files (kept ignored in `.gitignore`).

## Architecture & Stage 2–4 Extensibility
- Keep core packages (`src/sprsun_monitor/modbus/`, `registers/`, `recording/`, `discovery/`) completely decoupled from the CLI (`cli/`) so Stage 2 (`poller/`, `storage/` TimescaleDB + kWh energy integration), Stage 3 (`api/` / Grafana), and Stage 4 (`analytics/`) can import them directly.
- Keep unit tests decoupled from the live `config/registers.yaml` via fixtures in `tests/conftest.py`, while retaining schema validation tests for `config/registers.yaml`.
- Only mark entries `verified: true` in `config/registers.yaml` after physical panel confirmation.

## Development & Verification Commands (Windows PowerShell 5.1)
- Do not use `&&` or `||` in Windows PowerShell 5.1; chain commands with `; if ($?) { ... }`.
- Standard verification sequence:
  ```powershell
  uv run ruff check src tests; if ($?) { uv run pytest -v }
  ```
