"""Feature 72 (R37-F72) — Voice-to-Dashboard Live Boardroom Mode (4-layer production implementation)."""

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

FEATURE_ID = "R37-F72"
EVENT_TYPE = "com.strataiq.r37.voice_to_dashboard_live_boardroom_mode.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/voice-to-dashboard-live-boardroom-mode"


class VoiceBoardroomCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    session_slug: str = Field(..., min_length=3, max_length=96)
    voice_engine: Literal["R10", "R27"] = "R10"
    semantic_model: str = Field(..., min_length=2, max_length=96)
    presenter_roles: list[str] = Field(default_factory=lambda: ["admin", "analyst"])
    stream: bool = False


class VoiceBoardroomUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "ARCHIVED"] | None = None


class VoiceQueryRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    transcript: str = Field(..., min_length=3, max_length=500)
    confidence: float = Field(default=0.95, ge=0.0, le=1.0)


def _load_presenter_roles(payload_json: str) -> list[str]:
    try:
        payload = json.loads(payload_json)
    except (TypeError, ValueError):
        return []
    roles = payload.get("presenter_roles", [])
    if not isinstance(roles, list):
        return []
    return [str(r) for r in roles]


def _row_to_record(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "session_slug": row["session_slug"],
        "voice_engine": row["voice_engine"],
        "semantic_model": row["semantic_model"],
        "presenter_roles": _load_presenter_roles(row["payload_json"]),
        "queries_answered": int(row["queries_answered"]),
        "session_sha256": row["session_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _is_ambiguous_transcript(transcript: str, confidence: float) -> bool:
    if confidence < 0.75:
        return True
    lower = transcript.lower()
    return "growth" in lower and not any(
        term in lower for term in ("arr", "mrr", "users")
    )


def _compile_governed_chart_spec(
    semantic_model: str, transcript: str
) -> dict[str, Any]:
    safe_model = re.sub(r"[^A-Za-z0-9_.]", "", semantic_model) or "semantic_metrics"
    lower = transcript.lower()
    if "arr" in lower:
        metric_expr = "SUM(arr_usd) AS metric_value"
    elif "mrr" in lower:
        metric_expr = "SUM(mrr_usd) AS metric_value"
    elif "users" in lower:
        metric_expr = "COUNT(DISTINCT user_id) AS metric_value"
    else:
        metric_expr = "SUM(metric_value) AS metric_value"
    sql_preview = (
        f"SELECT period_label, {metric_expr} "
        f"FROM {safe_model} "
        f"WHERE tenant_id = :tenant_id "
        f"GROUP BY period_label "
        f"ORDER BY period_label ASC "
        f"LIMIT 100"
    )
    return {
        "chart_type": "bar",
        "semantic_model": semantic_model,
        "sql_preview": sql_preview,
    }


def build_f72_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F72 Voice-to-Dashboard Live Boardroom Mode"])

    async def _create_session(
        request: Request, body: VoiceBoardroomCreateRequest
    ) -> Any:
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
            body.model_dump(),
        )
        if blocked is not None:
            return blocked

        payload = {
            "session_slug": body.session_slug,
            "voice_engine": body.voice_engine,
            "semantic_model": body.semantic_model,
            "presenter_roles": list(body.presenter_roles),
        }
        payload_json = canonical_json(payload)
        session_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_voice_boardroom_f72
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

            rec_id = f"f72-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_voice_boardroom_f72 (
                    id, tenant_id, idempotency_key, status,
                    session_slug, voice_engine, semantic_model,
                    queries_answered, session_sha256, payload_json,
                    audit_checksum, schema_version, version, deleted_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, 0, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.session_slug,
                    body.voice_engine,
                    body.semantic_model,
                    session_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_voice_boardroom_f72 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "voice_boardroom.create",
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
                    "voice_boardroom.created",
                    {
                        "voice_engine": body.voice_engine,
                        "semantic_model": body.semantic_model,
                        "presenter_roles": list(body.presenter_roles),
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

    async def _list_sessions(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_voice_boardroom_f72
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

    @router.post("/api/v2/rj_metabase/voice-boardroom")
    async def create_session(
        request: Request, body: VoiceBoardroomCreateRequest
    ) -> Any:
        return await _create_session(request, body)

    @router.post("/api/v2/rj_metabase/voice-to-dashboard-live-boardroom-mode")
    async def create_session_alias(
        request: Request, body: VoiceBoardroomCreateRequest
    ) -> Any:
        return await _create_session(request, body)

    @router.get("/api/v2/rj_metabase/voice-boardroom")
    async def list_sessions(request: Request) -> Any:
        return await _list_sessions(request)

    @router.get("/api/v2/rj_metabase/voice-to-dashboard-live-boardroom-mode")
    async def list_sessions_alias(request: Request) -> Any:
        return await _list_sessions(request)

    @router.get("/api/v2/rj_metabase/voice-boardroom/{session_id}")
    async def get_session(request: Request, session_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_voice_boardroom_f72
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (session_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404,
                {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": session_id},
            )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(row),
            },
        )

    @router.patch("/api/v2/rj_metabase/voice-boardroom/{session_id}")
    async def update_session(
        request: Request, session_id: str, body: VoiceBoardroomUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_voice_boardroom_f72
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (session_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": session_id},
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
                UPDATE rj_metabase_voice_boardroom_f72
                SET status = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    new_checksum,
                    new_version,
                    now,
                    session_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_voice_boardroom_f72 WHERE id = ?",
                (session_id,),
            ).fetchone()

        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(updated),
            },
        )

    @router.post("/api/v2/rj_metabase/voice-boardroom/{session_id}/voice-query")
    async def run_voice_query(
        request: Request, session_id: str, body: VoiceQueryRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_voice_boardroom_f72
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (session_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": session_id},
                )
            presenter_roles = set(_load_presenter_roles(row["payload_json"]))
            principal_roles = set(principal.roles)
            if "admin" not in principal_roles and not (
                principal_roles & presenter_roles
            ):
                return no_store_json(
                    403,
                    {
                        "error": "R22_PRESENTER_ACL_FORBIDDEN",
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

            ambiguous = _is_ambiguous_transcript(body.transcript, body.confidence)
            if ambiguous:
                disambiguation_chips = [
                    "ARR Growth by Quarter",
                    "Active User Growth by Quarter",
                ]
                chart_spec: dict[str, Any] | None = None
            else:
                disambiguation_chips = []
                chart_spec = _compile_governed_chart_spec(
                    row["semantic_model"], body.transcript
                )

            new_queries_answered = int(row["queries_answered"]) + 1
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
                UPDATE rj_metabase_voice_boardroom_f72
                SET queries_answered = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_queries_answered,
                    new_checksum,
                    new_version,
                    now,
                    session_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_voice_boardroom_f72 WHERE id = ?",
                (session_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            session_id,
            1,
            "voice_boardroom.voice_query",
            elapsed,
        )
        checkpoint_payload = {
            "session_id": session_id,
            "ambiguous": ambiguous,
            "confidence": body.confidence,
            "queries_answered": new_queries_answered,
            "semantic_model": updated["semantic_model"],
        }
        record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            session_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [("voice_boardroom.query_processed", checkpoint_payload)],
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "ambiguous": ambiguous,
                "disambiguation_chips": disambiguation_chips,
                "chart_spec": chart_spec,
                "record": _row_to_record(updated),
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/voice-boardroom/{session_id}")
    async def delete_session(request: Request, session_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_voice_boardroom_f72
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (session_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": session_id},
                )
            conn.execute(
                """
                UPDATE rj_metabase_voice_boardroom_f72
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (now, now, session_id, principal.tenant_id),
            )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, session_id)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "deleted": True,
                "id": session_id,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.get("/api/v2/rj_metabase/voice-boardroom/{session_id}/stream")
    async def stream_session(request: Request, session_id: str) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_voice_boardroom_f72
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (session_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404,
                {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": session_id},
            )
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, session_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
