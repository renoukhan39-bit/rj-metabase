"""Feature 50 (R37-F50) — Automated Root-Cause & Variance Tree (4-layer production implementation)."""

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

FEATURE_ID = "R37-F50"
EVENT_TYPE = "com.strataiq.r37.automated_root_cause_variance_tree.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/automated-root-cause-variance-tree"


class VarianceSegment(BaseModel):
    dimension: str = Field(..., min_length=1, max_length=64)
    bucket: str = Field(..., min_length=1, max_length=96)
    baseline: float
    current: float


class VarianceTreeCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    metric_name: str = Field(..., min_length=2, max_length=96)
    baseline_value: float
    current_value: float
    max_buckets: int = Field(default=20, ge=1, le=20)
    segments: list[VarianceSegment] = Field(..., min_length=1, max_length=100)
    stream: bool = False


class VarianceTreeUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "ARCHIVED"] | None = None


class AttributeVarianceRequest(BaseModel):
    top_k: int = Field(default=3, ge=1, le=20)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "metric_name": row["metric_name"],
        "baseline_value": float(row["baseline_value"]),
        "current_value": float(row["current_value"]),
        "total_delta": float(row["total_delta"]),
        "max_buckets": int(row["max_buckets"]),
        "pruned_bucket_count": int(row["pruned_bucket_count"]),
        "top_drivers": payload.get("top_drivers", []),
        "aggregated_stats_only": bool(payload.get("aggregated_stats_only", True)),
        "tree_sha256": row["tree_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f50_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F50 Automated Root-Cause & Variance Tree"])

    async def _create_tree(request: Request, body: VarianceTreeCreateRequest) -> Any:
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

        total_delta = round(body.current_value - body.baseline_value, 6)
        drivers: list[dict[str, Any]] = []
        for seg in body.segments:
            delta = round(seg.current - seg.baseline, 6)
            contribution_pct = (
                round((delta / total_delta) * 100.0, 2)
                if abs(total_delta) > 1e-9
                else 0.0
            )
            drivers.append(
                {
                    "dimension": seg.dimension.strip(),
                    "bucket": seg.bucket.strip(),
                    "baseline": seg.baseline,
                    "current": seg.current,
                    "delta": delta,
                    "contribution_pct": contribution_pct,
                }
            )
        drivers.sort(key=lambda item: abs(item["delta"]), reverse=True)
        pruned_bucket_count = max(0, len(body.segments) - body.max_buckets)
        top_drivers = drivers[: body.max_buckets]

        payload = {
            "metric_name": body.metric_name,
            "baseline_value": body.baseline_value,
            "current_value": body.current_value,
            "total_delta": total_delta,
            "max_buckets": body.max_buckets,
            "pruned_bucket_count": pruned_bucket_count,
            "top_drivers": top_drivers,
            "aggregated_stats_only": True,
        }
        payload_json = canonical_json(payload)
        tree_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_variance_trees_f50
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

            rec_id = f"f50-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_variance_trees_f50 (
                    id, tenant_id, idempotency_key, status,
                    metric_name, baseline_value, current_value, total_delta,
                    max_buckets, pruned_bucket_count, tree_sha256,
                    payload_json, audit_checksum, schema_version,
                    version, deleted_at, created_at, updated_at
                ) VALUES (
                    ?, ?, ?, 'ACTIVE',
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    1, NULL, ?, ?
                )
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.metric_name,
                    body.baseline_value,
                    body.current_value,
                    total_delta,
                    body.max_buckets,
                    pruned_bucket_count,
                    tree_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_variance_trees_f50 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "variance_tree.create",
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
                    "variance_tree.computed",
                    {
                        "metric_name": body.metric_name,
                        "total_delta": total_delta,
                        "pruned_bucket_count": pruned_bucket_count,
                        "variance_sla_met": elapsed < 5000.0,
                        "aggregated_stats_only": True,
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
                "variance_sla_met": elapsed < 5000.0,
                "aggregated_stats_only": True,
                "record": _row_to_record(row),
                "events": events,
            },
        )

    async def _list_trees(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_variance_trees_f50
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

    @router.post("/api/v2/rj_metabase/variance-trees")
    async def create_tree(request: Request, body: VarianceTreeCreateRequest) -> Any:
        return await _create_tree(request, body)

    @router.post("/api/v2/rj_metabase/automated-root-cause-variance-tree")
    async def create_tree_alias(
        request: Request, body: VarianceTreeCreateRequest
    ) -> Any:
        return await _create_tree(request, body)

    @router.get("/api/v2/rj_metabase/variance-trees")
    async def list_trees(request: Request) -> Any:
        return await _list_trees(request)

    @router.get("/api/v2/rj_metabase/automated-root-cause-variance-tree")
    async def list_trees_alias(request: Request) -> Any:
        return await _list_trees(request)

    @router.get("/api/v2/rj_metabase/variance-trees/{record_id}")
    async def get_tree(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_variance_trees_f50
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

    @router.patch("/api/v2/rj_metabase/variance-trees/{record_id}")
    async def update_tree(
        record_id: str, request: Request, body: VarianceTreeUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_variance_trees_f50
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
                UPDATE rj_metabase_variance_trees_f50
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
                "SELECT * FROM rj_metabase_variance_trees_f50 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/variance-trees/{record_id}/attribute")
    async def attribute_variance(
        record_id: str, request: Request, body: AttributeVarianceRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_variance_trees_f50
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        payload = json.loads(row["payload_json"])
        top_drivers = payload.get("top_drivers", [])[: body.top_k]
        elapsed = measure_ms(t0)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "top_drivers": top_drivers,
                "total_delta": float(row["total_delta"]),
                "pruned_bucket_count": int(row["pruned_bucket_count"]),
                "aggregated_stats_only": True,
                "variance_sla_met": elapsed < 5000.0,
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/variance-trees/{record_id}")
    async def delete_tree(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_variance_trees_f50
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

    @router.get("/api/v2/rj_metabase/variance-trees/{record_id}/stream")
    async def stream_tree(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_variance_trees_f50
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
