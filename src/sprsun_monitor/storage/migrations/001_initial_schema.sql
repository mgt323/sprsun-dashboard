-- Phase 2 initial transactional schema for Sprsun Select CGK-025V3L monitoring.
-- Strictly transactional: Continuous Aggregates and Grafana views belong to Phase 3.

CREATE EXTENSION IF NOT EXISTS timescaledb;

CREATE TABLE IF NOT EXISTS telemetry_fast (
    ts TIMESTAMPTZ PRIMARY KEY,

    -- Verified numeric telemetry
    inlet_temp_c DOUBLE PRECISION,
    outlet_temp_c DOUBLE PRECISION,
    outdoor_temp_c DOUBLE PRECISION,
    discharge_gas_temp_c DOUBLE PRECISION,
    suction_gas_temp_c DOUBLE PRECISION,
    hot_water_temp_c DOUBLE PRECISION,
    coil_temp_c DOUBLE PRECISION,
    evaporation_temp_c DOUBLE PRECISION,
    suction_superheat_k DOUBLE PRECISION,
    discharge_pressure_bar DOUBLE PRECISION,
    suction_pressure_bar DOUBLE PRECISION,
    fan_output_pct DOUBLE PRECISION,
    pump_output_pct DOUBLE PRECISION,
    comp_req_capacity_pct DOUBLE PRECISION,
    comp_act_capacity_pct DOUBLE PRECISION,
    comp_act_speed_rps DOUBLE PRECISION,
    motor_power_kw DOUBLE PRECISION,
    motor_current_a DOUBLE PRECISION,

    -- Verified integer telemetry
    dc_fan1_output_rpm INTEGER,
    dc_fan1_feedback_rpm INTEGER,
    dc_fan2_output_rpm INTEGER,
    dc_fan2_feedback_rpm INTEGER,
    motor_voltage_v INTEGER,

    -- Verified discrete outputs
    do2_fan_low_speed BOOLEAN,
    do6_crank_heater BOOLEAN,

    -- Raw & unverified capture
    candidates JSONB NOT NULL DEFAULT '{}'::jsonb,
    raw_fc02_0_14_mask INTEGER,
    raw_fc02_178_186_mask INTEGER,

    -- Reserved future physical 3-phase DIN energy meter hooks
    ext_power_w DOUBLE PRECISION,
    ext_energy_kwh DOUBLE PRECISION,

    -- Pre-integrated trapezoidal basis columns
    interval_s DOUBLE PRECISION,
    gap_capped BOOLEAN NOT NULL DEFAULT FALSE,
    valid_hours DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    compressor_run_hours DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    motor_kwh_raw DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    motor_vi_kvah DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    fan_on_hours DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    fan_cubic_hours DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    pump_on_hours DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    pump_cubic_hours DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    chassis_heater_hours DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    crank_heater_hours DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    backup_heater_hours DOUBLE PRECISION NOT NULL DEFAULT 0.0,

    -- Per-cycle link stats
    poll_latency_ms DOUBLE PRECISION NOT NULL,
    recovered_retries INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0
);

SELECT create_hypertable(
    'telemetry_fast',
    by_range('ts', INTERVAL '7 days'),
    if_not_exists => TRUE
);

CREATE TABLE IF NOT EXISTS poll_diagnostics (
    ts TIMESTAMPTZ NOT NULL,
    tier TEXT NOT NULL CHECK (tier IN ('fast', 'slow')),
    ok BOOLEAN NOT NULL,
    poll_latency_ms DOUBLE PRECISION NOT NULL,
    batches_count INTEGER NOT NULL,
    recovered_retries INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    errors JSONB NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (ts, tier)
);

SELECT create_hypertable(
    'poll_diagnostics',
    by_range('ts', INTERVAL '7 days'),
    if_not_exists => TRUE
);

CREATE TABLE IF NOT EXISTS config_snapshots (
    id BIGSERIAL PRIMARY KEY,
    ts TIMESTAMPTZ NOT NULL,
    fingerprint TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (reason IN ('startup', 'changed', 'audit')),
    blocks JSONB NOT NULL,
    diff JSONB NOT NULL DEFAULT '{}'::jsonb,
    poll_latency_ms DOUBLE PRECISION NOT NULL,
    recovered_retries INTEGER NOT NULL DEFAULT 0,
    UNIQUE (ts, reason)
);

CREATE INDEX IF NOT EXISTS idx_config_snapshots_ts_desc
    ON config_snapshots (ts DESC);

CREATE TABLE IF NOT EXISTS power_calibration (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    is_active BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    notes TEXT,

    inverter_efficiency DOUBLE PRECISION NOT NULL DEFAULT 0.95
        CHECK (inverter_efficiency > 0 AND inverter_efficiency <= 1),
    motor_pf DOUBLE PRECISION NOT NULL DEFAULT 0.92
        CHECK (motor_pf > 0 AND motor_pf <= 1),
    inverter_active_overhead_w DOUBLE PRECISION NOT NULL DEFAULT 25.0
        CHECK (inverter_active_overhead_w >= 0),
    fan_idle_w DOUBLE PRECISION NOT NULL DEFAULT 5.0
        CHECK (fan_idle_w >= 0),
    fan_max_w DOUBLE PRECISION NOT NULL DEFAULT 120.0
        CHECK (fan_max_w >= 0),
    fan_ref_rpm DOUBLE PRECISION NOT NULL DEFAULT 800.0
        CHECK (fan_ref_rpm > 0),
    pump_min_w DOUBLE PRECISION NOT NULL DEFAULT 15.0
        CHECK (pump_min_w >= 0),
    pump_var_w DOUBLE PRECISION NOT NULL DEFAULT 60.0
        CHECK (pump_var_w >= 0),
    chassis_heater_w DOUBLE PRECISION NOT NULL DEFAULT 0.0
        CHECK (chassis_heater_w >= 0),
    crank_heater_w DOUBLE PRECISION NOT NULL DEFAULT 40.0
        CHECK (crank_heater_w >= 0),
    backup_heater_w DOUBLE PRECISION NOT NULL DEFAULT 3000.0
        CHECK (backup_heater_w >= 0),
    standby_w DOUBLE PRECISION NOT NULL DEFAULT 18.0
        CHECK (standby_w >= 0),
    default_comp_model TEXT NOT NULL DEFAULT 'vi'
        CHECK (default_comp_model IN ('vi', 'direct'))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_power_calibration_active
    ON power_calibration (is_active)
    WHERE is_active;

INSERT INTO power_calibration (name, is_active, notes)
VALUES (
    'default',
    TRUE,
    'Initial Phase 2 defaults; chassis_heater_w=0 until D05 (FC02@9) is physically confirmed.'
)
ON CONFLICT (name) DO NOTHING;
