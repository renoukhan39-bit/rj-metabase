"""Feature 71 (R37-F71) — Sovereign Air-Gapped BI Container Pack (4-layer production implementation)."""

from __future__ import annotations

import hashlib
import hmac
import time
import uuid
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
    get_validated_signing_secret,
    sha256_hex,
    utc_now_iso,
)
from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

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

FEATURE_ID = "R37-F71"
EVENT_TYPE = "com.strataiq.r37.sovereign_air_gapped_bi_container_pack.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/sovereign-air-gapped-bi-container-pack"


class JdbcDriverArtifact(BaseModel):
    driver_name: str = Field(..., min_length=2, max_length=64)
    sha256_digest: str = Field(..., pattern=r"^[0-9a-fA-F]{64}$")


class AirgapPackCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    pack_slug: str = Field(..., min_length=3, max_length=96)
    helm_chart_version: str = "1.0.0"
    local_duckdb_enabled: bool = True
    local_r38_model: Literal["Qwen3-8B", "Qwen3-Coder-30B-A3B", "Chronos-2"] = (
        "Qwen3-8B"
    )
    allow_outbound_internet: bool = False
    jdbc_drivers: list[JdbcDriverArtifact] = Field(..., min_length=1, max_length=16)
    stream: bool = False


class AirgapPackUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "SEALED", "ARCHIVED"] | None = None
    helm_chart_version: str | None = None


class VerifyBundleRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    bundle_signature_hmac: str = Field(..., pattern=r"^[0-9a-fA-F]{64}$")
    outbound_egress_detected: bool = False


