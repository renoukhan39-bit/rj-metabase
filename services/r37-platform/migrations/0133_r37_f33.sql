CREATE TABLE IF NOT EXISTS rj_metabase_i18n_override_bundles_f33 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    locale_bcp47 TEXT NOT NULL,
    text_direction TEXT NOT NULL,
    compliance_regime TEXT NOT NULL,
    message_count INTEGER NOT NULL DEFAULT 0,
    gzip_bytes INTEGER NOT NULL DEFAULT 0,
    bundle_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f33_tenant_idem
    ON rj_metabase_i18n_override_bundles_f33 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f33_tenant_active
    ON rj_metabase_i18n_override_bundles_f33 (tenant_id, deleted_at, created_at);
