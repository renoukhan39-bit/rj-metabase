CREATE TABLE IF NOT EXISTS rj_metabase_web_workspaces_f75 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    workspace_slug TEXT NOT NULL,
    auth_provider TEXT NOT NULL DEFAULT 'OIDC',
    jvm_pool_max_mb INTEGER NOT NULL DEFAULT 2048,
    max_concurrent_queries INTEGER NOT NULL DEFAULT 32,
    provisions_count INTEGER NOT NULL DEFAULT 0,
    workspace_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f75_tenant_idem
    ON rj_metabase_web_workspaces_f75 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f75_tenant_active
    ON rj_metabase_web_workspaces_f75 (tenant_id, deleted_at, created_at);
