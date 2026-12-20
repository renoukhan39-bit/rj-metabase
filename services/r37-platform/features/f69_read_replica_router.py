"""Feature 69 (R37-F69) — Multi-Region Read-Replica Query Router (4-layer production implementation)."""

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

FEATURE_ID = "R37-F69"
EVENT_TYPE = "com.strataiq.r37.multi_region_read_replica_query_router.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/multi-region-read-replica-query-router"

RegionCode = Literal["eu-central", "ap-south", "us-east", "us-west", "ap-southeast"]


class ReplicaEndpoint(BaseModel):
    replica_id: str = Field(..., min_length=2, max_length=64)
    region: RegionCode
    pool_protocol: Literal["arrow_flight", "jdbc_pg", "clickhouse_http"] = (
        "arrow_flight"
    )
    is_primary: bool = False


class ReplicaRouterCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    router_slug: str = Field(..., min_length=3, max_length=96)
    pinned_region: RegionCode = "eu-central"
    residency_regime: Literal["GDPR", "DPDP", "US_SOC2", "GLOBAL"] = "GDPR"
    max_lag_ms: int = Field(default=500, ge=10, le=60000)
    replicas: list[ReplicaEndpoint] = Field(..., min_length=1, max_length=16)
    stream: bool = False


class ReplicaRouterUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "ARCHIVED"] | None = None
    max_lag_ms: int | None = Field(default=None, ge=10, le=60000)


class RouteQueryRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    viewer_region: RegionCode
    replica_lag_ms: int = Field(default=50, ge=0, le=600_000)
    read_your_writes: bool = False
    query_fingerprint: str = Field(..., min_length=3, max_length=128)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "router_slug": row["router_slug"],
        "pinned_region": row["pinned_region"],
        "residency_regime": row["residency_regime"],
        "max_lag_ms": int(row["max_lag_ms"]),
        "replicas": payload.get("replicas", []),
        "routed_queries_count": int(row["routed_queries_count"]),
        "router_sha256": row["router_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f69_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F69 Multi-Region Read-Replica Query Router"])

    async def _create_router(request: Request, body: ReplicaRouterCreateRequest) -> Any:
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

        payload = {
            "router_slug": body.router_slug,
            "pinned_region": body.pinned_region,
            "residency_regime": body.residency_regime,
            "max_lag_ms": body.max_lag_ms,
            "replicas": [r.model_dump() for r in body.replicas],
        }
        payload_json = canonical_json(payload)
        router_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_replica_routers_f69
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

            rec_id = f"f69-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_replica_routers_f69 (
                    id, tenant_id, idempotency_key, status,
                    router_slug, pinned_region, residency_regime, max_lag_ms,
                    routed_queries_count, router_sha256, payload_json,
                    audit_checksum, schema_version, version, deleted_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, 0, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.router_slug,
                    body.pinned_region,
                    body.residency_regime,
                    body.max_lag_ms,
                    router_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_replica_routers_f69 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "replica_router.create",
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
                    "replica_router.created",
                    {
                        "pinned_region": body.pinned_region,
                        "residency_regime": body.residency_regime,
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

    async def _list_routers(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_replica_routers_f69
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

    @router.post("/api/v2/rj_metabase/replica-routers")
    async def create_router(request: Request, body: ReplicaRouterCreateRequest) -> Any:
        return await _create_router(request, body)

    @router.post("/api/v2/rj_metabase/multi-region-read-replica-query-router")
    async def create_router_alias(
        request: Request, body: ReplicaRouterCreateRequest
    ) -> Any:
        return await _create_router(request, body)

    @router.get("/api/v2/rj_metabase/replica-routers")
    async def list_routers(request: Request) -> Any:
        return await _list_routers(request)

    @router.get("/api/v2/rj_metabase/multi-region-read-replica-query-router")
    async def list_routers_alias(request: Request) -> Any:
        return await _list_routers(request)

    @router.get("/api/v2/rj_metabase/replica-routers/{router_id}")
    async def get_router(request: Request, router_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_replica_routers_f69
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (router_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": router_id}
            )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(row),
            },
        )

    @router.patch("/api/v2/rj_metabase/replica-routers/{router_id}")
    async def update_router(
        request: Request, router_id: str, body: ReplicaRouterUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_replica_routers_f69
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (router_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": router_id},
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
            new_lag = (
                body.max_lag_ms
                if body.max_lag_ms is not None
                else int(row["max_lag_ms"])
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
                UPDATE rj_metabase_replica_routers_f69
                SET status = ?, max_lag_ms = ?, audit_checksum = ?,
                    version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    new_lag,
                    new_checksum,
                    new_version,
                    now,
                    router_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_replica_routers_f69 WHERE id = ?",
                (router_id,),
            ).fetchone()
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(updated),
            },
        )

    @router.post("/api/v2/rj_metabase/replica-routers/{router_id}/route-query")
    async def route_query(
        request: Request, router_id: str, body: RouteQueryRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_replica_routers_f69
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (router_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": router_id},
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

            regime = row["residency_regime"]
            pinned = row["pinned_region"]
            if regime in ("GDPR", "DPDP") and body.viewer_region != pinned:
                return no_store_json(
                    403,
                    {
                        "error": "RESIDENCY_PIN_VIOLATION",
                        "feature_id": FEATURE_ID,
                        "residency_regime": regime,
                        "pinned_region": pinned,
                        "viewer_region": body.viewer_region,
                    },
                )

            payload = json.loads(row["payload_json"])
            replicas: list[dict[str, Any]] = payload.get("replicas", [])
            max_lag = int(row["max_lag_ms"])
            fallback_to_primary = body.read_your_writes or body.replica_lag_ms > max_lag
            regional_candidates = (
                [r for r in replicas if r["region"] == body.viewer_region]
                or [r for r in replicas if r["region"] == pinned]
                or replicas
            )

            selected = None
            if fallback_to_primary:
                primaries = [r for r in regional_candidates if r.get("is_primary")]
                selected = primaries[0] if primaries else regional_candidates[0]
            else:
                non_primaries = [
                    r for r in regional_candidates if not r.get("is_primary")
                ]
                selected = non_primaries[0] if non_primaries else regional_candidates[0]

            new_count = int(row["routed_queries_count"]) + 1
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
                UPDATE rj_metabase_replica_routers_f69
                SET routed_queries_count = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_count,
                    new_checksum,
                    new_version,
                    now,
                    router_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_replica_routers_f69 WHERE id = ?",
                (router_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            router_id,
            1,
            "replica_router.route_query",
            elapsed,
        )
        decision = {
            "selected_replica_id": selected["replica_id"],
            "selected_region": selected["region"],
            "pool_protocol": selected["pool_protocol"],
            "read_your_writes_fallback": fallback_to_primary,
            "residency_enforced": regime in ("GDPR", "DPDP"),
        }
        record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            router_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [("replica_router.query_routed", decision)],
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": elapsed,
                "routing_decision": decision,
                "record": _row_to_record(updated),
            },
        )

    @router.delete("/api/v2/rj_metabase/replica-routers/{router_id}")
    async def delete_router(request: Request, router_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_replica_routers_f69
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (router_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": router_id},
                )
            conn.execute(
                """
                UPDATE rj_metabase_replica_routers_f69
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (now, now, router_id, principal.tenant_id),
            )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, router_id)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "deleted": True,
                "id": router_id,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.get("/api/v2/rj_metabase/replica-routers/{router_id}/stream")
    async def stream_router(request: Request, router_id: str) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_replica_routers_f69
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (router_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": router_id}
            )
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, router_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
