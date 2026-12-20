"""Feature 25 (R37-F25) — R16 Feature Flags & Controlled Rollout SDK (4-layer production implementation)."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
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

FEATURE_ID = "R37-F25"
EVENT_TYPE = "com.strataiq.r37.r16_feature_flags_controlled_rollout_sdk.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/r16-feature-flags-controlled-rollout-sdk"


class FeatureFlagCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    flag_key: str = Field(..., min_length=2, max_length=128)
    rollout_pct: float = Field(default=10.0, ge=0.0, le=100.0)
    kill_switch_enabled: bool = False
    variants: list[str] = Field(
        default_factory=lambda: ["control", "treatment"], min_length=1, max_length=10
    )
    stream: bool = False


class FeatureFlagUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    rollout_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    kill_switch_enabled: bool | None = None
    status: Literal["ACTIVE", "DISABLED"] | None = None


class FeatureFlagEvaluateRequest(BaseModel):
    subject_key: str = Field(..., min_length=1, max_length=128)


def _sticky_bucket_bps(salt_sha256: str, subject_key: str) -> int:
    digest = int(sha256_hex(f"{salt_sha256}:{subject_key}")[:8], 16)
    return digest % 10000


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "flag_key": row["flag_key"],
        "rollout_pct": float(row["rollout_pct"]),
        "kill_switch_enabled": bool(row["kill_switch_enabled"]),
        "salt_sha256": row["salt_sha256"],
        "variants": payload.get("variants", ["control", "treatment"]),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f25_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F25 Feature Flags & Rollout SDK"])

    async def _create_flag(request: Request, body: FeatureFlagCreateRequest) -> Any:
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

        salt_sha = sha256_hex(f"{principal.tenant_id}:{body.flag_key}")
        payload = {
            "flag_key": body.flag_key,
            "rollout_pct": body.rollout_pct,
            "kill_switch_enabled": body.kill_switch_enabled,
            "variants": body.variants,
        }
        payload_json = canonical_json(payload)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_experiment_assignments_f25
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

            rec_id = f"f25-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_experiment_assignments_f25 (
                    id, tenant_id, idempotency_key, status,
                    flag_key, rollout_pct, kill_switch_enabled, salt_sha256,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.flag_key,
                    body.rollout_pct,
                    1 if body.kill_switch_enabled else 0,
                    salt_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_experiment_assignments_f25 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "feature_flag.create",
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
                    "flag.created",
                    {"flag_key": body.flag_key, "rollout_pct": body.rollout_pct},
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

    async def _list_flags(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_experiment_assignments_f25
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

    @router.post("/api/v2/rj_metabase/feature-flags")
    async def create_flag(request: Request, body: FeatureFlagCreateRequest) -> Any:
        return await _create_flag(request, body)

    @router.post("/api/v2/rj_metabase/r16-feature-flags-controlled-rollout-sdk")
    async def create_flag_alias(
        request: Request, body: FeatureFlagCreateRequest
    ) -> Any:
        return await _create_flag(request, body)

    @router.get("/api/v2/rj_metabase/feature-flags")
    async def list_flags(request: Request) -> Any:
        return await _list_flags(request)

    @router.get("/api/v2/rj_metabase/r16-feature-flags-controlled-rollout-sdk")
    async def list_flags_alias(request: Request) -> Any:
        return await _list_flags(request)

    @router.get("/api/v2/rj_metabase/feature-flags/{record_id}")
    async def get_flag(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_experiment_assignments_f25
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

    @router.patch("/api/v2/rj_metabase/feature-flags/{record_id}")
    async def update_flag(
        record_id: str, request: Request, body: FeatureFlagUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_experiment_assignments_f25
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
            payload = json.loads(row["payload_json"])
            new_pct = (
                body.rollout_pct
                if body.rollout_pct is not None
                else float(row["rollout_pct"])
            )
            new_kill = (
                body.kill_switch_enabled
                if body.kill_switch_enabled is not None
                else bool(row["kill_switch_enabled"])
            )
            payload["rollout_pct"] = new_pct
            payload["kill_switch_enabled"] = new_kill
            new_status = body.status or row["status"]
            new_version = int(row["version"]) + 1
            payload_json = canonical_json(payload)
            checksum = chained_audit_checksum(
                row["audit_checksum"],
                principal.tenant_id,
                row["idempotency_key"],
                new_status,
                payload_json,
                new_version,
            )
            now = utc_now_iso()
            conn.execute(
                """
                UPDATE rj_metabase_experiment_assignments_f25
                SET status = ?, rollout_pct = ?, kill_switch_enabled = ?,
                    payload_json = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_pct,
                    1 if new_kill else 0,
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_experiment_assignments_f25 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/feature-flags/{record_id}/evaluate")
    async def evaluate_flag(
        record_id: str, request: Request, body: FeatureFlagEvaluateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_experiment_assignments_f25
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        payload = json.loads(row["payload_json"])
        variants = payload.get("variants", ["control", "treatment"])
        bucket_bps = _sticky_bucket_bps(row["salt_sha256"], body.subject_key)
        threshold_bps = round(float(row["rollout_pct"]) * 100.0)
        if bool(row["kill_switch_enabled"]) or row["status"] != "ACTIVE":
            enabled = False
            assigned = variants[0]
            reason = "KILL_SWITCH"
        elif bucket_bps < threshold_bps:
            enabled = True
            assigned = variants[-1] if len(variants) > 1 else variants[0]
            reason = "ROLLOUT_INCLUDED"
        else:
            enabled = False
            assigned = variants[0]
            reason = "ROLLOUT_EXCLUDED"
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "flag_key": row["flag_key"],
                "subject_key": body.subject_key,
                "bucket_bps": bucket_bps,
                "enabled": enabled,
                "variant": assigned,
                "reason": reason,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.delete("/api/v2/rj_metabase/feature-flags/{record_id}")
    async def delete_flag(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_experiment_assignments_f25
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

    @router.get("/api/v2/rj_metabase/feature-flags/{record_id}/stream")
    async def stream_flag(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_experiment_assignments_f25
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
