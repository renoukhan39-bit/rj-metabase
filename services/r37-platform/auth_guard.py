"""Centralized fail-closed server-side authentication, tenant isolation & RBAC guard for R37 Platform.

NEVER trusts spoofable identity/role headers (x-tenant-id, x-actor-id, x-actor-roles, x-actor-permissions).
Authenticates exclusively via:
  1. Database API key (`X-API-Key` or `Authorization: ApiKey <raw>`) verified by SHA-256 lookup against `r37_api_keys`
     AND active tenant membership in `r37_tenant_memberships`.
  2. Cryptographically signed Bearer / session cookie token (`Authorization: Bearer <token>` or `r37_session` cookie)
     verified via HMAC-SHA256 using validated `RJ_METABASE_SIGNING_SECRET` AND active membership in `r37_tenant_memberships`.
"""

from __future__ import annotations

import base64
import json
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from db import (
    R37Database,
    canonical_json,
    get_validated_signing_secret,
    hmac_sha256_hex,
    sha256_hex,
    utc_now_iso,
    verify_hmac_sha256,
)
from fastapi import Request
from fastapi.responses import JSONResponse

ALLOWED_ROLES = frozenset(
    {"admin", "metric_author", "metric_viewer", "embed_viewer", "analyst"}
)
SPOOFABLE_IDENTITY_HEADERS = (
    "x-actor-id",
    "x-actor-roles",
    "x-actor-permissions",
)


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    tenant_id: str
    actor_id: str
    roles: tuple[str, ...]
    auth_method: str
    key_id: str | None = None


class AuthGuardError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message

    def to_response(self) -> JSONResponse:
        return JSONResponse(
            status_code=self.status_code,
            content={"error": self.code, "message": self.message},
            headers={"Cache-Control": "no-store"},
        )


def provision_tenant_membership(
    db: R37Database,
    tenant_id: str,
    actor_id: str,
    roles: Sequence[str],
    status: str = "active",
) -> dict[str, Any]:
    normalized_roles = sorted({r.strip() for r in roles if r.strip()})
    if not normalized_roles or any(r not in ALLOWED_ROLES for r in normalized_roles):
        raise ValueError(f"Invalid roles: {roles}")
    now = utc_now_iso()
    membership_id = f"mem-{uuid.uuid4().hex[:16]}"
    with db.connection() as conn:
        existing = conn.execute(
            "SELECT id, version FROM r37_tenant_memberships WHERE tenant_id = ? AND actor_id = ?",
            (tenant_id, actor_id),
        ).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE r37_tenant_memberships
                SET roles_json = ?, status = ?, version = version + 1, updated_at = ?
                WHERE id = ?
                """,
                (json.dumps(normalized_roles), status, now, existing["id"]),
            )
            membership_id = existing["id"]
        else:
            conn.execute(
                """
                INSERT INTO r37_tenant_memberships
                    (id, tenant_id, actor_id, roles_json, status, version, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    membership_id,
                    tenant_id,
                    actor_id,
                    json.dumps(normalized_roles),
                    status,
                    now,
                    now,
                ),
            )
    return {
        "id": membership_id,
        "tenant_id": tenant_id,
        "actor_id": actor_id,
        "roles": normalized_roles,
        "status": status,
    }


def provision_api_key(
    db: R37Database,
    tenant_id: str,
    actor_id: str,
    roles: Sequence[str],
    expires_at: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Create a real DB-backed API key stored ONLY as its SHA-256 lookup hash (never plaintext)."""
    provision_tenant_membership(db, tenant_id, actor_id, roles, status="active")
    raw_key = f"r37_live_{uuid.uuid4().hex}{uuid.uuid4().hex[:16]}"
    lookup_hash = sha256_hex(raw_key)
    key_id = f"key-{uuid.uuid4().hex[:16]}"
    prefix = raw_key[:16]
    normalized_roles = sorted({r.strip() for r in roles if r.strip()})
    now = utc_now_iso()
    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO r37_api_keys
                (id, tenant_id, actor_id, key_prefix, lookup_hash, roles_json, revoked_at, expires_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)
            """,
            (
                key_id,
                tenant_id,
                actor_id,
                prefix,
                lookup_hash,
                json.dumps(normalized_roles),
                expires_at,
                now,
            ),
        )
    return raw_key, {
        "id": key_id,
        "tenant_id": tenant_id,
        "actor_id": actor_id,
        "key_prefix": prefix,
        "roles": normalized_roles,
        "created_at": now,
    }


