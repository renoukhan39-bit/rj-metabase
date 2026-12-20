CREATE TABLE IF NOT EXISTS rj_metabase_ai_routing_traces_f10 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    selected_model TEXT NOT NULL,
    dlp_redactions_count INTEGER NOT NULL DEFAULT 0,
    pareto_score REAL NOT NULL DEFAULT 0.0,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f10_tenant_idem
    ON rj_metabase_ai_routing_traces_f10 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f10_tenant_active
    ON rj_metabase_ai_routing_traces_f10 (tenant_id, deleted_at, created_at);
