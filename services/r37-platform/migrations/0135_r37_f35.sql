CREATE TABLE IF NOT EXISTS rj_metabase_autonomous_agent_runs_f35 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    goal_prompt TEXT NOT NULL,
    max_steps INTEGER NOT NULL DEFAULT 5,
    completed_steps INTEGER NOT NULL DEFAULT 0,
    token_budget INTEGER NOT NULL DEFAULT 8000,
    plan_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f35_tenant_idem
    ON rj_metabase_autonomous_agent_runs_f35 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f35_tenant_active
    ON rj_metabase_autonomous_agent_runs_f35 (tenant_id, deleted_at, created_at);
