CREATE TABLE IF NOT EXISTS rj_metabase_document_export_jobs_f24 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    report_title TEXT NOT NULL,
    export_format TEXT NOT NULL,
    job_state TEXT NOT NULL DEFAULT 'QUEUED',
    content_sha256 TEXT NOT NULL,
    sealed_callback_secret_ct TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f24_tenant_idem
    ON rj_metabase_document_export_jobs_f24 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f24_tenant_active
    ON rj_metabase_document_export_jobs_f24 (tenant_id, deleted_at, created_at);
