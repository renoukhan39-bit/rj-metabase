CREATE TABLE IF NOT EXISTS rj_metabase_streaming_tiles_f62 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    tile_slug TEXT NOT NULL,
    broker_type TEXT NOT NULL,
    topic_name TEXT NOT NULL,
    window_seconds INTEGER NOT NULL DEFAULT 5,
    raf_batch_ms INTEGER NOT NULL DEFAULT 1000,
    windows_processed INTEGER NOT NULL DEFAULT 0,
    sealed_sasl_secret_ct TEXT NOT NULL DEFAULT '',
    tile_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f62_tenant_idem
    ON rj_metabase_streaming_tiles_f62 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f62_tenant_active
    ON rj_metabase_streaming_tiles_f62 (tenant_id, deleted_at, created_at);
