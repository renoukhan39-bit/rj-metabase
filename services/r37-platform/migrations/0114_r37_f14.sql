CREATE TABLE IF NOT EXISTS rj_metabase_search_sync_checkpoints_f14 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    index_name TEXT NOT NULL,
    doc_count INTEGER NOT NULL DEFAULT 0,
    rrf_k INTEGER NOT NULL DEFAULT 60,
    vector_dims INTEGER NOT NULL DEFAULT 0,
    checkpoint_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f14_tenant_idem
    ON rj_metabase_search_sync_checkpoints_f14 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f14_tenant_active
    ON rj_metabase_search_sync_checkpoints_f14 (tenant_id, deleted_at, created_at);
