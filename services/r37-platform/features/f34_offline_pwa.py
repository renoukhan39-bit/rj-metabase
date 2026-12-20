"""Feature 34 (R37-F34) — Offline-First Responsive PWA & Push Alerts (4-layer production implementation)."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
    encrypt_aes_gcm,
    get_validated_signing_secret,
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

FEATURE_ID = "R37-F34"
EVENT_TYPE = "com.strataiq.r37.offline_first_responsive_pwa_push_alerts.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/offline-first-responsive-pwa-push-alerts"


class OfflineMutationInput(BaseModel):
    op_id: str = Field(..., min_length=2, max_length=64)
    entity_ref: str = Field(..., min_length=2, max_length=128)
    action: Literal["upsert", "delete", "ack_alert"] = "upsert"


class PwaSyncCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    device_id: str = Field(..., min_length=3, max_length=96)
    client_cursor_seq: int = Field(default=0, ge=0)
    lighthouse_pwa_score: int = Field(default=97, ge=0, le=100)
    pending_mutations: list[OfflineMutationInput] = Field(
        default_factory=list, max_length=200
    )
    push_endpoint: str | None = Field(default=None, max_length=256)
    push_p256dh_auth: str | None = Field(default=None, min_length=12, max_length=256)
    stream: bool = False

    @field_validator("push_endpoint")
    @classmethod
    def _check_https_push(cls, v: str | None) -> str | None:
        if v is not None and not v.startswith("https://"):
            raise ValueError("push_endpoint must use https://")
        return v


class PwaSyncUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "REVOKED"] | None = None


class PwaReconcileRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    new_mutations: list[OfflineMutationInput] = Field(..., min_length=1, max_length=200)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "device_id": row["device_id"],
        "sync_cursor_seq": int(row["sync_cursor_seq"]),
        "reconciled_ops_count": int(row["reconciled_ops_count"]),
        "lighthouse_pwa_score": int(row["lighthouse_pwa_score"]),
        "pwa_sla_met": int(row["lighthouse_pwa_score"]) >= 95,
        "push_auth_sealed": bool(row["sealed_push_auth_ct"]),
        "applied_op_ids": payload.get("applied_op_ids", []),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f34_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F34 Offline-First PWA & Push"])

    async def _create_sync(request: Request, body: PwaSyncCreateRequest) -> Any:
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
            body.model_dump(exclude={"push_p256dh_auth"}),
        )
        if blocked is not None:
            return blocked

        unique_ops = sorted({m.op_id for m in body.pending_mutations})
        next_cursor = body.client_cursor_seq + len(unique_ops)
        payload = {
            "device_id": body.device_id,
            "push_endpoint": body.push_endpoint,
            "lighthouse_pwa_score": body.lighthouse_pwa_score,
            "applied_op_ids": unique_ops,
        }
        payload_json = canonical_json(payload)
        secret = get_validated_signing_secret()
        sealed_push = (
            encrypt_aes_gcm(secret, body.push_p256dh_auth)
            if body.push_p256dh_auth
            else ""
        )

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_mobile_sync_cursors_f34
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

            rec_id = f"f34-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_mobile_sync_cursors_f34 (
                    id, tenant_id, idempotency_key, status,
                    device_id, sync_cursor_seq, reconciled_ops_count,
                    lighthouse_pwa_score, sealed_push_auth_ct,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.device_id,
                    next_cursor,
                    len(unique_ops),
                    body.lighthouse_pwa_score,
                    sealed_push,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_mobile_sync_cursors_f34 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            max(1, len(unique_ops)),
            "pwa.sync_cursor",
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
                    "pwa.cursor_committed",
                    {
                        "cursor": next_cursor,
                        "pwa_sla_met": body.lighthouse_pwa_score >= 95,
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

    async def _list_syncs(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_mobile_sync_cursors_f34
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

    @router.post("/api/v2/rj_metabase/pwa-sync")
    async def create_sync(request: Request, body: PwaSyncCreateRequest) -> Any:
        return await _create_sync(request, body)

    @router.post("/api/v2/rj_metabase/offline-first-responsive-pwa-push-alerts")
    async def create_sync_alias(request: Request, body: PwaSyncCreateRequest) -> Any:
        return await _create_sync(request, body)

    @router.get("/api/v2/rj_metabase/pwa-sync")
    async def list_syncs(request: Request) -> Any:
        return await _list_syncs(request)

    @router.get("/api/v2/rj_metabase/offline-first-responsive-pwa-push-alerts")
    async def list_syncs_alias(request: Request) -> Any:
        return await _list_syncs(request)

    @router.get("/api/v2/rj_metabase/pwa-sync/{record_id}")
    async def get_sync(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_mobile_sync_cursors_f34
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

    @router.patch("/api/v2/rj_metabase/pwa-sync/{record_id}")
    async def update_sync(
        record_id: str, request: Request, body: PwaSyncUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_mobile_sync_cursors_f34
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
                UPDATE rj_metabase_mobile_sync_cursors_f34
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
                "SELECT * FROM rj_metabase_mobile_sync_cursors_f34 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/pwa-sync/{record_id}/reconcile")
    async def reconcile_sync(
        record_id: str, request: Request, body: PwaReconcileRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_mobile_sync_cursors_f34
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
            existing_ops = set(payload.get("applied_op_ids", []))
            incoming_ops = {m.op_id for m in body.new_mutations}
            newly_applied = sorted(incoming_ops - existing_ops)
            all_ops = sorted(existing_ops | incoming_ops)
            payload["applied_op_ids"] = all_ops
            new_cursor = int(row["sync_cursor_seq"]) + len(newly_applied)
            new_version = int(row["version"]) + 1
            payload_json = canonical_json(payload)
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
                UPDATE rj_metabase_mobile_sync_cursors_f34
                SET sync_cursor_seq = ?, reconciled_ops_count = ?,
                    payload_json = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_cursor,
                    len(all_ops),
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_mobile_sync_cursors_f34 WHERE id = ?",
                (record_id,),
            ).fetchone()
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "newly_applied_count": len(newly_applied),
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(updated),
            },
        )

    @router.delete("/api/v2/rj_metabase/pwa-sync/{record_id}")
    async def delete_sync(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_mobile_sync_cursors_f34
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

    @router.get("/api/v2/rj_metabase/pwa-sync/{record_id}/stream")
    async def stream_sync(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_mobile_sync_cursors_f34
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
