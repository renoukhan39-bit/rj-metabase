CREATE TABLE IF NOT EXISTS rj_metabase_pii_masking_f53 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    policy_name TEXT NOT NULL,
    target_table TEXT NOT NULL,
    compliance_regime TEXT NOT NULL,
    fallback_mode TEXT NOT NULL,
    masked_column_count INTEGER NOT NULL DEFAULT 0,
    policy_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f53_tenant_idem
    ON rj_metabase_pii_masking_f53 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f53_tenant_active
    ON rj_metabase_pii_masking_f53 (tenant_id, deleted_at, created_at);
