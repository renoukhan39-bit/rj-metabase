CREATE TABLE IF NOT EXISTS rj_metabase_deployment_release_meta_f31 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    helm_chart_name TEXT NOT NULL,
    release_version TEXT NOT NULL,
    airgap_mode INTEGER NOT NULL DEFAULT 1,
    image_count INTEGER NOT NULL DEFAULT 1,
    attestation_ed25519 TEXT NOT NULL,
    sealed_pull_secret_ct TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f31_tenant_idem
    ON rj_metabase_deployment_release_meta_f31 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f31_tenant_active
    ON rj_metabase_deployment_release_meta_f31 (tenant_id, deleted_at, created_at);
