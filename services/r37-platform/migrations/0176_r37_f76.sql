CREATE TABLE IF NOT EXISTS rj_metabase_desktop_ide_f76 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    ide_slug TEXT NOT NULL,
    duckdb_memory_limit_mb INTEGER NOT NULL DEFAULT 4096,
    local_r38_model TEXT NOT NULL DEFAULT 'Qwen3-8B',
    scans_executed INTEGER NOT NULL DEFAULT 0,
    ide_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f76_tenant_idem
    ON rj_metabase_desktop_ide_f76 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f76_tenant_active
    ON rj_metabase_desktop_ide_f76 (tenant_id, deleted_at, created_at);
