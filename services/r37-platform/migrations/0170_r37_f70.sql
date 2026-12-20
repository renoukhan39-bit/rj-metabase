CREATE TABLE IF NOT EXISTS rj_metabase_dashboard_profilers_f70 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    profiler_slug TEXT NOT NULL,
    dashboard_id TEXT NOT NULL,
    slow_threshold_ms INTEGER NOT NULL DEFAULT 2000,
    profiles_run INTEGER NOT NULL DEFAULT 0,
    profiler_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f70_tenant_idem
    ON rj_metabase_dashboard_profilers_f70 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f70_tenant_active
    ON rj_metabase_dashboard_profilers_f70 (tenant_id, deleted_at, created_at);
