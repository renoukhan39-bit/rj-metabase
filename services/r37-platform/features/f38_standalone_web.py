"""Feature 38 (R37-F38) — Standalone Web Application (4-layer production implementation)."""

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

FEATURE_ID = "R37-F38"
EVENT_TYPE = "com.strataiq.r37.standalone_web_application.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/standalone-web-application"

WebRoute = Literal[
    "/browse",
    "/question/new",
    "/dashboard/:id",
    "/semantic",
    "/embed-studio",
    "/admin",
]


class WebSessionCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    user_id: str = Field(..., min_length=2, max_length=96)
    active_route: WebRoute = "/browse"
    theme_token_set: Literal["light", "dark", "high_contrast_aa"] = "light"
    standalone_mode: bool = True
    prefs: dict[str, Any] = Field(default_factory=dict)
    stream: bool = False


class WebSessionUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    active_route: WebRoute | None = None
    theme_token_set: Literal["light", "dark", "high_contrast_aa"] | None = None
    status: Literal["ACTIVE", "SIGNED_OUT"] | None = None


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "user_id": row["user_id"],
        "active_route": row["active_route"],
        "theme_token_set": row["theme_token_set"],
        "standalone_mode": bool(row["standalone_mode"]),
        "prefs": payload.get("prefs", {}),
        "session_sha256": row["session_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f38_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F38 Standalone Web Application"])

    async def _create_session(request: Request, body: WebSessionCreateRequest) -> Any:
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
            "user_id": body.user_id,
            "active_route": body.active_route,
            "theme_token_set": body.theme_token_set,
            "standalone_mode": body.standalone_mode,
            "prefs": body.prefs,
        }
        payload_json = canonical_json(payload)
        session_sha = sha256_hex(payload_json)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_web_workspace_sessions_f38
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

            rec_id = f"f38-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_web_workspace_sessions_f38 (
                    id, tenant_id, idempotency_key, status,
                    user_id, active_route, theme_token_set, standalone_mode,
                    session_sha256, payload_json, audit_checksum,
                    schema_version, version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.user_id,
                    body.active_route,
                    body.theme_token_set,
                    1 if body.standalone_mode else 0,
                    session_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_web_workspace_sessions_f38 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "web.session_bootstrap",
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
                    "webshell.hydrated",
                    {
                        "route": body.active_route,
                        "standalone": body.standalone_mode,
                        "lcp_sla_met": elapsed < 1200.0,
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

    async def _list_sessions(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_web_workspace_sessions_f38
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

    @router.get("/api/v2/session/bootstrap")
    async def session_bootstrap(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_web_workspace_sessions_f38
                WHERE tenant_id = ? AND deleted_at IS NULL
                ORDER BY updated_at DESC, id DESC
                LIMIT 1
                """,
                (principal.tenant_id,),
            ).fetchone()
        elapsed = measure_ms(t0)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "tenant_id": principal.tenant_id,
                "actor_id": principal.actor_id,
                "standalone_l1_ready": True,
                "routes": [
                    "/browse",
                    "/question/new",
                    "/dashboard/:id",
                    "/semantic",
                    "/embed-studio",
                    "/admin",
                ],
                "wcag_level": "2.2-AA",
                "active_session": _row_to_record(row) if row is not None else None,
                "lcp_sla_met": elapsed < 1200.0,
                "latency_ms": elapsed,
            },
        )

    @router.post("/api/v2/rj_metabase/web-sessions")
    async def create_session(request: Request, body: WebSessionCreateRequest) -> Any:
        return await _create_session(request, body)

    @router.post("/api/v2/rj_metabase/standalone-web-application")
    async def create_session_alias(
        request: Request, body: WebSessionCreateRequest
    ) -> Any:
        return await _create_session(request, body)

    @router.get("/api/v2/rj_metabase/web-sessions")
    async def list_sessions(request: Request) -> Any:
        return await _list_sessions(request)

    @router.get("/api/v2/rj_metabase/standalone-web-application")
    async def list_sessions_alias(request: Request) -> Any:
        return await _list_sessions(request)

    @router.get("/api/v2/rj_metabase/web-sessions/{record_id}")
    async def get_session(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_web_workspace_sessions_f38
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

    @router.patch("/api/v2/rj_metabase/web-sessions/{record_id}")
    async def update_session(
        record_id: str, request: Request, body: WebSessionUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_web_workspace_sessions_f38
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
            new_route = body.active_route or row["active_route"]
            new_theme = body.theme_token_set or row["theme_token_set"]
            payload["active_route"] = new_route
            payload["theme_token_set"] = new_theme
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
                UPDATE rj_metabase_web_workspace_sessions_f38
                SET status = ?, active_route = ?, theme_token_set = ?,
                    payload_json = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_route,
                    new_theme,
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_web_workspace_sessions_f38 WHERE id = ?",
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

    @router.delete("/api/v2/rj_metabase/web-sessions/{record_id}")
    async def delete_session(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_web_workspace_sessions_f38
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

    @router.get("/api/v2/rj_metabase/web-sessions/{record_id}/stream")
    async def stream_session(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_web_workspace_sessions_f38
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
