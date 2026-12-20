CREATE TABLE IF NOT EXISTS rj_metabase_drill_inspector_f68 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    drill_slug TEXT NOT NULL,
    source_chart_id TEXT NOT NULL,
    target_app TEXT NOT NULL DEFAULT 'R26',
    target_url_template TEXT NOT NULL,
    row_limit INTEGER NOT NULL DEFAULT 1000,
    drills_executed INTEGER NOT NULL DEFAULT 0,
    drill_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f68_tenant_idem
    ON rj_metabase_drill_inspector_f68 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f68_tenant_active
    ON rj_metabase_drill_inspector_f68 (tenant_id, deleted_at, created_at);
