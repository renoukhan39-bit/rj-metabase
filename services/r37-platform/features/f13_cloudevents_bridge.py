"""Feature 13 (R37-F13) — R03 CloudEvents & Durable Workflow Bridge (4-layer production implementation)."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Literal

from db import (
    build_cloudevent,
    canonical_json,
    chained_audit_checksum,
    encrypt_aes_gcm,
    get_validated_signing_secret,
    hmac_sha256_hex,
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

FEATURE_ID = "R37-F13"
EVENT_TYPE = "com.strataiq.r37.r03_cloudevents_durable_workflow_bridge.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/r03-cloudevents-durable-workflow-bridge"


def _validate_target(target: str) -> str:
    if not (target.startswith(("https://", "n8n://"))):
        raise ValueError("workflow_target must start with https:// or n8n://")
    return target


class OutboxCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    event_type: str = Field(..., min_length=4, max_length=160)
    workflow_target: str = Field(..., min_length=8, max_length=512)
    subject: str = Field(..., min_length=2, max_length=128)
    event_data: dict[str, Any] = Field(default_factory=dict)
    max_retries: int = Field(default=3, ge=1, le=10)
    callback_secret: str | None = Field(default=None, min_length=8, max_length=256)
    stream: bool = False

    @field_validator("workflow_target")
    @classmethod
    def _check_target(cls, v: str) -> str:
        return _validate_target(v)


class OutboxUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    workflow_target: str | None = Field(default=None, min_length=8, max_length=512)
    max_retries: int | None = Field(default=None, ge=1, le=10)
    status: Literal["ACTIVE", "PAUSED"] | None = None

    @field_validator("workflow_target")
    @classmethod
    def _check_target(cls, v: str | None) -> str | None:
        if v is not None:
            return _validate_target(v)
        return v


class OutboxPollDispatchRequest(BaseModel):
    simulate_failure: bool = False


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "event_type": row["event_type"],
        "workflow_target": row["workflow_target"],
        "delivery_state": row["delivery_state"],
        "retry_count": int(row["retry_count"]),
        "envelope_hmac": row["envelope_hmac"],
        "callback_secret_sealed": bool(row["sealed_callback_secret_ct"]),
        "subject": payload.get("subject"),
        "max_retries": payload.get("max_retries", 3),
        "cloudevent": payload.get("cloudevent", {}),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f13_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F13 CloudEvents Workflow Bridge"])

    async def _create_outbox(request: Request, body: OutboxCreateRequest) -> Any:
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
            body.model_dump(exclude={"callback_secret"}),
        )
        if blocked is not None:
            return blocked

        secret = get_validated_signing_secret()
        sealed_secret = (
            encrypt_aes_gcm(secret, body.callback_secret)
            if body.callback_secret
            else ""
        )
        canonical_input = {
            "event_type": body.event_type,
            "workflow_target": body.workflow_target,
            "subject": body.subject,
            "event_data": body.event_data,
            "max_retries": body.max_retries,
        }
        canonical_input_json = canonical_json(canonical_input)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_cloudevents_outbox_f13
                WHERE tenant_id = ? AND idempotency_key = ?
                """,
                (principal.tenant_id, idem),
            ).fetchone()
            if existing is not None:
                existing_payload = json.loads(existing["payload_json"])
                if existing_payload.get("input_fingerprint") == hmac_sha256_hex(
                    secret, canonical_input_json
                ):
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

            rec_id = f"f13-{uuid.uuid4().hex[:12]}"
            envelope = build_cloudevent(
                body.event_type,
                EVENT_SOURCE,
                principal.tenant_id,
                body.subject,
                body.event_data,
            )
            envelope_hmac = hmac_sha256_hex(secret, canonical_json(envelope))
            payload = {
                "subject": body.subject,
                "max_retries": body.max_retries,
                "cloudevent": envelope,
                "input_fingerprint": hmac_sha256_hex(secret, canonical_input_json),
            }
            payload_json = canonical_json(payload)
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_cloudevents_outbox_f13 (
                    id, tenant_id, idempotency_key, status,
                    event_type, workflow_target, delivery_state, retry_count,
                    envelope_hmac, sealed_callback_secret_ct, payload_json,
                    audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, 'PENDING', 0, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.event_type,
                    body.workflow_target,
                    envelope_hmac,
                    sealed_secret,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_cloudevents_outbox_f13 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "cloudevents.enqueue",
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
                    "outbox.enqueued",
                    {"event_type": body.event_type, "delivery_state": "PENDING"},
                ),
                ("envelope.signed", {"envelope_hmac": envelope_hmac}),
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

    async def _list_outbox(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_cloudevents_outbox_f13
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

    @router.post("/api/v2/rj_metabase/cloudevents-outbox")
    async def create_outbox(request: Request, body: OutboxCreateRequest) -> Any:
        return await _create_outbox(request, body)

    @router.post("/api/v2/rj_metabase/r03-cloudevents-durable-workflow-bridge")
    async def create_outbox_alias(request: Request, body: OutboxCreateRequest) -> Any:
        return await _create_outbox(request, body)

    @router.get("/api/v2/rj_metabase/cloudevents-outbox")
    async def list_outbox(request: Request) -> Any:
        return await _list_outbox(request)

    @router.get("/api/v2/rj_metabase/r03-cloudevents-durable-workflow-bridge")
    async def list_outbox_alias(request: Request) -> Any:
        return await _list_outbox(request)

    @router.get("/api/v2/rj_metabase/cloudevents-outbox/{record_id}")
    async def get_outbox(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_cloudevents_outbox_f13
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

    @router.patch("/api/v2/rj_metabase/cloudevents-outbox/{record_id}")
    async def update_outbox(
        record_id: str, request: Request, body: OutboxUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_cloudevents_outbox_f13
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
            new_target = body.workflow_target or row["workflow_target"]
            if body.max_retries is not None:
                payload["max_retries"] = body.max_retries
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
                UPDATE rj_metabase_cloudevents_outbox_f13
                SET status = ?, workflow_target = ?, payload_json = ?,
                    audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_target,
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_cloudevents_outbox_f13 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/cloudevents-outbox/{record_id}/poll-dispatch")
    async def poll_dispatch(
        record_id: str, request: Request, body: OutboxPollDispatchRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_cloudevents_outbox_f13
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID}
                )
            payload = json.loads(row["payload_json"])
            max_retries = int(payload.get("max_retries", 3))
            retry_count = int(row["retry_count"])
            if body.simulate_failure:
                retry_count += 1
                new_delivery = (
                    "DEAD_LETTER" if retry_count >= max_retries else "RETRY_SCHEDULED"
                )
            else:
                new_delivery = "DELIVERED"
            now = utc_now_iso()
            conn.execute(
                """
                UPDATE rj_metabase_cloudevents_outbox_f13
                SET delivery_state = ?, retry_count = ?, version = version + 1, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (new_delivery, retry_count, now, record_id, principal.tenant_id),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_cloudevents_outbox_f13 WHERE id = ?",
                (record_id,),
            ).fetchone()
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "dispatched": new_delivery == "DELIVERED",
                "delivery_state": new_delivery,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(updated),
            },
        )

    @router.delete("/api/v2/rj_metabase/cloudevents-outbox/{record_id}")
    async def delete_outbox(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_cloudevents_outbox_f13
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

    @router.get("/api/v2/rj_metabase/cloudevents-outbox/{record_id}/stream")
    async def stream_outbox(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_cloudevents_outbox_f13
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