def revoke_api_key(db: R37Database, tenant_id: str, key_id: str) -> bool:
    with db.connection() as conn:
        cur = conn.execute(
            "UPDATE r37_api_keys SET revoked_at = ? WHERE id = ? AND tenant_id = ? AND revoked_at IS NULL",
            (utc_now_iso(), key_id, tenant_id),
        )
        return cur.rowcount > 0


def issue_signed_bearer_token(
    tenant_id: str,
    actor_id: str,
    roles: Sequence[str],
    ttl_seconds: int = 3600,
    secret: bytes | None = None,
) -> str:
    signing_secret = secret if secret is not None else get_validated_signing_secret()
    now = int(time.time())
    payload = {
        "sub": actor_id,
        "tenant_id": tenant_id,
        "roles": sorted(set(roles)),
        "iat": now,
        "exp": now + ttl_seconds,
        "contract_id": "contracts.bi.embed.jwt.v1",
    }
    encoded_header = (
        base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}')
        .decode("ascii")
        .rstrip("=")
    )
    encoded_payload = (
        base64.urlsafe_b64encode(canonical_json(payload).encode("utf-8"))
        .decode("ascii")
        .rstrip("=")
    )
    signing_input = f"{encoded_header}.{encoded_payload}"
    sig = hmac_sha256_hex(signing_secret, signing_input)
    return f"{signing_input}.{sig}"


def _decode_b64url(segment: str) -> bytes:
    padding = "=" * ((4 - len(segment) % 4) % 4)
    return base64.urlsafe_b64decode((segment + padding).encode("ascii"))


def _is_iso_expired(iso_ts: str | None) -> bool:
    if not iso_ts:
        return False
    dt = datetime.fromisoformat(iso_ts)
    return dt <= datetime.now(UTC)


def _load_active_membership_roles(
    db: R37Database, tenant_id: str, actor_id: str
) -> tuple[str, ...] | None:
    with db.connection() as conn:
        row = conn.execute(
            "SELECT roles_json, status FROM r37_tenant_memberships WHERE tenant_id = ? AND actor_id = ?",
            (tenant_id, actor_id),
        ).fetchone()
    if not row or row["status"] != "active":
        return None
    roles = json.loads(row["roles_json"])
    if not isinstance(roles, list):
        return None
    cleaned = tuple(
        sorted(r for r in roles if isinstance(r, str) and r in ALLOWED_ROLES)
    )
    return cleaned if cleaned else None


