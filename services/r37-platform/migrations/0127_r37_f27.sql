CREATE TABLE IF NOT EXISTS rj_metabase_enterprise_scim_sync_f27 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    idp_protocol TEXT NOT NULL,
    idp_issuer TEXT NOT NULL,
    scim_group_name TEXT NOT NULL,
    mapped_r22_tuples_count INTEGER NOT NULL DEFAULT 0,
    sealed_scim_token_ct TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f27_tenant_idem
    ON rj_metabase_enterprise_scim_sync_f27 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f27_tenant_active
    ON rj_metabase_enterprise_scim_sync_f27 (tenant_id, deleted_at, created_at);
