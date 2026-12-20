CREATE TABLE IF NOT EXISTS rj_metabase_billing_telemetry_f64 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    meter_slug TEXT NOT NULL,
    billing_target TEXT NOT NULL DEFAULT 'R20',
    unit_price_usd REAL NOT NULL DEFAULT 0.002,
    included_queries INTEGER NOT NULL DEFAULT 10000,
    queries_metered INTEGER NOT NULL DEFAULT 0,
    exports_metered INTEGER NOT NULL DEFAULT 0,
    billable_usd REAL NOT NULL DEFAULT 0.0,
    sealed_billing_secret_ct TEXT NOT NULL DEFAULT '',
    meter_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f64_tenant_idem
    ON rj_metabase_billing_telemetry_f64 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f64_tenant_active
    ON rj_metabase_billing_telemetry_f64 (tenant_id, deleted_at, created_at);
