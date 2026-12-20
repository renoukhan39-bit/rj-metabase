CREATE TABLE IF NOT EXISTS rj_metabase_ci_quality_snapshots_f15 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    suite_name TEXT NOT NULL,
    git_sha TEXT NOT NULL,
    gate_verdict TEXT NOT NULL,
    pass_rate_pct REAL NOT NULL DEFAULT 0.0,
    p95_latency_ms REAL NOT NULL DEFAULT 0.0,
    signed_report_ed25519 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f15_tenant_idem
    ON rj_metabase_ci_quality_snapshots_f15 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f15_tenant_active
    ON rj_metabase_ci_quality_snapshots_f15 (tenant_id, deleted_at, created_at);
