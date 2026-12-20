"""Feature 41 (R37-F41) — Declarative Semantic Metrics Layer (R37 Platform 4-layer unification bridge)."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Literal

from db import canonical_json, chained_audit_checksum, utc_now_iso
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

FEATURE_ID = "R37-F41"
EVENT_TYPE = "com.strataiq.r37.semantic_metrics.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/declarative-semantic-metrics-layer"


class F41CreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    resource_slug: str = Field(..., min_length=3, max_length=96)
    config: dict[str, Any] = Field(default_factory=dict)
    stream: bool = False


def _row_to_record(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "resource_slug": row["resource_slug"],
        "upstream_pr_ref": row["upstream_pr_ref"],
        "config": json.loads(row["payload_json"]),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f41_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F41 Declarative Semantic Metrics Layer"])

    async def _create(request: Request, body: F41CreateRequest) -> Any:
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

        payload_json = canonical_json(
            {"resource_slug": body.resource_slug, "config": body.config}
        )
        with ctx.db.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM rj_metabase_semantic_metrics_f41 WHERE tenant_id = ? AND idempotency_key = ?",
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
            rec_id = f"f41-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_semantic_metrics_f41 (
                    id, tenant_id, idempotency_key, status, resource_slug,
                    upstream_pr_ref, payload_json, audit_checksum, schema_version,
                    version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.resource_slug,
                    "#26 (MERGED)",
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_semantic_metrics_f41 WHERE id = ?", (rec_id,)
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "r37_f41.create",
            elapsed,
        )
        events = record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            rec_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [("r37_f41.created", {"resource_slug": body.resource_slug})],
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

    async def _list(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_semantic_metrics_f41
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

    @router.post("/api/v2/rj_metabase/semantic-metrics-v2")
    async def create_primary(request: Request, body: F41CreateRequest) -> Any:
        return await _create(request, body)

    @router.post("/api/v2/rj_metabase/declarative-semantic-metrics-layer")
    async def create_alias(request: Request, body: F41CreateRequest) -> Any:
        return await _create(request, body)

    @router.get("/api/v2/rj_metabase/semantic-metrics-v2")
    async def list_primary(request: Request) -> Any:
        return await _list(request)

    @router.get("/api/v2/rj_metabase/declarative-semantic-metrics-layer")
    async def list_alias(request: Request) -> Any:
        return await _list(request)

    @router.delete("/api/v2/rj_metabase/semantic-metrics-v2/{rec_id}")
    async def delete_item(request: Request, rec_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT id FROM rj_metabase_semantic_metrics_f41 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (rec_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": rec_id}
                )
            conn.execute(
                "UPDATE rj_metabase_semantic_metrics_f41 SET status = 'DELETED', deleted_at = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
                (now, now, rec_id, principal.tenant_id),
            )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, rec_id)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "deleted": True,
                "id": rec_id,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.get("/api/v2/rj_metabase/semantic-metrics-v2/{rec_id}/stream")
    async def stream_item(request: Request, rec_id: str) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT id FROM rj_metabase_semantic_metrics_f41 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (rec_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": rec_id}
            )
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, rec_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
