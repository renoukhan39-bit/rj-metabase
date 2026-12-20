CREATE TABLE IF NOT EXISTS rj_metabase_bayesian_cards_f65 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    experiment_slug TEXT NOT NULL,
    metric_name TEXT NOT NULL,
    prior_alpha REAL NOT NULL DEFAULT 1.0,
    prior_beta REAL NOT NULL DEFAULT 1.0,
    credible_level REAL NOT NULL DEFAULT 0.95,
    min_sample_size INTEGER NOT NULL DEFAULT 200,
    evaluations_count INTEGER NOT NULL DEFAULT 0,
    card_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_r37_f65_tenant_idem
    ON rj_metabase_bayesian_cards_f65 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS ix_r37_f65_tenant_active
    ON rj_metabase_bayesian_cards_f65 (tenant_id, deleted_at, created_at);
