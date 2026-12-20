"""Positive and negative regression tests for centralized R37AuthGuard & DB layer."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))

from auth_guard import (
    AuthGuardError,
    R37AuthGuard,
    issue_signed_bearer_token,
    provision_api_key,
    provision_tenant_membership,
    revoke_api_key,
)
from db import (
    R37Database,
    TenantResilienceController,
    decrypt_aes_gcm,
    encrypt_aes_gcm,
    sign_ed25519_hex,
    validate_dag_acyclic,
    verify_ed25519_hex,
)

TEST_SECRET = "r37-metabase-prod-signing-secret-32chars-minimum-verified"


@pytest.fixture()
def guard_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("RJ_METABASE_SIGNING_SECRET", TEST_SECRET)
    db = R37Database(tmp_path / "r37_auth_test.sqlite3")
    guard = R37AuthGuard(db)
    app = FastAPI()

    @app.exception_handler(AuthGuardError)
    async def handle_auth_error(_request: Request, exc: AuthGuardError):
        return exc.to_response()

    @app.get("/protected/{tenant_id}")
    def protected_route(tenant_id: str, request: Request):
        principal = guard.authenticate_request(
            request,
            required_roles=("admin", "metric_author"),
            expected_tenant_id=tenant_id,
        )
        return {
            "tenant_id": principal.tenant_id,
            "actor_id": principal.actor_id,
            "roles": list(principal.roles),
            "auth_method": principal.auth_method,
        }

    return app, db, guard


def test_rejects_missing_or_spoofed_identity_headers(guard_app):
    app, _db, _guard = guard_app
    client = TestClient(app)

    res_empty = client.get("/protected/tenant-a")
    assert res_empty.status_code == 401
    assert res_empty.json()["error"] == "UNAUTHENTICATED"
    assert res_empty.headers["cache-control"] == "no-store"

    # Spoofed-only raw headers MUST fail closed with 401
    res_spoof = client.get(
        "/protected/tenant-a",
        headers={
            "x-tenant-id": "tenant-a",
            "x-actor-id": "root",
            "x-actor-roles": "admin",
            "x-actor-permissions": "*",
        },
    )
    assert res_spoof.status_code == 401
    assert res_spoof.json()["error"] == "UNAUTHENTICATED"


def test_api_key_db_lookup_tenant_isolation_and_revocation(guard_app):
    app, db, _guard = guard_app
    client = TestClient(app)

    raw_key, key_meta = provision_api_key(db, "tenant-a", "alice", ["metric_author"])

    # Valid authenticated request succeeds
    ok = client.get("/protected/tenant-a", headers={"X-API-Key": raw_key})
    assert ok.status_code == 200
    assert ok.json()["tenant_id"] == "tenant-a"
    assert ok.json()["actor_id"] == "alice"
    assert ok.json()["auth_method"] == "api_key"

    # Cross-tenant path access fails closed with 403 TENANT_MISMATCH
    cross = client.get("/protected/tenant-b", headers={"X-API-Key": raw_key})
    assert cross.status_code == 403
    assert cross.json()["error"] == "TENANT_MISMATCH"
    assert cross.headers["cache-control"] == "no-store"

    # Cross-tenant header mismatch fails closed with 403 TENANT_HEADER_MISMATCH
    hdr_mismatch = client.get(
        "/protected/tenant-a",
        headers={"X-API-Key": raw_key, "X-Tenant-Id": "tenant-b"},
    )
    assert hdr_mismatch.status_code == 403
    assert hdr_mismatch.json()["error"] == "TENANT_HEADER_MISMATCH"

    # Revoked API key fails closed with 401
    assert revoke_api_key(db, "tenant-a", key_meta["id"]) is True
    revoked = client.get("/protected/tenant-a", headers={"X-API-Key": raw_key})
    assert revoked.status_code == 401


def test_signed_bearer_token_rbac_and_expiry(guard_app):
    app, db, _guard = guard_app
    client = TestClient(app)

    provision_tenant_membership(db, "tenant-a", "viewer-1", ["metric_viewer"])
    viewer_tok = issue_signed_bearer_token("tenant-a", "viewer-1", ["metric_viewer"])
    denied = client.get(
        "/protected/tenant-a", headers={"Authorization": f"Bearer {viewer_tok}"}
    )
    assert denied.status_code == 403
    assert denied.json()["error"] == "FORBIDDEN_ROLE"

    provision_tenant_membership(db, "tenant-a", "admin-1", ["admin"])
    admin_tok = issue_signed_bearer_token("tenant-a", "admin-1", ["admin"])
    allowed = client.get(
        "/protected/tenant-a", headers={"Authorization": f"Bearer {admin_tok}"}
    )
    assert allowed.status_code == 200
    assert allowed.json()["auth_method"] == "bearer_jwt"

    # Tampered signature fails closed with 401
    tampered = admin_tok[:-2] + ("00" if not admin_tok.endswith("00") else "ff")
    assert (
        client.get(
            "/protected/tenant-a", headers={"Authorization": f"Bearer {tampered}"}
        ).status_code
        == 401
    )

    # Expired token fails closed with 401
    expired_tok = issue_signed_bearer_token(
        "tenant-a", "admin-1", ["admin"], ttl_seconds=-10
    )
    assert (
        client.get(
            "/protected/tenant-a", headers={"Authorization": f"Bearer {expired_tok}"}
        ).status_code
        == 401
    )


def test_real_crypto_dag_and_per_tenant_resilience(tmp_path: Path):
    secret = os.urandom(32)
    ct = encrypt_aes_gcm(secret, "sensitive-sql-secret", aad="tenant-a")
    assert decrypt_aes_gcm(secret, ct, aad="tenant-a") == "sensitive-sql-secret"
    with pytest.raises(InvalidTag):
        decrypt_aes_gcm(secret, ct, aad="tenant-b")

    sig = sign_ed25519_hex(secret, "rebac-policy", "allow:tenant-a:orders")
    assert (
        verify_ed25519_hex(secret, "rebac-policy", "allow:tenant-a:orders", sig) is True
    )
    assert (
        verify_ed25519_hex(secret, "rebac-policy", "allow:tenant-b:orders", sig)
        is False
    )

    # Kahn's topological sort accepts acyclic DAG and rejects cyclic graphs
    assert validate_dag_acyclic(["a", "b", "c"], [("a", "b"), ("b", "c")]) == [
        "a",
        "b",
        "c",
    ]
    with pytest.raises(ValueError, match="Cyclic"):
        validate_dag_acyclic(["a", "b"], [("a", "b"), ("b", "a")])

    # Per-tenant degraded mode never leaks to another tenant
    res = TenantResilienceController(
        failure_threshold=5,
        open_window_seconds=30.0,
        rate_capacity=2,
        rate_refill_per_sec=0.0,
    )
    for _ in range(5):
        res.record_failure("tenant-a")
    assert res.is_degraded("tenant-a") is True
    assert res.is_degraded("tenant-b") is False
    assert res.allow_request("tenant-a") is True
    assert res.allow_request("tenant-a") is True
    assert res.allow_request("tenant-a") is False
    assert res.allow_request("tenant-b") is True

    # Immutable usage ledger
    db = R37Database(tmp_path / "ledger.sqlite3")
    db.record_usage("tenant-a", "R37-F01", "alice", "rec-1", 5, "create", 12.4)
    assert db.total_usage_units("tenant-a", "R37-F01") == 5
