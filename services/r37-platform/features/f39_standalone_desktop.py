"""Feature 39 (R37-F39) — Standalone Desktop Application (4-layer production implementation)."""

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

FEATURE_ID = "R37-F39"
EVENT_TYPE = "com.strataiq.r37.standalone_desktop_application.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/standalone-desktop-application"


class DesktopOpInput(BaseModel):
    op_id: str = Field(..., min_length=2, max_length=64)
    table_name: str = Field(..., min_length=2, max_length=128)
    op_type: Literal["local_query", "saved_card_edit", "export_pack"] = "local_query"


class DesktopSyncCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    device_id: str = Field(..., min_length=3, max_length=96)
    os_platform: Literal["macos_14", "windows_11", "ubuntu_24_04"] = "macos_14"
    local_engine: Literal["duckdb_embedded", "sqlcipher_local"] = "duckdb_embedded"
    airgap_local_mode: bool = False
    last_seq: int = Field(default=0, ge=0)
    pending_ops: list[DesktopOpInput] = Field(default_factory=list, max_length=200)
    keychain_wrap_secret: str | None = Field(
        default=None, min_length=12, max_length=256
    )
    stream: bool = False


class DesktopSyncUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "OFFLINE_PAUSED", "REVOKED"] | None = None


class DesktopReconcileRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    delta_ops: list[DesktopOpInput] = Field(..., min_length=1, max_length=200)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "device_id": row["device_id"],
        "os_platform": row["os_platform"],
        "local_engine": row["local_engine"],
        "airgap_local_mode": bool(row["airgap_local_mode"]),
        "last_seq": int(row["last_seq"]),
        "reconciled_ops_count": int(row["reconciled_ops_count"]),
        "applied_op_ids": payload.get("applied_op_ids", []),
        "keychain_sealed": bool(row["sealed_keychain_ct"]),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f39_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F39 Standalone Desktop Application"])

    async def _create_desktop(request: Request, body: DesktopSyncCreateRequest) -> Any:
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
            body.model_dump(exclude={"keychain_wrap_secret"}),
        )
        if blocked is not None:
            return blocked

        unique_ops = sorted({op.op_id for op in body.pending_ops})
        next_seq = body.last_seq + len(unique_ops)
        payload = {
            "device_id": body.device_id,
            "os_platform": body.os_platform,
            "local_engine": body.local_engine,
            "airgap_local_mode": body.airgap_local_mode,
            "applied_op_ids": unique_ops,
        }
        payload_json = canonical_json(payload)
        secret = get_validated_signing_secret()
        sealed_kc = (
            encrypt_aes_gcm(secret, body.keychain_wrap_secret)
            if body.keychain_wrap_secret
            else ""
        )

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_desktop_sync_state_f39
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

            rec_id = f"f39-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_desktop_sync_state_f39 (
                    id, tenant_id, idempotency_key, status,
                    device_id, os_platform, local_engine, airgap_local_mode,
                    last_seq, reconciled_ops_count, sealed_keychain_ct,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.device_id,
                    body.os_platform,
                    body.local_engine,
                    1 if body.airgap_local_mode else 0,
                    next_seq,
                    len(unique_ops),
                    sealed_kc,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_desktop_sync_state_f39 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            max(1, len(unique_ops)),
            "desktop.sync_init",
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
                    "desktop.synced",
                    {
                        "platform": body.os_platform,
                        "cold_launch_sla_met": elapsed < 1500.0,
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

    async def _list_desktops(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_desktop_sync_state_f39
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

    @router.post("/api/v2/rj_metabase/desktop-sync")
    async def create_desktop(request: Request, body: DesktopSyncCreateRequest) -> Any:
        return await _create_desktop(request, body)

    @router.post("/api/v2/rj_metabase/standalone-desktop-application")
    async def create_desktop_alias(
        request: Request, body: DesktopSyncCreateRequest
    ) -> Any:
        return await _create_desktop(request, body)

    @router.get("/api/v2/rj_metabase/desktop-sync")
    async def list_desktops(request: Request) -> Any:
        return await _list_desktops(request)

    @router.get("/api/v2/rj_metabase/standalone-desktop-application")
    async def list_desktops_alias(request: Request) -> Any:
        return await _list_desktops(request)

    @router.get("/api/v2/rj_metabase/desktop-sync/{record_id}")
    async def get_desktop(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_desktop_sync_state_f39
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

    @router.patch("/api/v2/rj_metabase/desktop-sync/{record_id}")
    async def update_desktop(
        record_id: str, request: Request, body: DesktopSyncUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_desktop_sync_state_f39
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
                UPDATE rj_metabase_desktop_sync_state_f39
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
                "SELECT * FROM rj_metabase_desktop_sync_state_f39 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/desktop-sync/{record_id}/reconcile-delta")
    async def reconcile_delta(
        record_id: str, request: Request, body: DesktopReconcileRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_desktop_sync_state_f39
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
            incoming_ops = {op.op_id for op in body.delta_ops}
            newly_applied = sorted(incoming_ops - existing_ops)
            all_ops = sorted(existing_ops | incoming_ops)
            payload["applied_op_ids"] = all_ops
            new_seq = int(row["last_seq"]) + len(newly_applied)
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
                UPDATE rj_metabase_desktop_sync_state_f39
                SET last_seq = ?, reconciled_ops_count = ?, payload_json = ?,
                    audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_seq,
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
                "SELECT * FROM rj_metabase_desktop_sync_state_f39 WHERE id = ?",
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

    @router.delete("/api/v2/rj_metabase/desktop-sync/{record_id}")
    async def delete_desktop(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_desktop_sync_state_f39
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

    @router.get("/api/v2/rj_metabase/desktop-sync/{record_id}/stream")
    async def stream_desktop(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_desktop_sync_state_f39
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
