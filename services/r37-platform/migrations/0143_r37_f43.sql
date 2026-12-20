CREATE TABLE IF NOT EXISTS rj_metabase_zero_seat_embeds_f43 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    embed_slug TEXT NOT NULL,
    ttl_seconds INTEGER NOT NULL,
    jwt_token_sha256 TEXT NOT NULL,
    jwt_jti TEXT NOT NULL,
    sealed_webhook_secret_ct TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f43_tenant_idem
    ON rj_metabase_zero_seat_embeds_f43 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f43_tenant_active
    ON rj_metabase_zero_seat_embeds_f43 (tenant_id, deleted_at, created_at);

CREATE TABLE IF NOT EXISTS rj_metabase_embed_jti_nonces_f43 (
    tenant_id TEXT NOT NULL,
    jti TEXT NOT NULL,
    consumed_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, jti)
);
