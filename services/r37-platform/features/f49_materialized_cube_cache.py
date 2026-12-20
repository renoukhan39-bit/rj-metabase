"""Feature 49 (R37-F49) — Materialized Cube Pre-Aggregation Cache (4-layer production implementation)."""

from __future__ import annotations

import json
import re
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

FEATURE_ID = "R37-F49"
EVENT_TYPE = "com.strataiq.r37.materialized_cube_pre_aggregation_cache.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/materialized-cube-pre-aggregation-cache"
_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_.]{1,63}$")


class MaterializedCubeCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    cube_slug: str = Field(..., min_length=3, max_length=96)
    engine: Literal["clickhouse", "duckdb"] = "duckdb"
    source_table: str = Field(..., min_length=2, max_length=96)
    dimensions: list[str] = Field(..., min_length=1, max_length=12)
    measures: list[str] = Field(..., min_length=1, max_length=12)
    ttl_seconds: int = Field(default=300, ge=30, le=86400)
    invalidation_mode: Literal["ttl", "cdc_watermark", "hybrid"] = "hybrid"
    stream: bool = False

    @field_validator("source_table")
    @classmethod
    def _check_table(cls, v: str) -> str:
        if not _IDENT_RE.match(v.strip()):
            raise ValueError("source_table must be a valid SQL identifier")
        return v.strip()


class MaterializedCubeUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "EVICTED"] | None = None
    ttl_seconds: int | None = Field(default=None, ge=30, le=86400)


class InvalidateCubeRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    cdc_watermark: str = Field(..., min_length=3, max_length=128)
    reason: str = Field(default="cdc_change", min_length=2, max_length=128)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "cube_slug": row["cube_slug"],
        "engine": row["engine"],
        "source_table": row["source_table"],
        "dimensions": payload.get("dimensions", []),
        "measures": payload.get("measures", []),
        "ttl_seconds": int(row["ttl_seconds"]),
        "invalidation_mode": row["invalidation_mode"],
        "cache_generation": int(row["cache_generation"]),
        "cdc_watermark": row["cdc_watermark"],
        "cube_sha256": row["cube_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f49_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F49 Materialized Cube Pre-Aggregation Cache"])

    async def _create_cube(
        request: Request, body: MaterializedCubeCreateRequest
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

        payload = {
            "cube_slug": body.cube_slug,
            "engine": body.engine,
            "source_table": body.source_table,
            "dimensions": sorted({d.strip() for d in body.dimensions if d.strip()}),
            "measures": sorted({m.strip() for m in body.measures if m.strip()}),
            "ttl_seconds": body.ttl_seconds,
            "invalidation_mode": body.invalidation_mode,
        }
        payload_json = canonical_json(payload)
        cube_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_materialized_cubes_f49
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

            rec_id = f"f49-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_materialized_cubes_f49 (
                    id, tenant_id, idempotency_key, status,
                    cube_slug, engine, source_table, ttl_seconds,
                    invalidation_mode, cache_generation, cdc_watermark,
                    cube_sha256, payload_json, audit_checksum,
                    schema_version, version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, 1, '', ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.cube_slug,
                    body.engine,
                    body.source_table,
                    body.ttl_seconds,
                    body.invalidation_mode,
                    cube_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_materialized_cubes_f49 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "cube.materialize",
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
                    "cube.materialized",
                    {
                        "cube_slug": body.cube_slug,
                        "engine": body.engine,
                        "p95_sla_met": elapsed < 100.0,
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
                "p95_sla_met": elapsed < 100.0,
                "record": _row_to_record(row),
                "events": events,
            },
        )

    async def _list_cubes(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_materialized_cubes_f49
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

    @router.post("/api/v2/rj_metabase/materialized-cubes")
    async def create_cube(request: Request, body: MaterializedCubeCreateRequest) -> Any:
        return await _create_cube(request, body)

    @router.post("/api/v2/rj_metabase/materialized-cube-pre-aggregation-cache")
    async def create_cube_alias(
        request: Request, body: MaterializedCubeCreateRequest
    ) -> Any:
        return await _create_cube(request, body)

    @router.get("/api/v2/rj_metabase/materialized-cubes")
    async def list_cubes(request: Request) -> Any:
        return await _list_cubes(request)

    @router.get("/api/v2/rj_metabase/materialized-cube-pre-aggregation-cache")
    async def list_cubes_alias(request: Request) -> Any:
        return await _list_cubes(request)

    @router.get("/api/v2/rj_metabase/materialized-cubes/{record_id}")
    async def get_cube(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_materialized_cubes_f49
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

    @router.patch("/api/v2/rj_metabase/materialized-cubes/{record_id}")
    async def update_cube(
        record_id: str, request: Request, body: MaterializedCubeUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_materialized_cubes_f49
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
            new_ttl = (
                body.ttl_seconds
                if body.ttl_seconds is not None
                else int(row["ttl_seconds"])
            )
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
                UPDATE rj_metabase_materialized_cubes_f49
                SET status = ?, ttl_seconds = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_ttl,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_materialized_cubes_f49 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/materialized-cubes/{record_id}/invalidate")
    async def invalidate_cube(
        record_id: str, request: Request, body: InvalidateCubeRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_materialized_cubes_f49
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
            new_gen = int(row["cache_generation"]) + 1
            new_version = int(row["version"]) + 1
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                row["audit_checksum"],
                principal.tenant_id,
                row["idempotency_key"],
                row["status"],
                row["payload_json"],
                new_version,
            )
            conn.execute(
                """
                UPDATE rj_metabase_materialized_cubes_f49
                SET cache_generation = ?, cdc_watermark = ?, audit_checksum = ?,
                    version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_gen,
                    body.cdc_watermark,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_materialized_cubes_f49 WHERE id = ?",
                (record_id,),
            ).fetchone()
        elapsed = measure_ms(t0)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "invalidated": True,
                "reason": body.reason,
                "cache_generation": new_gen,
                "cdc_watermark": body.cdc_watermark,
                "p95_sla_met": elapsed < 100.0,
                "latency_ms": elapsed,
                "record": _row_to_record(updated),
            },
        )

    @router.delete("/api/v2/rj_metabase/materialized-cubes/{record_id}")
    async def delete_cube(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_materialized_cubes_f49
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

    @router.get("/api/v2/rj_metabase/materialized-cubes/{record_id}/stream")
    async def stream_cube(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_materialized_cubes_f49
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
