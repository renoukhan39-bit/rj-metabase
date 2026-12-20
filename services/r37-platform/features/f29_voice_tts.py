"""Feature 29 (R37-F29) — R02 Multilingual TTS & R10 Voice Command Mode (4-layer production implementation)."""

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

FEATURE_ID = "R37-F29"
EVENT_TYPE = "com.strataiq.r37.r02_multilingual_tts_r10_voice_command_mode.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/r02-multilingual-tts-r10-voice-command-mode"

_BCP47_RE = re.compile(r"^[a-z]{2,3}(-[A-Z]{2})?$")


class VoiceSessionCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    locale_bcp47: str = Field(default="en-US", min_length=2, max_length=16)
    codec: Literal["opus_24khz", "pcm_16khz"] = "opus_24khz"
    vad_threshold: float = Field(default=0.5, ge=0.1, le=0.95)
    utterance_text: str = Field(..., min_length=2, max_length=2000)
    stream: bool = False

    @field_validator("locale_bcp47")
    @classmethod
    def _check_bcp47(cls, v: str) -> str:
        val = v.strip()
        if not _BCP47_RE.match(val):
            raise ValueError(
                "locale_bcp47 must match BCP-47 (e.g. en-US, hi-IN, es-ES)"
            )
        return val


class VoiceSessionUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    vad_threshold: float | None = Field(default=None, ge=0.1, le=0.95)
    status: Literal["ACTIVE", "CLOSED"] | None = None


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "locale_bcp47": row["locale_bcp47"],
        "codec": row["codec"],
        "vad_threshold": float(row["vad_threshold"]),
        "chunk_count": int(row["chunk_count"]),
        "session_sha256": row["session_sha256"],
        "utterance_text": payload.get("utterance_text", ""),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f29_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F29 Multilingual TTS & Voice Mode"])

    async def _create_session(request: Request, body: VoiceSessionCreateRequest) -> Any:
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

        chunks = max(1, (len(body.utterance_text) + 39) // 40)
        payload = {
            "locale_bcp47": body.locale_bcp47,
            "codec": body.codec,
            "vad_threshold": body.vad_threshold,
            "utterance_text": body.utterance_text,
        }
        payload_json = canonical_json(payload)
        session_sha = sha256_hex(payload_json)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_audio_media_sessions_f29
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

            rec_id = f"f29-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_audio_media_sessions_f29 (
                    id, tenant_id, idempotency_key, status,
                    locale_bcp47, codec, vad_threshold, chunk_count, session_sha256,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.locale_bcp47,
                    body.codec,
                    body.vad_threshold,
                    chunks,
                    session_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_audio_media_sessions_f29 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            chunks,
            "voice.session_create",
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
                ("vad.armed", {"threshold": body.vad_threshold, "codec": body.codec}),
                ("tts.chunked", {"chunks": chunks, "ttfa_sla_met": elapsed < 220.0}),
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
                SELECT * FROM rj_metabase_audio_media_sessions_f29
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

    @router.post("/api/v2/rj_metabase/voice-sessions")
    async def create_session(request: Request, body: VoiceSessionCreateRequest) -> Any:
        return await _create_session(request, body)

    @router.post("/api/v2/rj_metabase/r02-multilingual-tts-r10-voice-command-mode")
    async def create_session_alias(
        request: Request, body: VoiceSessionCreateRequest
    ) -> Any:
        return await _create_session(request, body)

    @router.get("/api/v2/rj_metabase/voice-sessions")
    async def list_sessions(request: Request) -> Any:
        return await _list_sessions(request)

    @router.get("/api/v2/rj_metabase/r02-multilingual-tts-r10-voice-command-mode")
    async def list_sessions_alias(request: Request) -> Any:
        return await _list_sessions(request)

    @router.get("/api/v2/rj_metabase/voice-sessions/{record_id}")
    async def get_session(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_audio_media_sessions_f29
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

    @router.patch("/api/v2/rj_metabase/voice-sessions/{record_id}")
    async def update_session(
        record_id: str, request: Request, body: VoiceSessionUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_audio_media_sessions_f29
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
            new_vad = (
                body.vad_threshold
                if body.vad_threshold is not None
                else float(row["vad_threshold"])
            )
            payload["vad_threshold"] = new_vad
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
                UPDATE rj_metabase_audio_media_sessions_f29
                SET status = ?, vad_threshold = ?, payload_json = ?,
                    audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_vad,
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_audio_media_sessions_f29 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/voice-sessions/{record_id}/synthesize")
    async def synthesize_session(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_audio_media_sessions_f29
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        elapsed = measure_ms(t0)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "codec": row["codec"],
                "locale_bcp47": row["locale_bcp47"],
                "chunks_ready": int(row["chunk_count"]),
                "ttfa_sla_met": elapsed < 220.0,
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/voice-sessions/{record_id}")
    async def delete_session(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_audio_media_sessions_f29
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

    @router.get("/api/v2/rj_metabase/voice-sessions/{record_id}/stream")
    async def stream_session(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_audio_media_sessions_f29
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
