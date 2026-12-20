CREATE TABLE IF NOT EXISTS rj_metabase_comms_delivery_log_f26 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    sender_domain TEXT NOT NULL,
    recipient_email TEXT NOT NULL,
    subject TEXT NOT NULL,
    dkim_signature_ed25519 TEXT NOT NULL,
    mta_sts_mode TEXT NOT NULL DEFAULT 'enforce',
    sealed_relay_secret_ct TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f26_tenant_idem
    ON rj_metabase_comms_delivery_log_f26 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f26_tenant_active
    ON rj_metabase_comms_delivery_log_f26 (tenant_id, deleted_at, created_at);
