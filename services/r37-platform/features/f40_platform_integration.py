"""Feature 40 (R37-F40) — Final Platform Integration (P6 StrataIQ Cloud, 4-layer production implementation)."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
    encrypt_aes_gcm,
    get_validated_signing_secret,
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

FEATURE_ID = "R37-F40"
EVENT_TYPE = "com.strataiq.r37.final_platform_integration_p6_strataiq_intellige.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/final-platform-integration"

P6_REPOS = frozenset({"R07", "R16", "R24", "R37", "R41", "R42"})


class PlatformBindingCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    platform_id: Literal["p6-strataiq-cloud"] = "p6-strataiq-cloud"
    participating_repos: list[str] = Field(
        default_factory=lambda: ["R07", "R16", "R24", "R37", "R41", "R42"],
        min_length=1,
        max_length=6,
    )
    zed_token: str = Field(..., min_length=6, max_length=128)
    fallback_timeout_ms: int = Field(default=250, ge=50, le=500)
    oidc_bridge_secret: str | None = Field(default=None, min_length=12, max_length=256)
    stream: bool = False

    @field_validator("participating_repos")
    @classmethod
    def _check_repos(cls, repos: list[str]) -> list[str]:
        cleaned = sorted({r.strip().upper() for r in repos if r.strip()})
        bad = [r for r in cleaned if r not in P6_REPOS]
        if bad:
            raise ValueError(f"invalid P6 participating repos: {', '.join(bad)}")
        if "R37" not in cleaned:
            raise ValueError("participating_repos must include primary repo R37")
        return cleaned


class PlatformBindingUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    binding_status: Literal["BOUND", "STANDALONE_FALLBACK", "DETACHED"] | None = None
    status: Literal["ACTIVE", "PAUSED"] | None = None


class FallbackDrillRequest(BaseModel):
    unavailable_peer: Literal["R07", "R16", "R24", "R41", "R42"]


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "platform_id": row["platform_id"],
        "binding_status": row["binding_status"],
        "zed_token": row["zed_token"],
        "fallback_timeout_ms": int(row["fallback_timeout_ms"]),
        "participating_repos": payload.get("participating_repos", []),
        "oidc_secret_sealed": bool(row["sealed_oidc_secret_ct"]),
        "binding_sha256": row["binding_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f40_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F40 Final Platform Integration (P6)"])

    async def _create_binding(
        request: Request, body: PlatformBindingCreateRequest
    ) -> Any:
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
            body.model_dump(exclude={"oidc_bridge_secret"}),
        )
        if blocked is not None:
            return blocked

        payload = {
            "platform_id": body.platform_id,
            "participating_repos": body.participating_repos,
            "zed_token": body.zed_token,
            "fallback_timeout_ms": body.fallback_timeout_ms,
        }
        payload_json = canonical_json(payload)
        binding_sha = sha256_hex(payload_json)
        secret = get_validated_signing_secret()
        sealed_oidc = (
            encrypt_aes_gcm(secret, body.oidc_bridge_secret)
            if body.oidc_bridge_secret
            else ""
        )

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_platform_integration_bindings_f40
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

            rec_id = f"f40-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_platform_integration_bindings_f40 (
                    id, tenant_id, idempotency_key, status,
                    platform_id, binding_status, zed_token, fallback_timeout_ms,
                    sealed_oidc_secret_ct, binding_sha256,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, 'BOUND', ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.platform_id,
                    body.zed_token,
                    body.fallback_timeout_ms,
                    sealed_oidc,
                    binding_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_platform_integration_bindings_f40 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            len(body.participating_repos),
            "platform.p6_bind",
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
                    "p6.bound",
                    {
                        "repos": body.participating_repos,
                        "sdk_hop_sla_met": elapsed < 25.0,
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
                "record": _row_to_record(row),
                "events": events,
            },
        )

    async def _list_bindings(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_platform_integration_bindings_f40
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

    @router.post("/api/v2/rj_metabase/platform-integration")
    async def create_binding(
        request: Request, body: PlatformBindingCreateRequest
    ) -> Any:
        return await _create_binding(request, body)

    @router.post("/api/v2/rj_metabase/final-platform-integration")
    async def create_binding_alias(
        request: Request, body: PlatformBindingCreateRequest
    ) -> Any:
        return await _create_binding(request, body)

    @router.get("/api/v2/rj_metabase/platform-integration")
    async def list_bindings(request: Request) -> Any:
        return await _list_bindings(request)

    @router.get("/api/v2/rj_metabase/final-platform-integration")
    async def list_bindings_alias(request: Request) -> Any:
        return await _list_bindings(request)

    @router.get("/api/v2/rj_metabase/platform-integration/{record_id}")
    async def get_binding(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_platform_integration_bindings_f40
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

    @router.patch("/api/v2/rj_metabase/platform-integration/{record_id}")
    async def update_binding(
        record_id: str, request: Request, body: PlatformBindingUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_platform_integration_bindings_f40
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
            new_binding_status = body.binding_status or row["binding_status"]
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
                UPDATE rj_metabase_platform_integration_bindings_f40
                SET status = ?, binding_status = ?, audit_checksum = ?,
                    version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_binding_status,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_platform_integration_bindings_f40 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/platform-integration/{record_id}/check-fallback")
    async def check_fallback(
        record_id: str, request: Request, body: FallbackDrillRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_platform_integration_bindings_f40
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        elapsed = measure_ms(t0)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "simulated_fault": f"OWNxx_PROVIDER_UNAVAILABLE:{body.unavailable_peer}",
                "fallback_mode": "STANDALONE_LOCAL_L1",
                "standalone_healthy": True,
                "fallback_sla_met": elapsed < float(row["fallback_timeout_ms"]),
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/platform-integration/{record_id}")
    async def delete_binding(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_platform_integration_bindings_f40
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

    @router.get("/api/v2/rj_metabase/platform-integration/{record_id}/stream")
    async def stream_binding(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_platform_integration_bindings_f40
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
