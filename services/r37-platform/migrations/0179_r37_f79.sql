CREATE TABLE IF NOT EXISTS rj_metabase_ai_model_audits_f79 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    audit_slug TEXT NOT NULL,
    deployment_combo TEXT NOT NULL DEFAULT 'balanced_l40s',
    models_audited INTEGER NOT NULL DEFAULT 0,
    quarantined_count INTEGER NOT NULL DEFAULT 0,
    estimated_cost_per_1k_usd REAL NOT NULL DEFAULT 0.14,
    audit_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f79_tenant_idem
    ON rj_metabase_ai_model_audits_f79 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f79_tenant_active
    ON rj_metabase_ai_model_audits_f79 (tenant_id, deleted_at, created_at);
