CREATE TABLE IF NOT EXISTS rj_metabase_lakehouse_uploads_f55 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    dataset_name TEXT NOT NULL,
    file_format TEXT NOT NULL,
    row_count INTEGER NOT NULL,
    size_bytes INTEGER NOT NULL,
    ttl_hours INTEGER NOT NULL DEFAULT 168,
    storage_uri TEXT NOT NULL,
    sealed_r2_secret_ct TEXT NOT NULL DEFAULT '',
    upload_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f55_tenant_idem
    ON rj_metabase_lakehouse_uploads_f55 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f55_tenant_active
    ON rj_metabase_lakehouse_uploads_f55 (tenant_id, deleted_at, created_at);
