-- Phase 4b additive migration: COP thermal calibration columns, control queue, and audit log.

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
