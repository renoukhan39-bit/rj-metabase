CREATE TABLE IF NOT EXISTS rj_metabase_compliance_audit_sinks_f73 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    sink_slug TEXT NOT NULL,
    compliance_standard TEXT NOT NULL DEFAULT 'SOC2',
    siem_target TEXT NOT NULL DEFAULT 'R35',
    zstd_compression_level INTEGER NOT NULL DEFAULT 3,
    events_ingested INTEGER NOT NULL DEFAULT 0,
    last_event_hash TEXT NOT NULL DEFAULT '',
    sealed_siem_token_ct TEXT NOT NULL DEFAULT '',
    sink_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f73_tenant_idem
    ON rj_metabase_compliance_audit_sinks_f73 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f73_tenant_active
    ON rj_metabase_compliance_audit_sinks_f73 (tenant_id, deleted_at, created_at);
