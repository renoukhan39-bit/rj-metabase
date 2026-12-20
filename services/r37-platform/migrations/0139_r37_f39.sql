CREATE TABLE IF NOT EXISTS rj_metabase_desktop_sync_state_f39 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    device_id TEXT NOT NULL,
    os_platform TEXT NOT NULL,
    local_engine TEXT NOT NULL,
    airgap_local_mode INTEGER NOT NULL DEFAULT 0,
    last_seq INTEGER NOT NULL DEFAULT 0,
    reconciled_ops_count INTEGER NOT NULL DEFAULT 0,
    sealed_keychain_ct TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f39_tenant_idem
    ON rj_metabase_desktop_sync_state_f39 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f39_tenant_active
    ON rj_metabase_desktop_sync_state_f39 (tenant_id, deleted_at, created_at);
