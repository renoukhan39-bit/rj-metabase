CREATE TABLE IF NOT EXISTS rj_metabase_billing_entitlements_f20 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    plan_tier TEXT NOT NULL,
    stripe_customer_ref TEXT NOT NULL,
    monthly_unit_quota INTEGER NOT NULL DEFAULT 10000,
    consumed_units INTEGER NOT NULL DEFAULT 0,
    sealed_stripe_secret_ct TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f20_tenant_idem
    ON rj_metabase_billing_entitlements_f20 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f20_tenant_active
    ON rj_metabase_billing_entitlements_f20 (tenant_id, deleted_at, created_at);
