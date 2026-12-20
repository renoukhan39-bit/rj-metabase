"""Feature 43 (R37-F43) — Zero-Seat Multi-Tenant Embed SDK (4-layer production implementation)."""

from __future__ import annotations

import base64
import hmac
import json
import sqlite3
import time
import uuid
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
    encrypt_aes_gcm,
    get_validated_signing_secret,
    hmac_sha256_hex,
    sha256_hex,
    utc_now_iso,
)
from fastapi import APIRouter, Request
from pydantic import BaseModel, Field, field_validator

from features.common import (
    R37FeatureContext,
    check_rate_and_degraded,
    delete_checkpoints,
    extract_idempotency_key,
    load_checkpoints,
    measure_ms,
    no_store_json,
    record_checkpoints,
    sse_stream_response,
    wants_sse,
)

FEATURE_ID = "R37-F43"
EVENT_TYPE = "com.strataiq.r37.zero_seat_multi_tenant_embed_sdk.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/zero-seat-multi-tenant-embed-sdk"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _mint_embed_jwt(secret: str, claims: dict[str, Any]) -> str:
    header = _b64url(canonical_json({"alg": "HS256", "typ": "JWT"}).encode("utf-8"))
    body = _b64url(canonical_json(claims).encode("utf-8"))
    signing_input = f"{header}.{body}"
    sig = hmac_sha256_hex(secret, signing_input)
    return f"{signing_input}.{sig}"


def _verify_embed_jwt(secret: str, token: str) -> dict[str, Any] | None:
    parts = token.split(".")
    if len(parts) != 3:
        return None
    header, body, sig = parts
    expected = hmac_sha256_hex(secret, f"{header}.{body}")
    if not hmac.compare_digest(expected, sig):
        return None
    padded = body + "=" * (-len(body) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(claims, dict):
        return None
    return claims


class ZeroSeatEmbedCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    embed_slug: str = Field(..., min_length=3, max_length=96)
    allowed_origins: list[str] = Field(..., min_length=1, max_length=16)
    scoped_dashboards: list[str] = Field(..., min_length=1, max_length=32)
    rls_tenant_claim: str = Field(..., min_length=2, max_length=96)
    ttl_seconds: int = Field(default=300, ge=30, le=300)
    embed_webhook_secret: str | None = Field(
        default=None, min_length=12, max_length=256
    )
    stream: bool = False

    @field_validator("allowed_origins")
    @classmethod
    def _check_origins(cls, origins: list[str]) -> list[str]:
        cleaned = sorted({o.strip() for o in origins if o.strip()})
        if not cleaned:
            raise ValueError("allowed_origins must not be empty")
        for o in cleaned:
            if not o.startswith("https://"):
                raise ValueError("all allowed_origins must use https://")
        return cleaned


class ZeroSeatEmbedUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "REVOKED"] | None = None


