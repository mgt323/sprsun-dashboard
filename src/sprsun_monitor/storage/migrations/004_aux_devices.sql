-- Phase 4e additive migration: generic auxiliary LAN device telemetry and diagnostics.
-- Leaves migrations 001-003 untouched and keeps aux diagnostics separate from poll_diagnostics.

CREATE TABLE IF NOT EXISTS aux_device_readings (
    ts TIMESTAMPTZ NOT NULL,
    device_key TEXT NOT NULL,
    role TEXT NOT NULL,
    temp_c DOUBLE PRECISION,
    setpoint_c DOUBLE PRECISION,
    humidity_pct DOUBLE PRECISION,
    power_w DOUBLE PRECISION,
    voltage_v DOUBLE PRECISION,
    current_ma DOUBLE PRECISION,
    switch_on BOOLEAN,
    is_heating BOOLEAN,
    raw_dps JSONB NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (ts, device_key)
);

SELECT create_hypertable(
    'aux_device_readings',
    by_range('ts', INTERVAL '7 days'),
    if_not_exists => TRUE
);

CREATE INDEX IF NOT EXISTS idx_aux_device_readings_device_ts_desc
    ON aux_device_readings (device_key, ts DESC);

CREATE INDEX IF NOT EXISTS idx_aux_device_readings_role_ts_desc
    ON aux_device_readings (role, ts DESC);

CREATE TABLE IF NOT EXISTS aux_poll_diagnostics (
    id BIGSERIAL PRIMARY KEY,
    ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    device_key TEXT NOT NULL,
    ok BOOLEAN NOT NULL,
    latency_ms DOUBLE PRECISION,
    error_message TEXT
);

CREATE INDEX IF NOT EXISTS idx_aux_poll_diagnostics_device_ts_desc
    ON aux_poll_diagnostics (device_key, ts DESC);
