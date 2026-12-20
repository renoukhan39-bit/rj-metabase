CREATE TABLE IF NOT EXISTS rj_metabase_autonomous_nl_f80 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    workflow_slug TEXT NOT NULL,
    mcp_tool TEXT NOT NULL DEFAULT 'compile_metabot_sql',
    read_only_sql_enforced INTEGER NOT NULL DEFAULT 1,
    row_col_sandbox_mandatory INTEGER NOT NULL DEFAULT 1,
    max_query_timeout_sec INTEGER NOT NULL DEFAULT 30,
    executions_count INTEGER NOT NULL DEFAULT 0,
    hitl_verified INTEGER NOT NULL DEFAULT 0,
    workflow_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f80_tenant_idem
    ON rj_metabase_autonomous_nl_f80 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f80_tenant_active
    ON rj_metabase_autonomous_nl_f80 (tenant_id, deleted_at, created_at);
