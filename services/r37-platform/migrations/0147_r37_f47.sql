CREATE TABLE IF NOT EXISTS rj_metabase_clickhouse_funnels_f47 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    funnel_name TEXT NOT NULL,
    cohort_key TEXT NOT NULL,
    step_count INTEGER NOT NULL,
    max_scan_rows INTEGER NOT NULL,
    sealed_dsn_secret_ct TEXT NOT NULL DEFAULT '',
    funnel_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f47_tenant_idem
    ON rj_metabase_clickhouse_funnels_f47 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f47_tenant_active
    ON rj_metabase_clickhouse_funnels_f47 (tenant_id, deleted_at, created_at);
