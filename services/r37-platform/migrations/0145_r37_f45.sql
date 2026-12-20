CREATE TABLE IF NOT EXISTS rj_metabase_semantic_sql_copilot_f45 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    model_namespace TEXT NOT NULL,
    selected_metric TEXT NOT NULL,
    needs_clarification INTEGER NOT NULL DEFAULT 0,
    compiled_sql TEXT NOT NULL,
    plan_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f45_tenant_idem
    ON rj_metabase_semantic_sql_copilot_f45 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f45_tenant_active
    ON rj_metabase_semantic_sql_copilot_f45 (tenant_id, deleted_at, created_at);
