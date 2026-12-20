-- Phase 0 Foundation Migration: R37 Platform Auth, Tenant Memberships, Immutable Usage Ledger & Audit Events
-- Compatible with PostgreSQL 15+ and SQLite 3.35+

CREATE TABLE IF NOT EXISTS r37_api_keys (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    key_prefix TEXT NOT NULL,
    lookup_hash TEXT NOT NULL UNIQUE,
    roles_json TEXT NOT NULL,
    revoked_at TEXT,
    expires_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_r37_api_keys_tenant
    ON r37_api_keys (tenant_id, revoked_at);

CREATE TABLE IF NOT EXISTS r37_tenant_memberships (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    roles_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (tenant_id, actor_id)
);

CREATE INDEX IF NOT EXISTS idx_r37_memberships_tenant_actor
    ON r37_tenant_memberships (tenant_id, actor_id, status);

CREATE TABLE IF NOT EXISTS r37_usage_ledger (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    feature_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    units INTEGER NOT NULL,
    operation TEXT NOT NULL,
    latency_ms REAL NOT NULL,
    audit_checksum TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_r37_usage_ledger_tenant_feature
    ON r37_usage_ledger (tenant_id, feature_id, created_at);

CREATE TABLE IF NOT EXISTS r37_audit_events (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    feature_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    audit_checksum TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_r37_audit_events_tenant_resource
    ON r37_audit_events (tenant_id, resource_id, created_at);
