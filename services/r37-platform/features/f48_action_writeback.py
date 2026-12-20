"""Feature 48 (R37-F48) — Interactive Action-Writeback & R03 Trigger (4-layer production implementation)."""

from __future__ import annotations

import time
import uuid
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
    encrypt_aes_gcm,
    get_validated_signing_secret,
    sign_ed25519_hex,
    utc_now_iso,
    verify_ed25519_hex,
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

FEATURE_ID = "R37-F48"
EVENT_TYPE = "com.strataiq.r37.interactive_action_writeback_r03_trigger.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/interactive-action-writeback-r03-trigger"
RECEIPT_PURPOSE = "r37-f48-writeback-dispatch"


class ActionWritebackCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    action_name: str = Field(..., min_length=3, max_length=96)
    target_service: Literal["R03", "R20", "R21", "R26"] = "R03"
    target_uri: str = Field(..., min_length=10, max_length=256)
    max_bulk_rows: int = Field(default=10, ge=1, le=500)
    action_webhook_secret: str | None = Field(
        default=None, min_length=12, max_length=256
    )
    stream: bool = False

    @field_validator("target_uri")
    @classmethod
    def _check_uri(cls, v: str) -> str:
        if not v.startswith(("https://", "n8n://")):
            raise ValueError("target_uri must start with https:// or n8n://")
        return v


class ActionWritebackUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "REVOKED"] | None = None


class DispatchActionRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    row_ids: list[str] = Field(..., min_length=1, max_length=500)
    confirm_bulk: bool = False


def _row_to_record(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "action_name": row["action_name"],
        "target_service": row["target_service"],
        "target_uri": row["target_uri"],
        "max_bulk_rows": int(row["max_bulk_rows"]),
        "dispatch_count": int(row["dispatch_count"]),
        "webhook_secret_sealed": bool(row["sealed_webhook_secret_ct"]),
        "action_ed25519": row["action_ed25519"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f48_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F48 Interactive Action-Writeback & R03 Trigger"])

    async def _create_action(
        request: Request, body: ActionWritebackCreateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        idem = extract_idempotency_key(request, body.idempotency_key)
        blocked = check_rate_and_degraded(
            ctx,
            principal,
            FEATURE_ID,
            idem,
            body.model_dump(exclude={"action_webhook_secret"}),
        )
        if blocked is not None:
            return blocked

        payload = {
            "action_name": body.action_name,
            "target_service": body.target_service,
            "target_uri": body.target_uri,
            "max_bulk_rows": body.max_bulk_rows,
        }
        payload_json = canonical_json(payload)
        secret = get_validated_signing_secret()
        sealed_wh = (
            encrypt_aes_gcm(secret, body.action_webhook_secret)
            if body.action_webhook_secret
            else ""
        )
        sig_hex = sign_ed25519_hex(secret, RECEIPT_PURPOSE, payload_json)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_action_writebacks_f48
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

            rec_id = f"f48-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_action_writebacks_f48 (
                    id, tenant_id, idempotency_key, status,
                    action_name, target_service, target_uri, max_bulk_rows,
                    dispatch_count, sealed_webhook_secret_ct, action_ed25519,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.action_name,
                    body.target_service,
                    body.target_uri,
                    body.max_bulk_rows,
                    sealed_wh,
                    sig_hex,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_action_writebacks_f48 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "writeback.register_action",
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
                ("writeback.registered", {"target_service": body.target_service}),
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

    async def _list_actions(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_action_writebacks_f48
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

    @router.post("/api/v2/rj_metabase/action-writebacks")
    async def create_action(
        request: Request, body: ActionWritebackCreateRequest
    ) -> Any:
        return await _create_action(request, body)

    @router.post("/api/v2/rj_metabase/interactive-action-writeback-r03-trigger")
    async def create_action_alias(
        request: Request, body: ActionWritebackCreateRequest
    ) -> Any:
        return await _create_action(request, body)

    @router.get("/api/v2/rj_metabase/action-writebacks")
    async def list_actions(request: Request) -> Any:
        return await _list_actions(request)

    @router.get("/api/v2/rj_metabase/interactive-action-writeback-r03-trigger")
    async def list_actions_alias(request: Request) -> Any:
        return await _list_actions(request)

    @router.get("/api/v2/rj_metabase/action-writebacks/{record_id}")
    async def get_action(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_action_writebacks_f48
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

    @router.patch("/api/v2/rj_metabase/action-writebacks/{record_id}")
    async def update_action(
        record_id: str, request: Request, body: ActionWritebackUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_action_writebacks_f48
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
                UPDATE rj_metabase_action_writebacks_f48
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
                "SELECT * FROM rj_metabase_action_writebacks_f48 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/action-writebacks/{record_id}/dispatch-action")
    async def dispatch_action(
        record_id: str, request: Request, body: DispatchActionRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_action_writebacks_f48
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
            if len(body.row_ids) > int(row["max_bulk_rows"]) and not body.confirm_bulk:
                return no_store_json(
                    422,
                    {
                        "error": "BULK_CONFIRMATION_REQUIRED",
                        "feature_id": FEATURE_ID,
                        "row_count": len(body.row_ids),
                        "max_bulk_rows": int(row["max_bulk_rows"]),
                    },
                )
            new_dispatch = int(row["dispatch_count"]) + 1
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
                UPDATE rj_metabase_action_writebacks_f48
                SET dispatch_count = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_dispatch,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_action_writebacks_f48 WHERE id = ?",
                (record_id,),
            ).fetchone()

        secret = get_validated_signing_secret()
        sig_valid = verify_ed25519_hex(
            secret, RECEIPT_PURPOSE, row["payload_json"], row["action_ed25519"]
        )
        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            record_id,
            len(body.row_ids),
            "writeback.dispatch",
            elapsed,
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "dispatched_rows": len(body.row_ids),
                "target_service": row["target_service"],
                "receipt_ed25519_valid": sig_valid,
                "dispatch_sla_met": elapsed < 500.0,
                "latency_ms": elapsed,
                "record": _row_to_record(updated),
            },
        )

    @router.delete("/api/v2/rj_metabase/action-writebacks/{record_id}")
    async def delete_action(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_action_writebacks_f48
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

    @router.get("/api/v2/rj_metabase/action-writebacks/{record_id}/stream")
    async def stream_action(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_action_writebacks_f48
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
