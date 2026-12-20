"""Feature 62 (R37-F62) — Live Streaming Kafka/Redpanda Tile (4-layer implementation)."""

from __future__ import annotations

import time
import uuid
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
    encrypt_aes_gcm,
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

FEATURE_ID = "R37-F62"
EVENT_TYPE = "com.strataiq.r37.live_streaming_kafka_redpanda_tile.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/live-streaming-kafka-redpanda-tile"


class StreamingTileCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    tile_slug: str = Field(..., min_length=3, max_length=96)
    broker_type: Literal["kafka", "redpanda"] = "redpanda"
    topic_name: str = Field(..., min_length=2, max_length=128)
    window_seconds: int = Field(default=5, ge=1, le=300)
    raf_batch_ms: int = Field(default=1000, ge=100, le=5000)
    sasl_password: str | None = Field(default=None, min_length=12, max_length=256)
    stream: bool = False


class StreamingTileUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "ARCHIVED"] | None = None


class StreamEventItem(BaseModel):
    value: float


class PushWindowRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    events: list[StreamEventItem] = Field(..., min_length=1, max_length=1000)


def _row_to_record(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "tile_slug": row["tile_slug"],
        "broker_type": row["broker_type"],
        "topic_name": row["topic_name"],
        "window_seconds": int(row["window_seconds"]),
        "raf_batch_ms": int(row["raf_batch_ms"]),
        "windows_processed": int(row["windows_processed"]),
        "sasl_secret_sealed": bool(row["sealed_sasl_secret_ct"]),
        "tile_sha256": row["tile_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f62_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F62 Live Streaming Kafka/Redpanda Tile"])

    async def _create_tile(request: Request, body: StreamingTileCreateRequest) -> Any:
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
            body.model_dump(exclude={"sasl_password"}),
        )
        if blocked is not None:
            return blocked

        payload = {
            "tile_slug": body.tile_slug,
            "broker_type": body.broker_type,
            "topic_name": body.topic_name,
            "window_seconds": body.window_seconds,
            "raf_batch_ms": body.raf_batch_ms,
        }
        payload_json = canonical_json(payload)
        secret = get_validated_signing_secret()
        sealed_sec = (
            encrypt_aes_gcm(secret, body.sasl_password) if body.sasl_password else ""
        )
        tile_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_streaming_tiles_f62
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

            rec_id = f"f62-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_streaming_tiles_f62 (
                    id, tenant_id, idempotency_key, status,
                    tile_slug, broker_type, topic_name, window_seconds,
                    raf_batch_ms, windows_processed, sealed_sasl_secret_ct,
                    tile_sha256, payload_json, audit_checksum,
                    schema_version, version, deleted_at, created_at, updated_at
                ) VALUES (
                    ?, ?, ?, 'ACTIVE',
                    ?, ?, ?, ?,
                    ?, 0, ?,
                    ?, ?, ?,
                    ?, 1, NULL, ?, ?
                )
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.tile_slug,
                    body.broker_type,
                    body.topic_name,
                    body.window_seconds,
                    body.raf_batch_ms,
                    sealed_sec,
                    tile_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_streaming_tiles_f62 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "streaming_tile.create",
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
                    "streaming_tile.created",
                    {
                        "tile_slug": body.tile_slug,
                        "broker_type": body.broker_type,
                        "topic_name": body.topic_name,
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

    async def _list_tiles(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_streaming_tiles_f62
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

    @router.post("/api/v2/rj_metabase/streaming-tiles")
    async def create_tile(request: Request, body: StreamingTileCreateRequest) -> Any:
        return await _create_tile(request, body)

    @router.post("/api/v2/rj_metabase/live-streaming-kafka-redpanda-tile")
    async def create_tile_alias(
        request: Request, body: StreamingTileCreateRequest
    ) -> Any:
        return await _create_tile(request, body)

    @router.get("/api/v2/rj_metabase/streaming-tiles")
    async def list_tiles(request: Request) -> Any:
        return await _list_tiles(request)

    @router.get("/api/v2/rj_metabase/live-streaming-kafka-redpanda-tile")
    async def list_tiles_alias(request: Request) -> Any:
        return await _list_tiles(request)

    @router.get("/api/v2/rj_metabase/streaming-tiles/{record_id}")
    async def get_tile(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_streaming_tiles_f62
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

    @router.patch("/api/v2/rj_metabase/streaming-tiles/{record_id}")
    async def update_tile(
        record_id: str, request: Request, body: StreamingTileUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_streaming_tiles_f62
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
                UPDATE rj_metabase_streaming_tiles_f62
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
                "SELECT * FROM rj_metabase_streaming_tiles_f62 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/streaming-tiles/{record_id}/push-window")
    async def push_window(
        record_id: str, request: Request, body: PushWindowRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        values = [item.value for item in body.events]
        count = len(values)
        total = sum(values)
        window_aggregates = {
            "count": count,
            "sum": round(total, 6),
            "avg": round(total / count, 6),
            "min": round(min(values), 6),
            "max": round(max(values), 6),
        }
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_streaming_tiles_f62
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
            new_windows = int(row["windows_processed"]) + 1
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
                UPDATE rj_metabase_streaming_tiles_f62
                SET windows_processed = ?, audit_checksum = ?,
                    version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_windows,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_streaming_tiles_f62 WHERE id = ?",
                (record_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            record_id,
            count,
            "streaming_tile.push_window",
            elapsed,
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "window_aggregates": window_aggregates,
                "tenant_isolated_stream": True,
                "event_to_chart_sla_met": elapsed < 2000.0,
                "record": _row_to_record(updated),
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/streaming-tiles/{record_id}")
    async def delete_tile(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_streaming_tiles_f62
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

    @router.get("/api/v2/rj_metabase/streaming-tiles/{record_id}/stream")
    async def stream_tile(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_streaming_tiles_f62
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
