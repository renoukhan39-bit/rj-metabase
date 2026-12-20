CREATE TABLE IF NOT EXISTS rj_metabase_h3_geospatial_f60 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    layer_slug TEXT NOT NULL,
    h3_resolution INTEGER NOT NULL DEFAULT 7,
    min_k_anonymity INTEGER NOT NULL DEFAULT 5,
    source_table TEXT NOT NULL,
    metric_column TEXT NOT NULL,
    layer_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f60_tenant_idem
    ON rj_metabase_h3_geospatial_f60 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f60_tenant_active
    ON rj_metabase_h3_geospatial_f60 (tenant_id, deleted_at, created_at);
