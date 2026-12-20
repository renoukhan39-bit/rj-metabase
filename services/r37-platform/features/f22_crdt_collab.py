"""Feature 22 (R37-F22) — R11 CRDT Multiplayer Co-Editing & Presence (4-layer production implementation)."""

from __future__ import annotations

import base64
import binascii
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

FEATURE_ID = "R37-F22"
EVENT_TYPE = "com.strataiq.r37.r11_crdt_multiplayer_co_editing_presence.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/r11-crdt-multiplayer-co-editing-presence"


def _validate_state_vector(value: str) -> str:
    try:
        raw = base64.b64decode(value.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError, ValueError) as exc:
        raise ValueError("state_vector_b64 must be valid base64") from exc
    if len(raw) < 4:
        raise ValueError("state_vector_b64 must encode at least 4 bytes")
    return value


class CrdtCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    document_id: str = Field(..., min_length=2, max_length=128)
    state_vector_b64: str = Field(..., min_length=8, max_length=32768)
    lamport_clock: int = Field(default=1, ge=1)
    active_editors: int = Field(default=1, ge=1, le=500)
    propagation_p95_ms: float = Field(default=18.0, ge=0.1, le=5000.0)
    stream: bool = False

    @field_validator("state_vector_b64")
    @classmethod
    def _check_sv(cls, v: str) -> str:
        return _validate_state_vector(v)


class CrdtUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    active_editors: int | None = Field(default=None, ge=1, le=500)
    status: Literal["ACTIVE", "ARCHIVED"] | None = None


class CrdtMergeRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    remote_state_vector_b64: str = Field(..., min_length=8, max_length=32768)
    remote_lamport_clock: int = Field(..., ge=1)

    @field_validator("remote_state_vector_b64")
    @classmethod
    def _check_remote_sv(cls, v: str) -> str:
        return _validate_state_vector(v)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    prop_ms = float(payload.get("propagation_p95_ms", 18.0))
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "document_id": row["document_id"],
        "lamport_clock": int(row["lamport_clock"]),
        "active_editors": int(row["active_editors"]),
        "state_vector_b64": row["state_vector_b64"],
        "state_sha256": row["state_sha256"],
        "propagation_p95_ms": prop_ms,
        "sla_met": prop_ms < 40.0,
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f22_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F22 CRDT Multiplayer Co-Editing"])

    async def _create_snapshot(request: Request, body: CrdtCreateRequest) -> Any:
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

        state_sha = sha256_hex(f"{body.document_id}:{body.state_vector_b64}")
        payload = {
            "document_id": body.document_id,
            "state_vector_b64": body.state_vector_b64,
            "lamport_clock": body.lamport_clock,
            "active_editors": body.active_editors,
            "propagation_p95_ms": body.propagation_p95_ms,
        }
        payload_json = canonical_json(payload)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_collab_crdt_snapshots_f22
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

            rec_id = f"f22-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_collab_crdt_snapshots_f22 (
                    id, tenant_id, idempotency_key, status,
                    document_id, lamport_clock, active_editors,
                    state_vector_b64, state_sha256,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.document_id,
                    body.lamport_clock,
                    body.active_editors,
                    body.state_vector_b64,
                    state_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_collab_crdt_snapshots_f22 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "crdt.snapshot",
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
                    "crdt.snapshot_saved",
                    {"document_id": body.document_id, "lamport": body.lamport_clock},
                ),
                ("presence.synced", {"active_editors": body.active_editors}),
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

    async def _list_snapshots(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_collab_crdt_snapshots_f22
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

    @router.post("/api/v2/rj_metabase/crdt-snapshots")
    async def create_crdt(request: Request, body: CrdtCreateRequest) -> Any:
        return await _create_snapshot(request, body)

    @router.post("/api/v2/rj_metabase/r11-crdt-multiplayer-co-editing-presence")
    async def create_crdt_alias(request: Request, body: CrdtCreateRequest) -> Any:
        return await _create_snapshot(request, body)

    @router.get("/api/v2/rj_metabase/crdt-snapshots")
    async def list_crdt(request: Request) -> Any:
        return await _list_snapshots(request)

    @router.get("/api/v2/rj_metabase/r11-crdt-multiplayer-co-editing-presence")
    async def list_crdt_alias(request: Request) -> Any:
        return await _list_snapshots(request)

    @router.get("/api/v2/rj_metabase/crdt-snapshots/{record_id}")
    async def get_crdt(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_collab_crdt_snapshots_f22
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

    @router.patch("/api/v2/rj_metabase/crdt-snapshots/{record_id}")
    async def update_crdt(
        record_id: str, request: Request, body: CrdtUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_collab_crdt_snapshots_f22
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
            new_editors = (
                body.active_editors
                if body.active_editors is not None
                else int(row["active_editors"])
            )
            payload["active_editors"] = new_editors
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
                UPDATE rj_metabase_collab_crdt_snapshots_f22
                SET status = ?, active_editors = ?, payload_json = ?,
                    audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_editors,
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_collab_crdt_snapshots_f22 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/crdt-snapshots/{record_id}/merge")
    async def merge_crdt(
        record_id: str, request: Request, body: CrdtMergeRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_collab_crdt_snapshots_f22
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
            local_bytes = base64.b64decode(row["state_vector_b64"].encode("ascii"))
            remote_bytes = base64.b64decode(
                body.remote_state_vector_b64.encode("ascii")
            )
            merged_len = max(len(local_bytes), len(remote_bytes))
            merged = bytes(
                max(
                    local_bytes[i] if i < len(local_bytes) else 0,
                    remote_bytes[i] if i < len(remote_bytes) else 0,
                )
                for i in range(merged_len)
            )
            merged_b64 = base64.b64encode(merged).decode("ascii")
            new_clock = max(int(row["lamport_clock"]), body.remote_lamport_clock) + 1
            new_sha = sha256_hex(f"{row['document_id']}:{merged_b64}")
            payload = json.loads(row["payload_json"])
            payload["state_vector_b64"] = merged_b64
            payload["lamport_clock"] = new_clock
            payload_json = canonical_json(payload)
            new_version = int(row["version"]) + 1
            checksum = chained_audit_checksum(
                row["audit_checksum"],
                principal.tenant_id,
                row["idempotency_key"],
                row["status"],
                payload_json,
                new_version,
            )
            now = utc_now_iso()
            conn.execute(
                """
                UPDATE rj_metabase_collab_crdt_snapshots_f22
                SET state_vector_b64 = ?, state_sha256 = ?, lamport_clock = ?,
                    payload_json = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    merged_b64,
                    new_sha,
                    new_clock,
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_collab_crdt_snapshots_f22 WHERE id = ?",
                (record_id,),
            ).fetchone()
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "merged": True,
                "record": _row_to_record(updated),
            },
        )

    @router.delete("/api/v2/rj_metabase/crdt-snapshots/{record_id}")
    async def delete_crdt(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_collab_crdt_snapshots_f22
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

    @router.get("/api/v2/rj_metabase/crdt-snapshots/{record_id}/stream")
    async def stream_crdt(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_collab_crdt_snapshots_f22
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
