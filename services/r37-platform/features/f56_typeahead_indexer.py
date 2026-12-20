"""Feature 56 (R37-F56) — Sub-Second Typeahead Filter Indexer."""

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

FEATURE_ID = "R37-F56"
EVENT_TYPE = "com.strataiq.r37.sub_second_typeahead_filter_indexer.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/sub-second-typeahead-filter-indexer"

_IDENTIFIER_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_.]{0,63}$")


class TypeaheadIndexCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    index_slug: str = Field(..., min_length=3, max_length=96)
    target_table: str = Field(..., min_length=2, max_length=96)
    column_name: str = Field(..., min_length=1, max_length=64)
    cache_backend: Literal["clickhouse_dict", "redis_trie"] = "clickhouse_dict"
    sync_interval_minutes: int = Field(default=60, ge=5, le=1440)
    values: list[str] = Field(..., min_length=1, max_length=500)
    stream: bool = False

    @field_validator("target_table", "column_name")
    @classmethod
    def _validate_identifier(cls, value: str) -> str:
        if not _IDENTIFIER_RE.match(value):
            raise ValueError("must match ^[a-zA-Z_][a-zA-Z0-9_.]{0,63}$")
        return value


class TypeaheadIndexUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "ARCHIVED"] | None = None


class AutocompleteRequest(BaseModel):
    prefix: str = Field(default="", max_length=96)
    limit: int = Field(default=10, ge=1, le=50)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "index_slug": row["index_slug"],
        "target_table": row["target_table"],
        "column_name": row["column_name"],
        "cache_backend": row["cache_backend"],
        "sync_interval_minutes": int(row["sync_interval_minutes"]),
        "value_count": int(row["value_count"]),
        "values": payload.get("values", []),
        "index_sha256": row["index_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f56_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F56 Sub-Second Typeahead Filter Indexer"])

    async def _create_index(request: Request, body: TypeaheadIndexCreateRequest) -> Any:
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

        unique_values = sorted(set(body.values))
        payload = {
            "index_slug": body.index_slug,
            "target_table": body.target_table,
            "column_name": body.column_name,
            "cache_backend": body.cache_backend,
            "sync_interval_minutes": body.sync_interval_minutes,
            "values": unique_values,
        }
        payload_json = canonical_json(payload)
        index_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_typeahead_indexes_f56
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

            rec_id = f"f56-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_typeahead_indexes_f56 (
                    id, tenant_id, idempotency_key, status,
                    index_slug, target_table, column_name, cache_backend,
                    sync_interval_minutes, value_count, index_sha256,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.index_slug,
                    body.target_table,
                    body.column_name,
                    body.cache_backend,
                    body.sync_interval_minutes,
                    len(unique_values),
                    index_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_typeahead_indexes_f56 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            len(unique_values),
            "typeahead.index_values",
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
                    "typeahead.indexed",
                    {
                        "value_count": len(unique_values),
                        "cache_backend": body.cache_backend,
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

    async def _list_indexes(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_typeahead_indexes_f56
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

    @router.post("/api/v2/rj_metabase/typeahead-indexes")
    async def create_index(request: Request, body: TypeaheadIndexCreateRequest) -> Any:
        return await _create_index(request, body)

    @router.post("/api/v2/rj_metabase/sub-second-typeahead-filter-indexer")
    async def create_index_alias(
        request: Request, body: TypeaheadIndexCreateRequest
    ) -> Any:
        return await _create_index(request, body)

    @router.get("/api/v2/rj_metabase/typeahead-indexes")
    async def list_indexes(request: Request) -> Any:
        return await _list_indexes(request)

    @router.get("/api/v2/rj_metabase/sub-second-typeahead-filter-indexer")
    async def list_indexes_alias(request: Request) -> Any:
        return await _list_indexes(request)

    @router.get("/api/v2/rj_metabase/typeahead-indexes/{record_id}")
    async def get_index(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_typeahead_indexes_f56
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

    @router.patch("/api/v2/rj_metabase/typeahead-indexes/{record_id}")
    async def update_index(
        record_id: str, request: Request, body: TypeaheadIndexUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_typeahead_indexes_f56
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
                UPDATE rj_metabase_typeahead_indexes_f56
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
                "SELECT * FROM rj_metabase_typeahead_indexes_f56 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/typeahead-indexes/{record_id}/autocomplete")
    async def autocomplete(
        record_id: str, request: Request, body: AutocompleteRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_typeahead_indexes_f56
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        payload = json.loads(row["payload_json"])
        prefix = body.prefix.lower()
        all_matches = [
            value
            for value in payload.get("values", [])
            if value.lower().startswith(prefix)
        ]
        elapsed = measure_ms(t0)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "prefix": body.prefix,
                "matches": all_matches[: body.limit],
                "total_matches": len(all_matches),
                "autocomplete_sla_met": elapsed < 50.0,
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/typeahead-indexes/{record_id}")
    async def delete_index(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_typeahead_indexes_f56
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

    @router.get("/api/v2/rj_metabase/typeahead-indexes/{record_id}/stream")
    async def stream_index(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_typeahead_indexes_f56
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
