CREATE TABLE IF NOT EXISTS rj_metabase_materialized_cubes_f49 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    cube_slug TEXT NOT NULL,
    engine TEXT NOT NULL,
    source_table TEXT NOT NULL,
    ttl_seconds INTEGER NOT NULL,
    invalidation_mode TEXT NOT NULL,
    cache_generation INTEGER NOT NULL DEFAULT 1,
    cdc_watermark TEXT NOT NULL DEFAULT '',
    cube_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f49_tenant_idem
    ON rj_metabase_materialized_cubes_f49 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f49_tenant_active
    ON rj_metabase_materialized_cubes_f49 (tenant_id, deleted_at, created_at);
