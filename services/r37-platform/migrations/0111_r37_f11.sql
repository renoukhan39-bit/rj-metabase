CREATE TABLE IF NOT EXISTS rj_metabase_telemetry_slo_windows_f11 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    service_name TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    sampled_decision TEXT NOT NULL,
    is_anomaly INTEGER NOT NULL DEFAULT 0,
    latency_ms REAL NOT NULL DEFAULT 0.0,
    cost_units REAL NOT NULL DEFAULT 0.0,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f11_tenant_idem
    ON rj_metabase_telemetry_slo_windows_f11 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f11_tenant_active
    ON rj_metabase_telemetry_slo_windows_f11 (tenant_id, deleted_at, created_at);
