"""Feature 36 (R37-F36) — Active-Active Multi-Region Geo-Replication (4-layer production implementation)."""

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
from pydantic import BaseModel, Field, model_validator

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

FEATURE_ID = "R37-F36"
EVENT_TYPE = "com.strataiq.r37.active_active_multi_region_geo_replication.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/active-active-multi-region-geo-replication"

RegionCode = Literal["us-east-1", "eu-central-1", "ap-south-1", "ap-northeast-1"]


class MultiRegionCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    home_region: RegionCode = "us-east-1"
    replica_regions: list[RegionCode] = Field(..., min_length=1, max_length=3)
    rpo_seconds: int = Field(default=5, ge=0, le=300)
    failover_policy: Literal["active_active", "warm_standby"] = "active_active"
    stream: bool = False

    @model_validator(mode="after")
    def _validate_regions(self) -> MultiRegionCreateRequest:
        uniq = sorted(set(self.replica_regions))
        if self.home_region in uniq:
            raise ValueError("replica_regions must not contain home_region")
        self.replica_regions = uniq
        return self


class MultiRegionUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "DRAINING", "FAILED_OVER"] | None = None


class RouteRegionRequest(BaseModel):
    client_region: RegionCode


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "home_region": row["home_region"],
        "replica_regions": payload.get("replica_regions", []),
        "replica_count": int(row["replica_count"]),
        "rpo_seconds": int(row["rpo_seconds"]),
        "failover_policy": row["failover_policy"],
        "routing_sha256": row["routing_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f36_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F36 Multi-Region Geo-Replication"])

    async def _create_shard(request: Request, body: MultiRegionCreateRequest) -> Any:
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
            "home_region": body.home_region,
            "replica_regions": body.replica_regions,
            "rpo_seconds": body.rpo_seconds,
            "failover_policy": body.failover_policy,
        }
        payload_json = canonical_json(payload)
        routing_sha = sha256_hex(payload_json)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_regional_shard_directory_f36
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

            rec_id = f"f36-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_regional_shard_directory_f36 (
                    id, tenant_id, idempotency_key, status,
                    home_region, replica_count, rpo_seconds, failover_policy,
                    routing_sha256, payload_json, audit_checksum,
                    schema_version, version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.home_region,
                    len(body.replica_regions),
                    body.rpo_seconds,
                    body.failover_policy,
                    routing_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_regional_shard_directory_f36 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            len(body.replica_regions),
            "multiregion.register",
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
                    "geodns.published",
                    {"home": body.home_region, "ttfb_sla_met": elapsed < 80.0},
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

    async def _list_shards(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_regional_shard_directory_f36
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

    @router.post("/api/v2/rj_metabase/multi-region")
    async def create_shard(request: Request, body: MultiRegionCreateRequest) -> Any:
        return await _create_shard(request, body)

    @router.post("/api/v2/rj_metabase/active-active-multi-region-geo-replication")
    async def create_shard_alias(
        request: Request, body: MultiRegionCreateRequest
    ) -> Any:
        return await _create_shard(request, body)

    @router.get("/api/v2/rj_metabase/multi-region")
    async def list_shards(request: Request) -> Any:
        return await _list_shards(request)

    @router.get("/api/v2/rj_metabase/active-active-multi-region-geo-replication")
    async def list_shards_alias(request: Request) -> Any:
        return await _list_shards(request)

    @router.get("/api/v2/rj_metabase/multi-region/{record_id}")
    async def get_shard(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_regional_shard_directory_f36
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

    @router.patch("/api/v2/rj_metabase/multi-region/{record_id}")
    async def update_shard(
        record_id: str, request: Request, body: MultiRegionUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_regional_shard_directory_f36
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
                UPDATE rj_metabase_regional_shard_directory_f36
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
                "SELECT * FROM rj_metabase_regional_shard_directory_f36 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/multi-region/{record_id}/route-region")
    async def route_region(
        record_id: str, request: Request, body: RouteRegionRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_regional_shard_directory_f36
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        payload = json.loads(row["payload_json"])
        replicas = payload.get("replica_regions", [])
        if body.client_region == row["home_region"]:
            routed = row["home_region"]
            mode = "home_primary"
        elif body.client_region in replicas:
            routed = body.client_region
            mode = "local_replica"
        else:
            routed = row["home_region"]
            mode = "fallback_home"
        elapsed = measure_ms(t0)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "routed_region": routed,
                "routing_mode": mode,
                "ttfb_sla_met": elapsed < 80.0,
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/multi-region/{record_id}")
    async def delete_shard(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_regional_shard_directory_f36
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

    @router.get("/api/v2/rj_metabase/multi-region/{record_id}/stream")
    async def stream_shard(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_regional_shard_directory_f36
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
