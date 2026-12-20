CREATE TABLE IF NOT EXISTS rj_metabase_query_cost_guards_f59 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    policy_slug TEXT NOT NULL,
    warehouse_engine TEXT NOT NULL,
    max_query_cost_usd REAL NOT NULL,
    monthly_budget_usd REAL NOT NULL,
    hard_row_cap INTEGER NOT NULL,
    timeout_seconds INTEGER NOT NULL DEFAULT 30,
    spent_usd REAL NOT NULL DEFAULT 0.0,
    killed_count INTEGER NOT NULL DEFAULT 0,
    guard_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f59_tenant_idem
    ON rj_metabase_query_cost_guards_f59 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f59_tenant_active
    ON rj_metabase_query_cost_guards_f59 (tenant_id, deleted_at, created_at);
