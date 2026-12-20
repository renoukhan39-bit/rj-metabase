CREATE TABLE IF NOT EXISTS rj_metabase_platform_integration_bindings_f40 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    platform_id TEXT NOT NULL,
    binding_status TEXT NOT NULL DEFAULT 'BOUND',
    zed_token TEXT NOT NULL,
    fallback_timeout_ms INTEGER NOT NULL DEFAULT 250,
    sealed_oidc_secret_ct TEXT NOT NULL DEFAULT '',
    binding_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f40_tenant_idem
    ON rj_metabase_platform_integration_bindings_f40 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f40_tenant_active
    ON rj_metabase_platform_integration_bindings_f40 (tenant_id, deleted_at, created_at);
