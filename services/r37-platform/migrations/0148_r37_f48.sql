CREATE TABLE IF NOT EXISTS rj_metabase_action_writebacks_f48 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    action_name TEXT NOT NULL,
    target_service TEXT NOT NULL,
    target_uri TEXT NOT NULL,
    max_bulk_rows INTEGER NOT NULL DEFAULT 10,
    dispatch_count INTEGER NOT NULL DEFAULT 0,
    sealed_webhook_secret_ct TEXT NOT NULL DEFAULT '',
    action_ed25519 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f48_tenant_idem
    ON rj_metabase_action_writebacks_f48 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f48_tenant_active
    ON rj_metabase_action_writebacks_f48 (tenant_id, deleted_at, created_at);
