CREATE TABLE IF NOT EXISTS rj_metabase_voice_boardroom_f72 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    session_slug TEXT NOT NULL,
    voice_engine TEXT NOT NULL DEFAULT 'R10',
    semantic_model TEXT NOT NULL,
    queries_answered INTEGER NOT NULL DEFAULT 0,
    session_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f72_tenant_idem
    ON rj_metabase_voice_boardroom_f72 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f72_tenant_active
    ON rj_metabase_voice_boardroom_f72 (tenant_id, deleted_at, created_at);
