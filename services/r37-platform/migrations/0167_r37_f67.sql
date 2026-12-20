CREATE TABLE IF NOT EXISTS rj_metabase_voc_crosstab_f67 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    bridge_slug TEXT NOT NULL,
    min_k_anonymity INTEGER NOT NULL DEFAULT 5,
    voc_source TEXT NOT NULL DEFAULT 'R22',
    quant_source TEXT NOT NULL DEFAULT 'R20',
    join_key TEXT NOT NULL DEFAULT 'account_domain',
    crosstabs_run INTEGER NOT NULL DEFAULT 0,
    bridge_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f67_tenant_idem
    ON rj_metabase_voc_crosstab_f67 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f67_tenant_active
    ON rj_metabase_voc_crosstab_f67 (tenant_id, deleted_at, created_at);
