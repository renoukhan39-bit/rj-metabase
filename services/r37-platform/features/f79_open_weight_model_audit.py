"""Feature 79 (R37-F79) — Open-Weight AI Model Research & Licensing Audit."""

from __future__ import annotations

import hashlib
import hmac
import json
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

FEATURE_ID = "R37-F79"
EVENT_TYPE = "com.strataiq.r37.open_weight_ai_model_research_licensing_audit.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/open-weight-ai-model-research-licensing-audit"

DeploymentCombo = Literal["budget_a40", "balanced_l40s", "enterprise_h100"]

DEPLOYMENT_COST_PER_1K_USD: dict[str, float] = {
    "budget_a40": 0.08,
    "balanced_l40s": 0.14,
    "enterprise_h100": 0.20,
}

ALLOWED_COMMERCIAL_LICENSES = frozenset({"Apache-2.0", "MIT", "BSD-3-Clause"})
QUARANTINED_MODELS = frozenset({"timesfm 3.0", "moirai 2.0", "jina reranker v3.5"})


class ModelEntry(BaseModel):
    model_name: str
    weight_license: str
    vram_gb: float = Field(default=8.0, ge=0.0, le=160.0)
    role: str = "metabot_sql"


class ModelAuditCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    audit_slug: str = Field(..., min_length=3, max_length=96)
    deployment_combo: DeploymentCombo = "balanced_l40s"
    approved_models: list[ModelEntry] = Field(
        default_factory=lambda: [
            ModelEntry(
                model_name="Qwen3-Coder-30B-A3B-Instruct",
                weight_license="Apache-2.0",
                vram_gb=28.0,
                role="metabot_sql",
            ),
            ModelEntry(
                model_name="Qwen3Guard-Stream",
                weight_license="Apache-2.0",
                vram_gb=6.0,
                role="sql_pii_guard",
            ),
        ],
        min_length=1,
        max_length=20,
    )
    stream: bool = False


class ModelAuditUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "ARCHIVED"] | None = None
    deployment_combo: DeploymentCombo | None = None


class EvaluateModelRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    model_name: str = Field(..., min_length=2, max_length=128)
    weight_license: str = Field(..., min_length=2, max_length=64)
    vram_gb: float = Field(default=8.0, ge=0.0, le=160.0)


def _is_quarantined_model(model_name: str) -> bool:
    normalized = model_name.strip().lower()
    return any(trap in normalized for trap in QUARANTINED_MODELS)


