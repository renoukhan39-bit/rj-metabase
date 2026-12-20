CREATE TABLE IF NOT EXISTS rj_metabase_branded_reports_f52 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    report_name TEXT NOT NULL,
    output_format TEXT NOT NULL,
    cron_expression TEXT NOT NULL,
    prewarm_minutes INTEGER NOT NULL DEFAULT 10,
    render_count INTEGER NOT NULL DEFAULT 0,
    sealed_webhook_secret_ct TEXT NOT NULL DEFAULT '',
    report_ed25519 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f52_tenant_idem
    ON rj_metabase_branded_reports_f52 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f52_tenant_active
    ON rj_metabase_branded_reports_f52 (tenant_id, deleted_at, created_at);
