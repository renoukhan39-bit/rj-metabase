CREATE TABLE IF NOT EXISTS rj_metabase_web_workspace_sessions_f38 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    user_id TEXT NOT NULL,
    active_route TEXT NOT NULL,
    theme_token_set TEXT NOT NULL DEFAULT 'light',
    standalone_mode INTEGER NOT NULL DEFAULT 1,
    session_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f38_tenant_idem
    ON rj_metabase_web_workspace_sessions_f38 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f38_tenant_active
    ON rj_metabase_web_workspace_sessions_f38 (tenant_id, deleted_at, created_at);