def _row_to_record(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "pack_slug": row["pack_slug"],
        "helm_chart_version": row["helm_chart_version"],
        "local_duckdb_enabled": bool(row["local_duckdb_enabled"]),
        "local_r38_model": row["local_r38_model"],
        "verifications_count": int(row["verifications_count"]),
        "pack_sha256": row["pack_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _sign_bundle_manifest(tenant_id: str, pack_sha: str) -> str:
    return hmac.new(
        get_validated_signing_secret(),
        f"{tenant_id}:{pack_sha}".encode(),
        hashlib.sha256,
    ).hexdigest()


def build_f71_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F71 Sovereign Air-Gapped BI Container Pack"])

    async def _create_pack(request: Request, body: AirgapPackCreateRequest) -> Any:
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
            body.model_dump(),
        )
        if blocked is not None:
            return blocked

        if body.allow_outbound_internet:
            return no_store_json(
                403,
                {
                    "error": "AIRGAP_OUTBOUND_INTERNET_FORBIDDEN",
                    "feature_id": FEATURE_ID,
                },
            )

        payload = {
            "pack_slug": body.pack_slug,
            "helm_chart_version": body.helm_chart_version,
            "local_duckdb_enabled": body.local_duckdb_enabled,
            "local_r38_model": body.local_r38_model,
            "jdbc_drivers": [
                {
                    "driver_name": d.driver_name,
                    "sha256_digest": d.sha256_digest.lower(),
                }
                for d in body.jdbc_drivers
            ],
        }
        payload_json = canonical_json(payload)
        pack_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")
        bundle_manifest_hmac = _sign_bundle_manifest(principal.tenant_id, pack_sha)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_airgap_packs_f71
                WHERE tenant_id = ? AND idempotency_key = ?
                """,
                (principal.tenant_id, idem),
            ).fetchone()
            if existing is not None:
                if existing["payload_json"] == payload_json:
                    replay_hmac = _sign_bundle_manifest(
                        principal.tenant_id, existing["pack_sha256"]
                    )
                    return no_store_json(
                        200,
                        {
                            "feature_id": FEATURE_ID,
                            "idempotent_replay": True,
                            "latency_ms": measure_ms(t0),
                            "bundle_manifest_hmac": replay_hmac,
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

            rec_id = f"f71-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_airgap_packs_f71 (
                    id, tenant_id, idempotency_key, status,
                    pack_slug, helm_chart_version, local_duckdb_enabled,
                    local_r38_model, verifications_count, pack_sha256,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, 0, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.pack_slug,
                    body.helm_chart_version,
                    1 if body.local_duckdb_enabled else 0,
                    body.local_r38_model,
                    pack_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_airgap_packs_f71 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "airgap_pack.create",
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
                    "airgap_pack.created",
                    {
                        "pack_slug": body.pack_slug,
                        "helm_chart_version": body.helm_chart_version,
                        "local_duckdb_enabled": body.local_duckdb_enabled,
                        "local_r38_model": body.local_r38_model,
                        "jdbc_driver_count": len(body.jdbc_drivers),
                    },
                )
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
                "bundle_manifest_hmac": bundle_manifest_hmac,
                "record": _row_to_record(row),
                "events": events,
            },
        )

    async def _list_packs(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_airgap_packs_f71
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

    @router.post("/api/v2/rj_metabase/airgap-packs")
    async def create_pack(request: Request, body: AirgapPackCreateRequest) -> Any:
        return await _create_pack(request, body)

    @router.post("/api/v2/rj_metabase/sovereign-air-gapped-bi-container-pack")
    async def create_pack_alias(request: Request, body: AirgapPackCreateRequest) -> Any:
        return await _create_pack(request, body)

    @router.get("/api/v2/rj_metabase/airgap-packs")
    async def list_packs(request: Request) -> Any:
        return await _list_packs(request)

    @router.get("/api/v2/rj_metabase/sovereign-air-gapped-bi-container-pack")
    async def list_packs_alias(request: Request) -> Any:
        return await _list_packs(request)

    @router.get("/api/v2/rj_metabase/airgap-packs/{pack_id}")
    async def get_pack(request: Request, pack_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_airgap_packs_f71
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (pack_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": pack_id}
            )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(row),
            },
        )

    @router.patch("/api/v2/rj_metabase/airgap-packs/{pack_id}")
    async def update_pack(
        request: Request, pack_id: str, body: AirgapPackUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_airgap_packs_f71
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (pack_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": pack_id},
                )
            if int(row["version"]) != body.expected_version:
                return no_store_json(
                    409,
                    {
                        "error": "VERSION_CONFLICT",
                        "feature_id": FEATURE_ID,
                        "expected_version": body.expected_version,
                        "actual_version": int(row["version"]),
                    },
                )
            new_status = body.status or row["status"]
            new_helm_version = (
                body.helm_chart_version
                if body.helm_chart_version is not None
                else row["helm_chart_version"]
            )
            new_version = int(row["version"]) + 1
            now = utc_now_iso()
            new_checksum = chained_audit_checksum(
                row["audit_checksum"],
                principal.tenant_id,
                row["idempotency_key"],
                new_status,
                row["payload_json"],
                new_version,
            )
            conn.execute(
                """
                UPDATE rj_metabase_airgap_packs_f71
                SET status = ?, helm_chart_version = ?,
                    audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    new_helm_version,
                    new_checksum,
                    new_version,
                    now,
                    pack_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_airgap_packs_f71 WHERE id = ?",
                (pack_id,),
            ).fetchone()

        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(updated),
            },
        )

    @router.post("/api/v2/rj_metabase/airgap-packs/{pack_id}/verify-bundle")
    async def verify_bundle(
        request: Request, pack_id: str, body: VerifyBundleRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        if body.outbound_egress_detected:
            return no_store_json(
                403,
                {
                    "error": "AIRGAP_EGRESS_VIOLATION",
                    "feature_id": FEATURE_ID,
                },
            )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_airgap_packs_f71
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (pack_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": pack_id},
                )
            if int(row["version"]) != body.expected_version:
                return no_store_json(
                    409,
                    {
                        "error": "VERSION_CONFLICT",
                        "feature_id": FEATURE_ID,
                        "expected_version": body.expected_version,
                        "actual_version": int(row["version"]),
                    },
                )
            expected_hmac = _sign_bundle_manifest(
                principal.tenant_id, row["pack_sha256"]
            )
            if not hmac.compare_digest(
                expected_hmac, body.bundle_signature_hmac.lower()
            ):
                return no_store_json(
                    403,
                    {
                        "error": "INVALID_JDBC_BUNDLE_SIGNATURE",
                        "feature_id": FEATURE_ID,
                    },
                )

            new_verifications = int(row["verifications_count"]) + 1
            new_version = int(row["version"]) + 1
            now = utc_now_iso()
            new_checksum = chained_audit_checksum(
                row["audit_checksum"],
                principal.tenant_id,
                row["idempotency_key"],
                row["status"],
                row["payload_json"],
                new_version,
            )
            conn.execute(
                """
                UPDATE rj_metabase_airgap_packs_f71
                SET verifications_count = ?, audit_checksum = ?,
                    version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_verifications,
                    new_checksum,
                    new_version,
                    now,
                    pack_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_airgap_packs_f71 WHERE id = ?",
                (pack_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            pack_id,
            1,
            "airgap_pack.verify_bundle",
            elapsed,
        )
        record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            pack_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [
                (
                    "airgap_pack.bundle_verified",
                    {
                        "pack_id": pack_id,
                        "verifications_count": new_verifications,
                        "signature_verified": True,
                        "zero_outbound_internet": True,
                    },
                )
            ],
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "signature_verified": True,
                "zero_outbound_internet": True,
                "record": _row_to_record(updated),
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/airgap-packs/{pack_id}")
    async def delete_pack(request: Request, pack_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_airgap_packs_f71
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (pack_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": pack_id},
                )
            conn.execute(
                """
                UPDATE rj_metabase_airgap_packs_f71
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (now, now, pack_id, principal.tenant_id),
            )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, pack_id)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "deleted": True,
                "id": pack_id,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.get("/api/v2/rj_metabase/airgap-packs/{pack_id}/stream")
    async def stream_pack(request: Request, pack_id: str) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_airgap_packs_f71
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (pack_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": pack_id}
            )
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, pack_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
