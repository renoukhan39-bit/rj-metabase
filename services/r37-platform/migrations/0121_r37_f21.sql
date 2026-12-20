CREATE TABLE IF NOT EXISTS rj_metabase_perf_benchmark_runs_f21 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    cache_key TEXT NOT NULL,
    singleflight_sha256 TEXT NOT NULL,
    baseline_p95_ms REAL NOT NULL,
    optimized_p95_ms REAL NOT NULL,
    latency_reduction_pct REAL NOT NULL,
    ttl_seconds INTEGER NOT NULL DEFAULT 300,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    version INTEGER NOT NULL DEFAULT 1,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_f21_tenant_idem
    ON rj_metabase_perf_benchmark_runs_f21 (tenant_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_f21_tenant_active
    ON rj_metabase_perf_benchmark_runs_f21 (tenant_id, deleted_at, created_at);
