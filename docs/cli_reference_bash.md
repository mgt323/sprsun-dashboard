# CLI Reference (Bash / POSIX Shell)

Command reference for `sprsun` (`uv run sprsun`), Docker Compose operations, and tests in
**Bash** (Linux / macOS / WSL / Git Bash). For Windows PowerShell 5.1, see
[cli_reference_powershell.md](cli_reference_powershell.md).

> **Single-client Elfin-EW11 warning:** Stop `poller` (`docker compose stop poller`) before running
> live Phase 1 Modbus commands (`scan`, `diff`, `read`, `record`). Querying TimescaleDB (`energy`,
> `db`) or using the API-backed commands (`set`, `control`, `calibration`) is safe while `poller`
> runs.

---

## 1. Setup & Environment

```bash
uv sync --all-groups
cp .env.example .env
# Edit .env and set SPRSUN_DB_PASSWORD (and SPRSUN_AUX_KEY_* for Phase 4e)
```

---

## 2. Docker Compose Stack

```bash
# Start full stack (timescaledb, poller, weather, api, aux)
docker compose up -d

# Check status and logs
docker compose ps
docker compose logs -f poller
docker compose logs -f aux

# Scoped rebuild & redeploy (without touching unrelated services)
docker compose build api && docker compose up -d --no-deps api
docker compose build api poller && docker compose up -d --no-deps api poller
docker compose build aux api && docker compose up -d --no-deps aux api

# Recreate poller + api after changing SPRSUN_CONTROL_ENABLED in .env
docker compose up -d --no-deps --force-recreate poller api
```

---

## 3. Validation & Offline Testing

```bash
# Validate register map (config/registers.yaml)
uv run sprsun validate
uv run sprsun validate --registers config/registers.yaml

# Validate auxiliary Tuya devices config (config/aux_devices.yaml)
uv run sprsun aux validate
uv run sprsun aux validate --require-keys

# Lint + offline unit tests (excludes @pytest.mark.integration)
uv run ruff check src tests && uv run pytest -v

# Build wheel package check
uv build --wheel
```

### Opt-In TimescaleDB Integration Tests

Always run integration tests against an isolated `sprsun_test` database:

```bash
docker compose exec timescaledb psql -U sprsun -d postgres -c "CREATE DATABASE sprsun_test;"
SPRSUN_TEST_DB_URL="postgresql://sprsun:<password>@127.0.0.1:5432/sprsun_test" \
  uv run pytest -m integration -v
```

---

## 4. Database & Migrations (`sprsun db`)

```bash
uv run sprsun db status
uv run sprsun db migrate

# Override DSN explicitly
uv run sprsun db status --db-url "postgresql://sprsun:<password>@127.0.0.1:5432/sprsun"
```

---

## 5. Core Services (`poll`, `serve`, `weather`, `aux poll`)

```bash
# Two-tier Modbus poller
uv run sprsun poll --mock --once --dry-run
uv run sprsun poll --fast-interval 25 --slow-interval 900 --max-gap 300

# FastAPI query layer + static ECharts dashboard
uv run sprsun serve --host 127.0.0.1 --port 8080 --display-tz Europe/Warsaw

# Open-Meteo weather sync
uv run sprsun weather --once
uv run sprsun weather --poll-interval 3600 --past-days 7 --forecast-days 3 --model icon_seamless

# Auxiliary LAN Tuya telemetry worker (read-only)
uv run sprsun aux poll --mock --once --dry-run
uv run sprsun aux poll --once
uv run sprsun aux poll --interval 60
```

---

## 6. Energy Queries (`sprsun energy`)

```bash
# Query TimescaleDB (last 24h by default)
uv run sprsun energy
uv run sprsun energy --since 7d --bucket 1d --tz Europe/Warsaw
uv run sprsun energy --since 48h --bucket 1h --model direct --tz Europe/Warsaw
uv run sprsun energy --from 2026-12-27T00:00:00 --to 2027-01-02T00:00:00 --bucket 1d --tz Europe/Warsaw --json

# Offline JSONL replay (raw bucket only)
uv run sprsun energy --replay dumps/session.jsonl
uv run sprsun energy --replay dumps/session.jsonl --model vi --json
```

---

## 7. Gated Control (`sprsun set` & `sprsun control`)

API-backed commands use `SPRSUN_API_URL` (default `http://127.0.0.1:8080`) or `--api-url`.

```bash
# Inspect kill-switch, poller health, rate budgets, and allowlist
uv run sprsun control status
uv run sprsun control status --api-url http://127.0.0.1:8080 --json

# List commands, inspect one command + audit timeline, cancel queued, view audit log
uv run sprsun control list --limit 20
uv run sprsun control list --status succeeded --key heating_setpoint
uv run sprsun control show 12
uv run sprsun control cancel 15
uv run sprsun control audit --limit 30 --key eco_heat_y2_temp

# Offline mock preview/write (no DB or hardware touched)
uv run sprsun set heating_setpoint 29.0 --mock --dry-run --yes
uv run sprsun set heating_setpoint 29.0 --mock --locked

# Live API-backed dry run & write (requires SPRSUN_CONTROL_ENABLED=true for non-dry-run)
uv run sprsun set heating_setpoint 29.0 --dry-run
uv run sprsun set heating_setpoint 29.0 --reason "comfort test" --ttl 60 --wait-timeout 60
uv run sprsun set work_mode Heating --no-wait --json
```

---

## 8. Power & COP Calibration (`sprsun calibration`)

DB-backed calibration edits apply retroactively to energy and COP queries and are independent of
`SPRSUN_CONTROL_ENABLED`.

```bash
uv run sprsun calibration show
uv run sprsun calibration show --json

uv run sprsun calibration set --set pump_min_w=93.0 --set pump_var_w=0.0 --notes "Speed 3 AC pump"
uv run sprsun calibration set --set estimated_flow_lpm=16.5 --set glycol_heat_cap_wh_per_l_k=1.07 --yes
uv run sprsun calibration set --clear-notes --yes
```

---

## 9. Phase 1 Modbus Discovery & Recording

Stop `poller` before running **live** commands (`docker compose stop poller`), and restart it when
finished (`docker compose start poller`).

```bash
# Adaptive safe scan (FC01-FC04)
uv run sprsun scan --mock --fc 3 --range 0:400
uv run sprsun scan --fc 1 --fc 3 --range 0:500 --block-size 10 --fallback-mode bisect --record dumps/scan.jsonl

# Live diff against panel
uv run sprsun diff --mock --from-map --cycles 3 --interval 0.5
uv run sprsun diff --fc 3 --range 0:350 --ignore 3:18 --ignore 3:19 --record dumps/diff_session.jsonl --note "A/B test"

# Read & decode registers.yaml
uv run sprsun read --mock --tier fast
uv run sprsun read --group temperatures --verified-only
uv run sprsun read --replay dumps/session.jsonl --tier slow --hide-missing --json

# Record, replay, and compare JSONL fixtures
uv run sprsun record --mock --cycles 2 --out dumps/mock.jsonl --note "smoke"
uv run sprsun replay dumps/mock.jsonl --decode
uv run sprsun compare dumps/a.jsonl dumps/b.jsonl --cycle-a first --cycle-b last --fc 3

# Import community CSV candidates (always saved with verified: false)
uv run sprsun import-csv reference/community.csv --out config/registers.yaml --merge
```
