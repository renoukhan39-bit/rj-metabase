"""Feature 78 (R37-F78) — P6 StrataIQ Unified BI Spine Blueprint (4-layer production implementation)."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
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

FEATURE_ID = "R37-F78"
EVENT_TYPE = "com.strataiq.r37.p6_strataiq_unified_bi_spine_blueprint.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/p6-strataiq-unified-bi-spine-blueprint"

P6Module = Literal["R07", "R16", "R22", "R24", "R38", "R42"]


class SpineCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    spine_slug: str = Field(..., min_length=3, max_length=96)
    connected_modules: list[P6Module] = Field(
        default_factory=lambda: ["R07", "R16", "R22", "R24", "R38", "R42"],
        min_length=1,
        max_length=6,
    )
    duckdb_fallback_enabled: bool = True
    allowed_roles: list[str] = Field(default_factory=lambda: ["admin", "analyst"])
    stream: bool = False


class SpineUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "DEGRADED", "ARCHIVED"] | None = None
    duckdb_fallback_enabled: bool | None = None


class DispatchSpineEventRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    event_topic: str = Field(..., pattern=r"^r37\.[a-z0-9_.-]+$")
    target_module: P6Module
    upstream_unavailable: bool = False
    payload_summary: str = Field(..., min_length=3, max_length=512)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "spine_slug": row["spine_slug"],
        "connected_modules": payload.get("connected_modules", []),
        "allowed_roles": payload.get("allowed_roles", []),
        "duckdb_fallback_enabled": bool(row["duckdb_fallback_enabled"]),
        "events_dispatched": int(row["events_dispatched"]),
        "spine_sha256": row["spine_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f78_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F78 P6 StrataIQ Unified BI Spine Blueprint"])

    async def _create_spine(request: Request, body: SpineCreateRequest) -> Any:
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
            "spine_slug": body.spine_slug,
            "connected_modules": sorted(set(body.connected_modules)),
            "duckdb_fallback_enabled": body.duckdb_fallback_enabled,
            "allowed_roles": list(body.allowed_roles),
        }
        payload_json = canonical_json(payload)
        spine_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_strataiq_spines_f78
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

            rec_id = f"f78-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_strataiq_spines_f78 (
                    id, tenant_id, idempotency_key, status,
                    spine_slug, duckdb_fallback_enabled, events_dispatched,
                    spine_sha256, payload_json, audit_checksum, schema_version,
                    version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, 0, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.spine_slug,
                    1 if body.duckdb_fallback_enabled else 0,
                    spine_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_strataiq_spines_f78 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "strataiq_spine.create",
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
                    "strataiq_spine.created",
                    {"connected_modules": payload["connected_modules"]},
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

    async def _list_spines(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_strataiq_spines_f78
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

    @router.post("/api/v2/rj_metabase/strataiq-spines")
    async def create_spine(request: Request, body: SpineCreateRequest) -> Any:
        return await _create_spine(request, body)

    @router.post("/api/v2/rj_metabase/p6-strataiq-unified-bi-spine-blueprint")
    async def create_spine_alias(request: Request, body: SpineCreateRequest) -> Any:
        return await _create_spine(request, body)

    @router.get("/api/v2/rj_metabase/strataiq-spines")
    async def list_spines(request: Request) -> Any:
        return await _list_spines(request)

    @router.get("/api/v2/rj_metabase/p6-strataiq-unified-bi-spine-blueprint")
    async def list_spines_alias(request: Request) -> Any:
        return await _list_spines(request)

    @router.get("/api/v2/rj_metabase/strataiq-spines/{spine_id}")
    async def get_spine(request: Request, spine_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_strataiq_spines_f78
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (spine_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": spine_id}
            )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(row),
            },
        )

    @router.patch("/api/v2/rj_metabase/strataiq-spines/{spine_id}")
    async def update_spine(
        request: Request, spine_id: str, body: SpineUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_strataiq_spines_f78
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (spine_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": spine_id},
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
            new_fallback = (
                (1 if body.duckdb_fallback_enabled else 0)
                if body.duckdb_fallback_enabled is not None
                else int(row["duckdb_fallback_enabled"])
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
                UPDATE rj_metabase_strataiq_spines_f78
                SET status = ?, duckdb_fallback_enabled = ?, audit_checksum = ?,
                    version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    new_fallback,
                    new_checksum,
                    new_version,
                    now,
                    spine_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_strataiq_spines_f78 WHERE id = ?",
                (spine_id,),
            ).fetchone()
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(updated),
            },
        )

    @router.post("/api/v2/rj_metabase/strataiq-spines/{spine_id}/dispatch-spine-event")
    async def dispatch_spine_event(
        request: Request, spine_id: str, body: DispatchSpineEventRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_strataiq_spines_f78
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (spine_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": spine_id},
                )
            payload = json.loads(row["payload_json"])
            allowed_roles = set(payload.get("allowed_roles", []))
            principal_roles = set(principal.roles)
            if "admin" not in principal_roles and not (principal_roles & allowed_roles):
                return no_store_json(
                    403,
                    {
                        "error": "P6_SPINE_RBAC_FORBIDDEN",
                        "feature_id": FEATURE_ID,
                    },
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

            connected = set(payload.get("connected_modules", []))
            if body.target_module not in connected:
                return no_store_json(
                    400,
                    {
                        "error": "SPINE_MODULE_NOT_CONNECTED",
                        "feature_id": FEATURE_ID,
                        "target_module": body.target_module,
                    },
                )

            duckdb_cache_mode = bool(
                body.upstream_unavailable and bool(row["duckdb_fallback_enabled"])
            )
            delivery_mode = (
                "duckdb_local_cache_mode"
                if duckdb_cache_mode
                else "live_p6_cloudevents_mesh"
            )
            if body.upstream_unavailable and not duckdb_cache_mode:
                return no_store_json(
                    503,
                    {
                        "error": "UPSTREAM_UNAVAILABLE_NO_FALLBACK",
                        "feature_id": FEATURE_ID,
                    },
                )

            event_id = f"ce-{uuid.uuid4().hex[:12]}"
            cloudevent_hmac = hmac.new(
                get_validated_signing_secret(),
                f"{principal.tenant_id}:{event_id}:{body.event_topic}:{body.target_module}".encode(),
                hashlib.sha256,
            ).hexdigest()

            new_count = int(row["events_dispatched"]) + 1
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
                UPDATE rj_metabase_strataiq_spines_f78
                SET events_dispatched = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_count,
                    new_checksum,
                    new_version,
                    now,
                    spine_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_strataiq_spines_f78 WHERE id = ?",
                (spine_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            spine_id,
            1,
            "strataiq_spine.dispatch_event",
            elapsed,
        )
        envelope = {
            "specversion": "1.0",
            "id": event_id,
            "type": body.event_topic,
            "source": EVENT_SOURCE,
            "target_module": body.target_module,
            "delivery_mode": delivery_mode,
            "duckdb_local_cache_mode": duckdb_cache_mode,
            "cloudevent_hmac_sha256": cloudevent_hmac,
        }
        record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            spine_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [("strataiq_spine.event_dispatched", envelope)],
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": elapsed,
                "cloudevent": envelope,
                "record": _row_to_record(updated),
            },
        )

    @router.delete("/api/v2/rj_metabase/strataiq-spines/{spine_id}")
    async def delete_spine(request: Request, spine_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_strataiq_spines_f78
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (spine_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": spine_id},
                )
            conn.execute(
                """
                UPDATE rj_metabase_strataiq_spines_f78
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (now, now, spine_id, principal.tenant_id),
            )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, spine_id)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "deleted": True,
                "id": spine_id,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.get("/api/v2/rj_metabase/strataiq-spines/{spine_id}/stream")
    async def stream_spine(request: Request, spine_id: str) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_strataiq_spines_f78
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (spine_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": spine_id}
            )
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, spine_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
