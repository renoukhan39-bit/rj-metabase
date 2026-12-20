CREATE TABLE IF NOT EXISTS rj_metabase_storage_partition_catalog_f17 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    table_name TEXT NOT NULL,
    partition_bucket INTEGER NOT NULL DEFAULT 0,
    time_range_start TEXT NOT NULL,
    time_range_end TEXT NOT NULL,
    backup_uri TEXT NOT NULL,
    backup_sha256 TEXT NOT NULL,
    sealed_kms_ref_ct TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f17_tenant_idem
    ON rj_metabase_storage_partition_catalog_f17 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f17_tenant_active
    ON rj_metabase_storage_partition_catalog_f17 (tenant_id, deleted_at, created_at);