class R37AuthGuard:
    """Fail-closed server-side auth, tenant-isolation, and RBAC verifier."""

    def __init__(
        self, db: R37Database, secret_provider: Callable[[], bytes] | None = None
    ) -> None:
        self.db = db
        self.secret_provider = secret_provider or get_validated_signing_secret

    def authenticate_request(
        self,
        request: Request,
        required_roles: Sequence[str] = (),
        expected_tenant_id: str | None = None,
    ) -> AuthenticatedPrincipal:
        api_key = request.headers.get("x-api-key", "").strip()
        auth_header = request.headers.get("authorization", "").strip()
        session_cookie = request.cookies.get("r37_session", "").strip()

        if not api_key and auth_header.lower().startswith("apikey "):
            api_key = auth_header[7:].strip()

        bearer_token = ""
        if auth_header.lower().startswith("bearer "):
            bearer_token = auth_header[7:].strip()
        elif session_cookie:
            bearer_token = session_cookie

        if not api_key and not bearer_token:
            raise AuthGuardError(
                401,
                "UNAUTHENTICATED",
                "Missing valid API key or signed Bearer/session credential",
            )

        if api_key:
            principal = self._authenticate_api_key(api_key)
        else:
            principal = self._authenticate_bearer_token(bearer_token)

        # Reject cross-tenant header tampering if client sent an explicit tenant header that disagrees
        claimed_tenant = request.headers.get("x-tenant-id", "").strip()
        if claimed_tenant and claimed_tenant != principal.tenant_id:
            raise AuthGuardError(
                403,
                "TENANT_HEADER_MISMATCH",
                "Authenticated tenant does not match requested tenant header",
            )

        if expected_tenant_id and expected_tenant_id != principal.tenant_id:
            raise AuthGuardError(
                403,
                "TENANT_MISMATCH",
                "Cross-tenant access denied",
            )

        if not principal.roles:
            raise AuthGuardError(403, "FORBIDDEN_ROLE", "Principal has no active roles")

        if required_roles:
            allowed = set(required_roles)
            if not any(r in allowed for r in principal.roles):
                raise AuthGuardError(
                    403,
                    "FORBIDDEN_ROLE",
                    f"Insufficient role; requires one of: {', '.join(sorted(allowed))}",
                )

        return principal

    def _authenticate_api_key(self, raw_key: str) -> AuthenticatedPrincipal:
        lookup_hash = sha256_hex(raw_key)
        with self.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id, tenant_id, actor_id, roles_json, revoked_at, expires_at
                FROM r37_api_keys
                WHERE lookup_hash = ?
                """,
                (lookup_hash,),
            ).fetchone()
        if (
            not row
            or row["revoked_at"] is not None
            or _is_iso_expired(row["expires_at"])
        ):
            raise AuthGuardError(
                401, "UNAUTHENTICATED", "Invalid, expired, or revoked API key"
            )

        member_roles = _load_active_membership_roles(
            self.db, row["tenant_id"], row["actor_id"]
        )
        if member_roles is None:
            raise AuthGuardError(
                403, "FORBIDDEN_ROLE", "Tenant membership is inactive or missing"
            )

        key_roles = set(json.loads(row["roles_json"]))
        effective_roles = tuple(sorted(key_roles.intersection(member_roles)))
        if not effective_roles:
            raise AuthGuardError(
                403, "FORBIDDEN_ROLE", "API key has no permitted active roles"
            )

        return AuthenticatedPrincipal(
            tenant_id=row["tenant_id"],
            actor_id=row["actor_id"],
            roles=effective_roles,
            auth_method="api_key",
            key_id=row["id"],
        )

    def _authenticate_bearer_token(self, token: str) -> AuthenticatedPrincipal:
        parts = token.split(".")
        if len(parts) != 3:
            raise AuthGuardError(
                401, "UNAUTHENTICATED", "Malformed signed Bearer token"
            )
        signing_input = f"{parts[0]}.{parts[1]}"
        try:
            secret = self.secret_provider()
        except RuntimeError as exc:
            raise AuthGuardError(500, "AUTH_MISCONFIGURED", str(exc)) from exc

        if not verify_hmac_sha256(secret, signing_input, parts[2]):
            raise AuthGuardError(401, "UNAUTHENTICATED", "Invalid token signature")

        try:
            claims = json.loads(_decode_b64url(parts[1]).decode("utf-8"))
        except Exception as exc:
            raise AuthGuardError(
                401, "UNAUTHENTICATED", "Corrupt token payload"
            ) from exc

        now = int(time.time())
        if not isinstance(claims, dict):
            raise AuthGuardError(401, "UNAUTHENTICATED", "Invalid token claims")
        exp = claims.get("exp")
        if not isinstance(exp, int) or exp <= now:
            raise AuthGuardError(401, "UNAUTHENTICATED", "Bearer token has expired")
        if claims.get("contract_id") != "contracts.bi.embed.jwt.v1":
            raise AuthGuardError(401, "UNAUTHENTICATED", "Unsupported JWT contract_id")

        tenant_id = str(claims.get("tenant_id", "")).strip()
        actor_id = str(claims.get("sub", "")).strip()
        token_roles = claims.get("roles")
        if (
            not tenant_id
            or not actor_id
            or not isinstance(token_roles, list)
            or not token_roles
        ):
            raise AuthGuardError(
                401, "UNAUTHENTICATED", "Incomplete token identity claims"
            )

        member_roles = _load_active_membership_roles(self.db, tenant_id, actor_id)
        if member_roles is None:
            raise AuthGuardError(
                403, "FORBIDDEN_ROLE", "Tenant membership is inactive or missing"
            )

        effective_roles = tuple(sorted(set(token_roles).intersection(member_roles)))
        if not effective_roles:
            raise AuthGuardError(
                403,
                "FORBIDDEN_ROLE",
                "Token roles are not authorized for active membership",
            )

        return AuthenticatedPrincipal(
            tenant_id=tenant_id,
            actor_id=actor_id,
            roles=effective_roles,
            auth_method="bearer_jwt",
        )
