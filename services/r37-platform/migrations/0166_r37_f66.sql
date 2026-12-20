CREATE TABLE IF NOT EXISTS rj_metabase_zk_vault_f66 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    vault_slug TEXT NOT NULL,
    wasm_memory_cap_mb INTEGER NOT NULL DEFAULT 2048,
    cipher_suite TEXT NOT NULL DEFAULT 'AES-256-GCM-OPE',
    indexed_records_count INTEGER NOT NULL DEFAULT 0,
    sealed_vault_key_ct TEXT NOT NULL DEFAULT '',
    vault_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f66_tenant_idem
    ON rj_metabase_zk_vault_f66 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f66_tenant_active
    ON rj_metabase_zk_vault_f66 (tenant_id, deleted_at, created_at);
