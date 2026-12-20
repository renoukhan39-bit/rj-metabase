"""Feature 60 (R37-F60) — Geospatial Choropleth & H3 Binning View."""

from __future__ import annotations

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

FEATURE_ID = "R37-F60"
EVENT_TYPE = "com.strataiq.r37.geospatial_choropleth_h3_binning_view.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/geospatial-choropleth-h3-binning-view"

_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_.]{0,63}$")


class H3GeospatialCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    layer_slug: str = Field(..., min_length=3, max_length=96)
    h3_resolution: int = Field(default=7, ge=0, le=15)
    min_k_anonymity: int = Field(default=5, ge=5, le=100)
    source_table: str = Field(..., min_length=2, max_length=96)
    metric_column: str = Field(..., min_length=1, max_length=64)
    stream: bool = False

    @field_validator("source_table", "metric_column")
    @classmethod
    def _validate_identifier(cls, value: str) -> str:
        if not _IDENT_RE.match(value):
            raise ValueError(f"Invalid SQL identifier: {value!r}")
        return value


class H3GeospatialUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "ARCHIVED"] | None = None


class GeoPoint(BaseModel):
    lat: float = Field(..., ge=-90.0, le=90.0)
    lon: float = Field(..., ge=-180.0, le=180.0)
    value: float = 1.0


class BinPointsRequest(BaseModel):
    points: list[GeoPoint] = Field(..., min_length=1, max_length=2000)


def _row_to_record(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "layer_slug": row["layer_slug"],
        "h3_resolution": int(row["h3_resolution"]),
        "min_k_anonymity": int(row["min_k_anonymity"]),
        "source_table": row["source_table"],
        "metric_column": row["metric_column"],
        "layer_sha256": row["layer_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f60_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F60 Geospatial Choropleth & H3 Binning View"])

    async def _create_layer(request: Request, body: H3GeospatialCreateRequest) -> Any:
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
            "layer_slug": body.layer_slug,
            "h3_resolution": body.h3_resolution,
            "min_k_anonymity": body.min_k_anonymity,
            "source_table": body.source_table,
            "metric_column": body.metric_column,
        }
        payload_json = canonical_json(payload)
        layer_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_h3_geospatial_f60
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

            rec_id = f"f60-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_h3_geospatial_f60 (
                    id, tenant_id, idempotency_key, status,
                    layer_slug, h3_resolution, min_k_anonymity,
                    source_table, metric_column, layer_sha256,
                    payload_json, audit_checksum, schema_version,
                    version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.layer_slug,
                    body.h3_resolution,
                    body.min_k_anonymity,
                    body.source_table,
                    body.metric_column,
                    layer_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_h3_geospatial_f60 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "h3_geospatial.create",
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
                    "h3_geospatial.created",
                    {
                        "layer_slug": body.layer_slug,
                        "h3_resolution": body.h3_resolution,
                        "min_k_anonymity": body.min_k_anonymity,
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
                "record": _row_to_record(row),
                "events": events,
            },
        )

    async def _list_layers(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_h3_geospatial_f60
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

    @router.post("/api/v2/rj_metabase/h3-geospatial")
    async def create_layer(request: Request, body: H3GeospatialCreateRequest) -> Any:
        return await _create_layer(request, body)

    @router.post("/api/v2/rj_metabase/geospatial-choropleth-h3-binning-view")
    async def create_layer_alias(
        request: Request, body: H3GeospatialCreateRequest
    ) -> Any:
        return await _create_layer(request, body)

    @router.get("/api/v2/rj_metabase/h3-geospatial")
    async def list_layers(request: Request) -> Any:
        return await _list_layers(request)

    @router.get("/api/v2/rj_metabase/geospatial-choropleth-h3-binning-view")
    async def list_layers_alias(request: Request) -> Any:
        return await _list_layers(request)

    @router.get("/api/v2/rj_metabase/h3-geospatial/{record_id}")
    async def get_layer(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_h3_geospatial_f60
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

    @router.patch("/api/v2/rj_metabase/h3-geospatial/{record_id}")
    async def update_layer(
        record_id: str, request: Request, body: H3GeospatialUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_h3_geospatial_f60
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
                UPDATE rj_metabase_h3_geospatial_f60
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
                "SELECT * FROM rj_metabase_h3_geospatial_f60 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/h3-geospatial/{record_id}/bin-points")
    async def bin_points(
        record_id: str, request: Request, body: BinPointsRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_h3_geospatial_f60
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})

        res = int(row["h3_resolution"])
        min_k = int(row["min_k_anonymity"])
        scale = max(1, 2 ** min(res, 10))
        buckets: dict[str, dict[str, Any]] = {}
        for pt in body.points:
            q_lat = round(pt.lat * scale)
            q_lon = round(pt.lon * scale)
            cell_id = f"h3_r{res}_{sha256_hex(f'{q_lat}:{q_lon}:{res}')[:10]}"
            entry = buckets.get(cell_id)
            if entry is None:
                buckets[cell_id] = {
                    "h3_cell": cell_id,
                    "count": 1,
                    "value_sum": float(pt.value),
                }
            else:
                entry["count"] += 1
                entry["value_sum"] += float(pt.value)

        hex_cells: list[dict[str, Any]] = []
        suppressed_cells = 0
        for entry in buckets.values():
            if entry["count"] < min_k:
                suppressed_cells += 1
            else:
                hex_cells.append(
                    {
                        "h3_cell": entry["h3_cell"],
                        "count": entry["count"],
                        "value_sum": round(entry["value_sum"], 4),
                    }
                )

        elapsed = measure_ms(t0)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "hex_cells": hex_cells,
                "suppressed_cells": suppressed_cells,
                "aggregated_privacy": True,
                "h3_sla_met": elapsed < 300.0,
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/h3-geospatial/{record_id}")
    async def delete_layer(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_h3_geospatial_f60
                SET status = 'DELETED', deleted_at = ?, updated_at = ?,
                    version = version + 1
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

    @router.get("/api/v2/rj_metabase/h3-geospatial/{record_id}/stream")
    async def stream_layer(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_h3_geospatial_f60
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
