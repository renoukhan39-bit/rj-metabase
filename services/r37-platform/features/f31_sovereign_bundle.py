"""Feature 31 (R37-F31) — Air-Gapped Sovereign Docker/Helm Bundle (4-layer production implementation)."""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
    encrypt_aes_gcm,
    get_validated_signing_secret,
    sign_ed25519_hex,
    utc_now_iso,
    verify_ed25519_hex,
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

FEATURE_ID = "R37-F31"
EVENT_TYPE = "com.strataiq.r37.air_gapped_sovereign_docker_helm_bundle.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/air-gapped-sovereign-docker-helm-bundle"
ATTEST_PURPOSE = "r37-f31-sovereign-sbom"

_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
_DIGEST_RE = re.compile(r"^.+@sha256:[0-9a-f]{64}$")


class SovereignBundleCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    helm_chart_name: str = Field(..., min_length=2, max_length=128)
    release_version: str = Field(..., min_length=5, max_length=32)
    airgap_mode: bool = True
    oci_images: list[str] = Field(..., min_length=1, max_length=64)
    registry_pull_secret: str | None = Field(
        default=None, min_length=12, max_length=256
    )
    stream: bool = False

    @field_validator("release_version")
    @classmethod
    def _check_semver(cls, v: str) -> str:
        val = v.strip()
        if not _SEMVER_RE.match(val):
            raise ValueError("release_version must be semver (e.g. 1.2.0)")
        return val

    @field_validator("oci_images")
    @classmethod
    def _check_pinned_digests(cls, imgs: list[str]) -> list[str]:
        cleaned: list[str] = []
        for img in imgs:
            val = img.strip()
            if not _DIGEST_RE.match(val):
                raise ValueError(
                    "oci_images must be pinned with immutable @sha256:<64-hex> digests"
                )
            cleaned.append(val)
        return cleaned


class SovereignBundleUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "ROLLED_BACK", "ARCHIVED"] | None = None


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "helm_chart_name": row["helm_chart_name"],
        "release_version": row["release_version"],
        "airgap_mode": bool(row["airgap_mode"]),
        "image_count": int(row["image_count"]),
        "oci_images": payload.get("oci_images", []),
        "attestation_ed25519": row["attestation_ed25519"],
        "pull_secret_sealed": bool(row["sealed_pull_secret_ct"]),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f31_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F31 Air-Gapped Sovereign Bundle"])

    async def _create_bundle(
        request: Request, body: SovereignBundleCreateRequest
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
            body.model_dump(exclude={"registry_pull_secret"}),
        )
        if blocked is not None:
            return blocked

        payload = {
            "helm_chart_name": body.helm_chart_name,
            "release_version": body.release_version,
            "airgap_mode": body.airgap_mode,
            "oci_images": body.oci_images,
        }
        payload_json = canonical_json(payload)
        secret = get_validated_signing_secret()
        attest_sig = sign_ed25519_hex(secret, ATTEST_PURPOSE, payload_json)
        sealed_pull = (
            encrypt_aes_gcm(secret, body.registry_pull_secret)
            if body.registry_pull_secret
            else ""
        )

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_deployment_release_meta_f31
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

            rec_id = f"f31-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_deployment_release_meta_f31 (
                    id, tenant_id, idempotency_key, status,
                    helm_chart_name, release_version, airgap_mode, image_count,
                    attestation_ed25519, sealed_pull_secret_ct,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.helm_chart_name,
                    body.release_version,
                    1 if body.airgap_mode else 0,
                    len(body.oci_images),
                    attest_sig,
                    sealed_pull,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_deployment_release_meta_f31 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            len(body.oci_images),
            "sovereign.bundle_publish",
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
                    "sbom.attested",
                    {"images": len(body.oci_images), "airgap": body.airgap_mode},
                ),
                ("cluster.boot_budget", {"sla_met": elapsed < 90000.0}),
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

    async def _list_bundles(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_deployment_release_meta_f31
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

    @router.post("/api/v2/rj_metabase/sovereign-bundles")
    async def create_bundle(
        request: Request, body: SovereignBundleCreateRequest
    ) -> Any:
        return await _create_bundle(request, body)

    @router.post("/api/v2/rj_metabase/air-gapped-sovereign-docker-helm-bundle")
    async def create_bundle_alias(
        request: Request, body: SovereignBundleCreateRequest
    ) -> Any:
        return await _create_bundle(request, body)

    @router.get("/api/v2/rj_metabase/sovereign-bundles")
    async def list_bundles(request: Request) -> Any:
        return await _list_bundles(request)

    @router.get("/api/v2/rj_metabase/air-gapped-sovereign-docker-helm-bundle")
    async def list_bundles_alias(request: Request) -> Any:
        return await _list_bundles(request)

    @router.get("/api/v2/rj_metabase/sovereign-bundles/{record_id}")
    async def get_bundle(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_deployment_release_meta_f31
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

    @router.patch("/api/v2/rj_metabase/sovereign-bundles/{record_id}")
    async def update_bundle(
        record_id: str, request: Request, body: SovereignBundleUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_deployment_release_meta_f31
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
                UPDATE rj_metabase_deployment_release_meta_f31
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
                "SELECT * FROM rj_metabase_deployment_release_meta_f31 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/sovereign-bundles/{record_id}/verify-attestation")
    async def verify_attestation(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_deployment_release_meta_f31
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        secret = get_validated_signing_secret()
        sig_ok = verify_ed25519_hex(
            secret, ATTEST_PURPOSE, row["payload_json"], row["attestation_ed25519"]
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "attestation_valid": sig_ok,
                "airgap_mode": bool(row["airgap_mode"]),
                "latency_ms": measure_ms(t0),
            },
        )

    @router.delete("/api/v2/rj_metabase/sovereign-bundles/{record_id}")
    async def delete_bundle(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_deployment_release_meta_f31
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

    @router.get("/api/v2/rj_metabase/sovereign-bundles/{record_id}/stream")
    async def stream_bundle(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_deployment_release_meta_f31
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
