CREATE TABLE IF NOT EXISTS rj_metabase_api_key_grants_f16 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    sdk_name TEXT NOT NULL,
    contract_version TEXT NOT NULL,
    protocol TEXT NOT NULL,
    schema_sha256 TEXT NOT NULL,
    grant_hmac TEXT NOT NULL,
    signed_contract_ed25519 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f16_tenant_idem
    ON rj_metabase_api_key_grants_f16 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f16_tenant_active
    ON rj_metabase_api_key_grants_f16 (tenant_id, deleted_at, created_at);