def _is_license_violation(model_name: str, weight_license: str) -> bool:
    return (
        _is_quarantined_model(model_name)
        or weight_license.strip() not in ALLOWED_COMMERCIAL_LICENSES
    )


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "audit_slug": row["audit_slug"],
        "deployment_combo": row["deployment_combo"],
        "approved_models": payload.get("approved_models", []),
        "models_audited": int(row["models_audited"]),
        "quarantined_count": int(row["quarantined_count"]),
        "estimated_cost_per_1k_usd": float(row["estimated_cost_per_1k_usd"]),
        "audit_sha256": row["audit_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f79_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F79 Open-Weight AI Model Research & Licensing Audit"])

    async def _create_audit(request: Request, body: ModelAuditCreateRequest) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        idem = extract_idempotency_key(request, body.idempotency_key)
        blocked = check_rate_and_degraded(
            ctx, principal, FEATURE_ID, idem, body.model_dump()
        )
        if blocked is not None:
            return blocked

        for model in body.approved_models:
            if _is_license_violation(model.model_name, model.weight_license):
                return no_store_json(
                    403,
                    {
                        "error": "LICENSE_QUARANTINE_VIOLATION",
                        "feature_id": FEATURE_ID,
                        "model_name": model.model_name,
                        "weight_license": model.weight_license,
                    },
                )

        estimated_cost = DEPLOYMENT_COST_PER_1K_USD[body.deployment_combo]
        approved_models_dump = [m.model_dump() for m in body.approved_models]
        payload = {
            "audit_slug": body.audit_slug,
            "deployment_combo": body.deployment_combo,
            "approved_models": approved_models_dump,
            "estimated_cost_per_1k_usd": estimated_cost,
        }
        payload_json = canonical_json(payload)
        audit_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")
        models_audited = len(approved_models_dump)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_ai_model_audits_f79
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

            rec_id = f"f79-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_ai_model_audits_f79 (
                    id, tenant_id, idempotency_key, status,
                    audit_slug, deployment_combo, models_audited,
                    quarantined_count, estimated_cost_per_1k_usd,
                    audit_sha256, payload_json, audit_checksum, schema_version,
                    version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, 0, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.audit_slug,
                    body.deployment_combo,
                    models_audited,
                    estimated_cost,
                    audit_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_ai_model_audits_f79 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            models_audited,
            "ai_model_audit.create",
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
                    "ai_model_audit.created",
                    {
                        "deployment_combo": body.deployment_combo,
                        "models_audited": models_audited,
                        "estimated_cost_per_1k_usd": estimated_cost,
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
                "record": _row_to_record(row),
                "events": events,
            },
        )

    async def _list_audits(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_ai_model_audits_f79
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

    @router.post("/api/v2/rj_metabase/ai-model-audits")
    async def create_audit(request: Request, body: ModelAuditCreateRequest) -> Any:
        return await _create_audit(request, body)

    @router.post("/api/v2/rj_metabase/open-weight-ai-model-research-licensing-audit")
    async def create_audit_alias(
        request: Request, body: ModelAuditCreateRequest
    ) -> Any:
        return await _create_audit(request, body)

    @router.get("/api/v2/rj_metabase/ai-model-audits")
    async def list_audits(request: Request) -> Any:
        return await _list_audits(request)

    @router.get("/api/v2/rj_metabase/open-weight-ai-model-research-licensing-audit")
    async def list_audits_alias(request: Request) -> Any:
        return await _list_audits(request)

    @router.get("/api/v2/rj_metabase/ai-model-audits/{audit_id}")
    async def get_audit(request: Request, audit_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_ai_model_audits_f79
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (audit_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": audit_id}
            )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(row),
            },
        )

    @router.patch("/api/v2/rj_metabase/ai-model-audits/{audit_id}")
    async def update_audit(
        request: Request, audit_id: str, body: ModelAuditUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_ai_model_audits_f79
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (audit_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": audit_id},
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
            new_combo = body.deployment_combo or row["deployment_combo"]
            new_cost = DEPLOYMENT_COST_PER_1K_USD[new_combo]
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
                UPDATE rj_metabase_ai_model_audits_f79
                SET status = ?, deployment_combo = ?, estimated_cost_per_1k_usd = ?,
                    audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    new_combo,
                    new_cost,
                    new_checksum,
                    new_version,
                    now,
                    audit_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_ai_model_audits_f79 WHERE id = ?",
                (audit_id,),
            ).fetchone()
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(updated),
            },
        )

    @router.post("/api/v2/rj_metabase/ai-model-audits/{audit_id}/evaluate-model")
    async def evaluate_model(
        request: Request, audit_id: str, body: EvaluateModelRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_ai_model_audits_f79
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (audit_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": audit_id},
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
            if _is_license_violation(body.model_name, body.weight_license):
                return no_store_json(
                    403,
                    {
                        "error": "LICENSE_QUARANTINE_VIOLATION",
                        "feature_id": FEATURE_ID,
                        "model_name": body.model_name,
                        "weight_license": body.weight_license,
                    },
                )

            new_count = int(row["models_audited"]) + 1
            new_version = int(row["version"]) + 1
            now = utc_now_iso()
            attestation_msg = (
                f"{principal.tenant_id}:{audit_id}:{body.model_name}:"
                f"{body.weight_license}:{new_version}"
            )
            license_attestation_hmac = hmac.new(
                get_validated_signing_secret(),
                attestation_msg.encode(),
                hashlib.sha256,
            ).hexdigest()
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
                UPDATE rj_metabase_ai_model_audits_f79
                SET models_audited = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_count,
                    new_checksum,
                    new_version,
                    now,
                    audit_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_ai_model_audits_f79 WHERE id = ?",
                (audit_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        estimated_cost = float(updated["estimated_cost_per_1k_usd"])
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            audit_id,
            1,
            "ai_model_audit.evaluate_model",
            elapsed,
        )
        record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            audit_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [
                (
                    "ai_model_audit.model_evaluated",
                    {
                        "model_name": body.model_name,
                        "weight_license": body.weight_license,
                        "vram_gb": body.vram_gb,
                        "commercial_safe": True,
                        "license_attestation_hmac": license_attestation_hmac,
                        "estimated_cost_per_1k_usd": estimated_cost,
                    },
                )
            ],
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": elapsed,
                "commercial_safe": True,
                "license_attestation_hmac": license_attestation_hmac,
                "estimated_cost_per_1k_usd": estimated_cost,
                "record": _row_to_record(updated),
            },
        )

    @router.delete("/api/v2/rj_metabase/ai-model-audits/{audit_id}")
    async def delete_audit(request: Request, audit_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_ai_model_audits_f79
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (audit_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": audit_id},
                )
            conn.execute(
                """
                UPDATE rj_metabase_ai_model_audits_f79
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (now, now, audit_id, principal.tenant_id),
            )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, audit_id)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "deleted": True,
                "id": audit_id,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.get("/api/v2/rj_metabase/ai-model-audits/{audit_id}/stream")
    async def stream_audit(request: Request, audit_id: str) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_ai_model_audits_f79
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (audit_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": audit_id}
            )
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, audit_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
