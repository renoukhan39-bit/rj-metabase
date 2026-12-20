"""Feature 21 (R37-F21) — Edge Caching, Streaming & Latency Optimization (4-layer production implementation)."""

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

FEATURE_ID = "R37-F21"
EVENT_TYPE = "com.strataiq.r37.edge_caching_streaming_latency_optimization.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/edge-caching-streaming-latency-optimization"


class EdgeCacheCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    cache_key: str = Field(..., min_length=2, max_length=128)
    edge_region: Literal["global", "us-east", "eu-west", "ap-south"] = "global"
    eviction_policy: Literal["lru", "lfu", "stale_while_revalidate"] = (
        "stale_while_revalidate"
    )
    baseline_p95_ms: float = Field(..., gt=0.0, le=60000.0)
    optimized_p95_ms: float = Field(..., gt=0.0, le=60000.0)
    ttl_seconds: int = Field(default=300, ge=5, le=86400)
    stream: bool = False


class EdgeCacheUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    ttl_seconds: int | None = Field(default=None, ge=5, le=86400)
    status: Literal["ACTIVE", "PURGED"] | None = None


class EdgeCacheCoalesceRequest(BaseModel):
    concurrent_requests: int = Field(default=10, ge=1, le=10000)


def _reduction_pct(baseline: float, optimized: float) -> float:
    return round(((baseline - optimized) / baseline) * 100.0, 2)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    reduction = float(row["latency_reduction_pct"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "cache_key": row["cache_key"],
        "singleflight_sha256": row["singleflight_sha256"],
        "baseline_p95_ms": float(row["baseline_p95_ms"]),
        "optimized_p95_ms": float(row["optimized_p95_ms"]),
        "latency_reduction_pct": reduction,
        "sla_met": reduction >= 40.0,
        "ttl_seconds": int(row["ttl_seconds"]),
        "edge_region": payload.get("edge_region", "global"),
        "eviction_policy": payload.get("eviction_policy", "stale_while_revalidate"),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f21_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F21 Edge Caching & Latency"])

    async def _create_cache_entry(
        request: Request, body: EdgeCacheCreateRequest
    ) -> Any:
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

        reduction = _reduction_pct(body.baseline_p95_ms, body.optimized_p95_ms)
        singleflight_sha = sha256_hex(
            f"{principal.tenant_id}:{body.edge_region}:{body.cache_key}"
        )
        payload = {
            "cache_key": body.cache_key,
            "edge_region": body.edge_region,
            "eviction_policy": body.eviction_policy,
            "baseline_p95_ms": body.baseline_p95_ms,
            "optimized_p95_ms": body.optimized_p95_ms,
            "ttl_seconds": body.ttl_seconds,
        }
        payload_json = canonical_json(payload)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_perf_benchmark_runs_f21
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

            rec_id = f"f21-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_perf_benchmark_runs_f21 (
                    id, tenant_id, idempotency_key, status,
                    cache_key, singleflight_sha256,
                    baseline_p95_ms, optimized_p95_ms, latency_reduction_pct, ttl_seconds,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.cache_key,
                    singleflight_sha,
                    body.baseline_p95_ms,
                    body.optimized_p95_ms,
                    reduction,
                    body.ttl_seconds,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_perf_benchmark_runs_f21 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "edge_cache.benchmark",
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
                    "singleflight.registered",
                    {"cache_key": body.cache_key, "sha256": singleflight_sha},
                ),
                (
                    "latency.evaluated",
                    {"reduction_pct": reduction, "sla_met": reduction >= 40.0},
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

    async def _list_cache_entries(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_perf_benchmark_runs_f21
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

    @router.post("/api/v2/rj_metabase/edge-cache")
    async def create_edge_cache(request: Request, body: EdgeCacheCreateRequest) -> Any:
        return await _create_cache_entry(request, body)

    @router.post("/api/v2/rj_metabase/edge-caching-streaming-latency-optimization")
    async def create_edge_cache_alias(
        request: Request, body: EdgeCacheCreateRequest
    ) -> Any:
        return await _create_cache_entry(request, body)

    @router.get("/api/v2/rj_metabase/edge-cache")
    async def list_edge_cache(request: Request) -> Any:
        return await _list_cache_entries(request)

    @router.get("/api/v2/rj_metabase/edge-caching-streaming-latency-optimization")
    async def list_edge_cache_alias(request: Request) -> Any:
        return await _list_cache_entries(request)

    @router.get("/api/v2/rj_metabase/edge-cache/{record_id}")
    async def get_edge_cache(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_perf_benchmark_runs_f21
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

    @router.patch("/api/v2/rj_metabase/edge-cache/{record_id}")
    async def update_edge_cache(
        record_id: str, request: Request, body: EdgeCacheUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_perf_benchmark_runs_f21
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
            new_ttl = (
                body.ttl_seconds
                if body.ttl_seconds is not None
                else int(row["ttl_seconds"])
            )
            payload["ttl_seconds"] = new_ttl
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
                UPDATE rj_metabase_perf_benchmark_runs_f21
                SET status = ?, ttl_seconds = ?, payload_json = ?,
                    audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_ttl,
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_perf_benchmark_runs_f21 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/edge-cache/{record_id}/coalesce")
    async def coalesce_requests(
        record_id: str, request: Request, body: EdgeCacheCoalesceRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_perf_benchmark_runs_f21
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        coalesced = max(0, body.concurrent_requests - 1)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "singleflight_sha256": row["singleflight_sha256"],
                "origin_fetches": 1,
                "coalesced_requests": coalesced,
                "sla_met": float(row["latency_reduction_pct"]) >= 40.0,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.delete("/api/v2/rj_metabase/edge-cache/{record_id}")
    async def delete_edge_cache(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_perf_benchmark_runs_f21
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

    @router.get("/api/v2/rj_metabase/edge-cache/{record_id}/stream")
    async def stream_edge_cache(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_perf_benchmark_runs_f21
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
