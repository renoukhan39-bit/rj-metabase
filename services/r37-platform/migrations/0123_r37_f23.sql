CREATE TABLE IF NOT EXISTS rj_metabase_report_schedules_f23 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    dashboard_slug TEXT NOT NULL,
    ttl_seconds INTEGER NOT NULL DEFAULT 900,
    expires_at TEXT NOT NULL,
    embed_token_hmac TEXT NOT NULL,
    signed_claim_ed25519 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f23_tenant_idem
    ON rj_metabase_report_schedules_f23 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f23_tenant_active
    ON rj_metabase_report_schedules_f23 (tenant_id, deleted_at, created_at);
