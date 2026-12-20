CREATE TABLE IF NOT EXISTS rj_metabase_replica_routers_f69 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    router_slug TEXT NOT NULL,
    pinned_region TEXT NOT NULL,
    residency_regime TEXT NOT NULL DEFAULT 'GDPR',
    max_lag_ms INTEGER NOT NULL DEFAULT 500,
    routed_queries_count INTEGER NOT NULL DEFAULT 0,
    router_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f69_tenant_idem
    ON rj_metabase_replica_routers_f69 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f69_tenant_active
    ON rj_metabase_replica_routers_f69 (tenant_id, deleted_at, created_at);
