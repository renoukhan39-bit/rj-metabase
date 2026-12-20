-- R37-F42 (Embedded DuckDB + Arrow Flight Joins) — R37 Platform Unification Schema (Part of #25)
CREATE TABLE IF NOT EXISTS rj_metabase_federated_joins_f42 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    resource_slug TEXT NOT NULL,
    upstream_pr_ref TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f42_tenant_idem
    ON rj_metabase_federated_joins_f42 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f42_tenant_active
    ON rj_metabase_federated_joins_f42 (tenant_id, deleted_at, created_at);
