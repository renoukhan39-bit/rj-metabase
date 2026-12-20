CREATE TABLE IF NOT EXISTS rj_metabase_cloudevents_outbox_f13 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    event_type TEXT NOT NULL,
    workflow_target TEXT NOT NULL,
    delivery_state TEXT NOT NULL DEFAULT 'PENDING',
    retry_count INTEGER NOT NULL DEFAULT 0,
    envelope_hmac TEXT NOT NULL,
    sealed_callback_secret_ct TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f13_tenant_idem
    ON rj_metabase_cloudevents_outbox_f13 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f13_tenant_active
    ON rj_metabase_cloudevents_outbox_f13 (tenant_id, deleted_at, created_at);
