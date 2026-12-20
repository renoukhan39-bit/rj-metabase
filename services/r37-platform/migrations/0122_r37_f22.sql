CREATE TABLE IF NOT EXISTS rj_metabase_collab_crdt_snapshots_f22 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    document_id TEXT NOT NULL,
    lamport_clock INTEGER NOT NULL DEFAULT 1,
    active_editors INTEGER NOT NULL DEFAULT 1,
    state_vector_b64 TEXT NOT NULL,
    state_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f22_tenant_idem
    ON rj_metabase_collab_crdt_snapshots_f22 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f22_tenant_active
    ON rj_metabase_collab_crdt_snapshots_f22 (tenant_id, deleted_at, created_at);