class VerifyEmbedTokenRequest(BaseModel):
    token: str = Field(..., min_length=20, max_length=4096)
    origin: str = Field(..., min_length=8, max_length=256)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "embed_slug": row["embed_slug"],
        "ttl_seconds": int(row["ttl_seconds"]),
        "allowed_origins": payload.get("allowed_origins", []),
        "scoped_dashboards": payload.get("scoped_dashboards", []),
        "rls_tenant_claim": payload.get("rls_tenant_claim", ""),
        "jwt_token_sha256": row["jwt_token_sha256"],
        "jwt_jti": row["jwt_jti"],
        "webhook_secret_sealed": bool(row["sealed_webhook_secret_ct"]),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f43_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F43 Zero-Seat Multi-Tenant Embed SDK"])

    async def _create_embed(request: Request, body: ZeroSeatEmbedCreateRequest) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        idem = extract_idempotency_key(request, body.idempotency_key)
        blocked = check_rate_and_degraded(
            ctx,
            principal,
            FEATURE_ID,
            idem,
            body.model_dump(exclude={"embed_webhook_secret"}),
        )
        if blocked is not None:
            return blocked

        payload = {
            "embed_slug": body.embed_slug,
            "allowed_origins": body.allowed_origins,
            "scoped_dashboards": sorted(set(body.scoped_dashboards)),
            "rls_tenant_claim": body.rls_tenant_claim,
            "ttl_seconds": body.ttl_seconds,
        }
        payload_json = canonical_json(payload)
        secret = get_validated_signing_secret()
        sealed_wh = (
            encrypt_aes_gcm(secret, body.embed_webhook_secret)
            if body.embed_webhook_secret
            else ""
        )

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_zero_seat_embeds_f43
                WHERE tenant_id = ? AND idempotency_key = ?
                """,
                (principal.tenant_id, idem),
            ).fetchone()
            if existing is not None:
                if existing["payload_json"] == payload_json:
                    return no_store_json(
                        200,
                        {
                            "feature_id": FEATURE_ID,
                            "idempotent_replay": True,
                            "latency_ms": measure_ms(t0),
                            "record": _row_to_record(existing),
                        },
                    )
                return no_store_json(
                    409,
                    {
                        "error": "IDEMPOTENCY_CONFLICT",
                        "feature_id": FEATURE_ID,
                        "idempotency_key": idem,
                    },
                )

            rec_id = f"f43-{uuid.uuid4().hex[:12]}"
            jti = f"jti-{uuid.uuid4().hex}"
            now_epoch = int(time.time())
            claims = {
                "iss": "rj-metabase-r37",
                "sub": body.rls_tenant_claim,
                "tenant_id": principal.tenant_id,
                "embed_id": rec_id,
                "dashboards": payload["scoped_dashboards"],
                "jti": jti,
                "iat": now_epoch,
                "exp": now_epoch + body.ttl_seconds,
            }
            jwt_token = _mint_embed_jwt(secret, claims)
            jwt_sha = sha256_hex(jwt_token)
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_zero_seat_embeds_f43 (
                    id, tenant_id, idempotency_key, status,
                    embed_slug, ttl_seconds, jwt_token_sha256, jwt_jti,
                    sealed_webhook_secret_ct, payload_json, audit_checksum,
                    schema_version, version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.embed_slug,
                    body.ttl_seconds,
                    jwt_sha,
                    jti,
                    sealed_wh,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_zero_seat_embeds_f43 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "embed.mint_zero_seat_jwt",
            elapsed,
        )
        events = record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            rec_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [
                (
                    "embed.minted",
                    {
                        "embed_slug": body.embed_slug,
                        "cold_load_sla_met": elapsed < 300.0,
                    },
                ),
            ],
        )
        if wants_sse(request, body.stream):
            return sse_stream_response(EVENT_TYPE, events)
        return no_store_json(
            201,
            {
                "feature_id": FEATURE_ID,
                "idempotent_replay": False,
                "latency_ms": elapsed,
                "cold_load_sla_met": elapsed < 300.0,
                "embed_jwt": jwt_token,
                "record": _row_to_record(row),
                "events": events,
            },
        )

    async def _list_embeds(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_zero_seat_embeds_f43
                WHERE tenant_id = ? AND deleted_at IS NULL
                ORDER BY created_at DESC, id DESC
                """,
                (principal.tenant_id,),
            ).fetchall()
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "items": [_row_to_record(r) for r in rows],
            },
        )

    @router.post("/api/v2/rj_metabase/zero-seat-embeds")
    async def create_embed(request: Request, body: ZeroSeatEmbedCreateRequest) -> Any:
        return await _create_embed(request, body)

    @router.post("/api/v2/rj_metabase/zero-seat-multi-tenant-embed-sdk")
    async def create_embed_alias(
        request: Request, body: ZeroSeatEmbedCreateRequest
    ) -> Any:
        return await _create_embed(request, body)

    @router.get("/api/v2/rj_metabase/zero-seat-embeds")
    async def list_embeds(request: Request) -> Any:
        return await _list_embeds(request)

    @router.get("/api/v2/rj_metabase/zero-seat-multi-tenant-embed-sdk")
    async def list_embeds_alias(request: Request) -> Any:
        return await _list_embeds(request)

    @router.get("/api/v2/rj_metabase/zero-seat-embeds/{record_id}")
    async def get_embed(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_zero_seat_embeds_f43
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(row),
            },
        )

    @router.patch("/api/v2/rj_metabase/zero-seat-embeds/{record_id}")
    async def update_embed(
        record_id: str, request: Request, body: ZeroSeatEmbedUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_zero_seat_embeds_f43
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID}
                )
            if row["version"] != body.expected_version:
                return no_store_json(
                    409,
                    {
                        "error": "VERSION_CONFLICT",
                        "expected_version": body.expected_version,
                        "current_version": row["version"],
                    },
                )
            new_status = body.status or row["status"]
            new_version = int(row["version"]) + 1
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                row["audit_checksum"],
                principal.tenant_id,
                row["idempotency_key"],
                new_status,
                row["payload_json"],
                new_version,
            )
            conn.execute(
                """
                UPDATE rj_metabase_zero_seat_embeds_f43
                SET status = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_zero_seat_embeds_f43 WHERE id = ?",
                (record_id,),
            ).fetchone()
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(updated),
            },
        )

    @router.post("/api/v2/rj_metabase/zero-seat-embeds/{record_id}/verify-token")
    async def verify_token(
        record_id: str, request: Request, body: VerifyEmbedTokenRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_zero_seat_embeds_f43
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID}
                )
            payload = json.loads(row["payload_json"])
            if body.origin not in payload.get("allowed_origins", []):
                return no_store_json(
                    403, {"error": "ORIGIN_FORBIDDEN", "feature_id": FEATURE_ID}
                )
            secret = get_validated_signing_secret()
            claims = _verify_embed_jwt(secret, body.token)
            if (
                claims is None
                or claims.get("tenant_id") != principal.tenant_id
                or claims.get("embed_id") != record_id
                or int(claims.get("exp", 0)) < int(time.time())
            ):
                return no_store_json(
                    401, {"error": "INVALID_EMBED_TOKEN", "feature_id": FEATURE_ID}
                )
            jti = str(claims.get("jti", ""))
            try:
                conn.execute(
                    """
                    INSERT INTO rj_metabase_embed_jti_nonces_f43 (tenant_id, jti, consumed_at)
                    VALUES (?, ?, ?)
                    """,
                    (principal.tenant_id, jti, utc_now_iso()),
                )
            except sqlite3.IntegrityError:
                return no_store_json(
                    409,
                    {
                        "error": "TOKEN_REPLAY",
                        "feature_id": FEATURE_ID,
                        "jti": jti,
                    },
                )
        elapsed = measure_ms(t0)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "verified": True,
                "jti": jti,
                "rls_tenant_claim": claims.get("sub"),
                "cold_load_sla_met": elapsed < 300.0,
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/zero-seat-embeds/{record_id}")
    async def delete_embed(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_zero_seat_embeds_f43
                SET status = 'DELETED', deleted_at = ?, updated_at = ?, version = version + 1
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (now, now, record_id, principal.tenant_id),
            )
            if cur.rowcount == 0:
                return no_store_json(
                    404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID}
                )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "deleted": True,
                "id": record_id,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.get("/api/v2/rj_metabase/zero-seat-embeds/{record_id}/stream")
    async def stream_embed(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_zero_seat_embeds_f43
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
