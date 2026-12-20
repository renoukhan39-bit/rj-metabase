CREATE TABLE IF NOT EXISTS rj_metabase_variance_trees_f50 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    metric_name TEXT NOT NULL,
    baseline_value REAL NOT NULL,
    current_value REAL NOT NULL,
    total_delta REAL NOT NULL,
    max_buckets INTEGER NOT NULL DEFAULT 20,
    pruned_bucket_count INTEGER NOT NULL DEFAULT 0,
    tree_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f50_tenant_idem
    ON rj_metabase_variance_trees_f50 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f50_tenant_active
    ON rj_metabase_variance_trees_f50 (tenant_id, deleted_at, created_at);
