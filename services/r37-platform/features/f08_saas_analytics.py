"""Feature 08 (R37-F08) — Multi-Tenant SaaS Customer Analytics (4-layer production implementation)."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Literal

from db import canonical_json, chained_audit_checksum, utc_now_iso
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

FEATURE_ID = "R37-F08"
EVENT_TYPE = "com.strataiq.r37.multi_tenant_saas_customer_analytics.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/multi-tenant-saas-customer-analytics"

_SAFE_ISOLATE_CAPABILITIES = frozenset(
    {"query_read", "metric_eval", "export_csv", "export_pdf", "theme_read"}
)


class SaasAnalyticsCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    workspace_name: str = Field(..., min_length=2, max_length=140)
    customer_org_id: str = Field(..., min_length=2, max_length=128)
    isolate_abi_version: Literal["wasm-abi-v1", "v8-isolate-v2"] = "wasm-abi-v1"
    allowed_capabilities: list[str] = Field(
        default_factory=lambda: ["query_read", "metric_eval"]
    )
    max_memory_mb: int = Field(default=128, ge=16, le=1024)
    stream: bool = False


class SaasAnalyticsUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    workspace_name: str | None = Field(default=None, min_length=2, max_length=140)
    allowed_capabilities: list[str] | None = None
    max_memory_mb: int | None = Field(default=None, ge=16, le=1024)
    status: Literal["ACTIVE", "SUSPENDED"] | None = None


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "workspace_name": payload.get("workspace_name", row["id"]),
        "customer_org_id": row["customer_org_id"],
        "isolate_abi_version": row["isolate_abi_version"],
        "status": row["status"],
        "payload": payload,
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f08_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F08 Multi-Tenant SaaS Customer Analytics"])

    def _create(body: SaasAnalyticsCreateRequest, request: Request):
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        disallowed = sorted(set(body.allowed_capabilities) - _SAFE_ISOLATE_CAPABILITIES)
        if disallowed:
            return no_store_json(
                400,
                {
                    "error": "DISALLOWED_ISOLATE_CAPABILITY",
                    "disallowed_capabilities": disallowed,
                },
            )

        idem_key = extract_idempotency_key(request, body.idempotency_key)
        payload_obj = {
            "workspace_name": body.workspace_name,
            "customer_org_id": body.customer_org_id,
            "isolate_abi_version": body.isolate_abi_version,
            "allowed_capabilities": sorted(set(body.allowed_capabilities)),
            "max_memory_mb": body.max_memory_mb,
        }
        payload_json = canonical_json(payload_obj)

        blocked = check_rate_and_degraded(
            ctx, principal, FEATURE_ID, idem_key, payload_obj
        )
        if blocked is not None:
            return blocked

        with ctx.db.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM rj_metabase_core_f08_state_f08 WHERE tenant_id = ? AND idempotency_key = ?",
                (principal.tenant_id, idem_key),
            ).fetchone()
            if existing:
                if (
                    existing["payload_json"] == payload_json
                    and existing["deleted_at"] is None
                ):
                    rec = _row_to_record(existing)
                    rec["idempotent_replay"] = True
                    rec["latency_ms"] = measure_ms(t0)
                    if wants_sse(request, body.stream):
                        return sse_stream_response(
                            EVENT_TYPE,
                            load_checkpoints(
                                ctx.db, principal.tenant_id, FEATURE_ID, existing["id"]
                            ),
                        )
                    return no_store_json(200, rec)
                return no_store_json(
                    409, {"error": "IDEMPOTENCY_CONFLICT", "idempotency_key": idem_key}
                )

            rec_id = f"r37f08-{uuid.uuid4().hex[:16]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem_key, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_core_f08_state_f08
                    (id, tenant_id, idempotency_key, status, customer_org_id, isolate_abi_version, payload_json, audit_checksum, schema_version, version, deleted_at, created_at, updated_at)
                VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem_key,
                    body.customer_org_id,
                    body.isolate_abi_version,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            created_row = conn.execute(
                "SELECT * FROM rj_metabase_core_f08_state_f08 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        latency = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "create",
            latency,
        )
        events = record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            rec_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [
                ("capabilities_verified", {"abi": body.isolate_abi_version}),
                ("isolate_provisioned", {"customer_org_id": body.customer_org_id}),
                ("active", {"status": "ACTIVE"}),
            ],
        )
        ctx.db.record_audit_event(
            principal.tenant_id,
            FEATURE_ID,
            EVENT_TYPE,
            rec_id,
            principal.actor_id,
            payload_obj,
        )

        if wants_sse(request, body.stream):
            return sse_stream_response(EVENT_TYPE, events)
        rec = _row_to_record(created_row)
        rec["idempotent_replay"] = False
        rec["latency_ms"] = latency
        return no_store_json(201, rec)

    def _list(request: Request):
        principal = ctx.guard.authenticate_request(
            request,
            required_roles=("admin", "metric_author", "metric_viewer", "analyst"),
        )
        with ctx.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM rj_metabase_core_f08_state_f08 WHERE tenant_id = ? AND deleted_at IS NULL ORDER BY created_at DESC",
                (principal.tenant_id,),
            ).fetchall()
        return no_store_json(
            200, {"items": [_row_to_record(r) for r in rows], "count": len(rows)}
        )

    def _get(record_id: str, request: Request):
        principal = ctx.guard.authenticate_request(
            request,
            required_roles=("admin", "metric_author", "metric_viewer", "analyst"),
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM rj_metabase_core_f08_state_f08 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
        if not row:
            return no_store_json(
                404, {"error": "SAAS_WORKSPACE_NOT_FOUND", "id": record_id}
            )
        return no_store_json(200, _row_to_record(row))

    def _update(record_id: str, body: SaasAnalyticsUpdateRequest, request: Request):
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        if body.allowed_capabilities is not None:
            disallowed = sorted(
                set(body.allowed_capabilities) - _SAFE_ISOLATE_CAPABILITIES
            )
            if disallowed:
                return no_store_json(
                    400,
                    {
                        "error": "DISALLOWED_ISOLATE_CAPABILITY",
                        "disallowed_capabilities": disallowed,
                    },
                )

        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM rj_metabase_core_f08_state_f08 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
            if not row:
                return no_store_json(
                    404, {"error": "SAAS_WORKSPACE_NOT_FOUND", "id": record_id}
                )
            if int(row["version"]) != body.expected_version:
                return no_store_json(
                    409,
                    {
                        "error": "VERSION_CONFLICT",
                        "expected_version": body.expected_version,
                        "current_version": int(row["version"]),
                    },
                )
            payload = json.loads(row["payload_json"])
            if body.workspace_name is not None:
                payload["workspace_name"] = body.workspace_name
            if body.allowed_capabilities is not None:
                payload["allowed_capabilities"] = sorted(set(body.allowed_capabilities))
            if body.max_memory_mb is not None:
                payload["max_memory_mb"] = body.max_memory_mb
            new_status = body.status or row["status"]
            new_version = int(row["version"]) + 1
            payload_json = canonical_json(payload)
            new_checksum = chained_audit_checksum(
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
                UPDATE rj_metabase_core_f08_state_f08
                SET status = ?, payload_json = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    payload_json,
                    new_checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_core_f08_state_f08 WHERE id = ?",
                (record_id,),
            ).fetchone()

        latency = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            record_id,
            1,
            "update",
            latency,
        )
        rec = _row_to_record(updated)
        rec["latency_ms"] = latency
        return no_store_json(200, rec)

    def _delete(record_id: str, request: Request):
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_core_f08_state_f08
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (now, now, record_id, principal.tenant_id),
            )
            if cur.rowcount == 0:
                return no_store_json(
                    404, {"error": "SAAS_WORKSPACE_NOT_FOUND", "id": record_id}
                )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return no_store_json(200, {"id": record_id, "deleted": True, "deleted_at": now})

    def _stream(record_id: str, request: Request):
        principal = ctx.guard.authenticate_request(
            request,
            required_roles=("admin", "metric_author", "metric_viewer", "analyst"),
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT id FROM rj_metabase_core_f08_state_f08 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
        if not row:
            return no_store_json(
                404, {"error": "SAAS_WORKSPACE_NOT_FOUND", "id": record_id}
            )
        return sse_stream_response(
            EVENT_TYPE,
            load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id),
        )

    for prefix in (
        "/api/v2/rj_metabase/saas-analytics",
        "/api/v2/rj_metabase/multi-tenant-saas-customer-analytics",
    ):
        router.add_api_route(prefix, _create, methods=["POST"])
        router.add_api_route(prefix, _list, methods=["GET"])
        router.add_api_route(f"{prefix}/stream/{{record_id}}", _stream, methods=["GET"])
        router.add_api_route(f"{prefix}/{{record_id}}", _get, methods=["GET"])
        router.add_api_route(f"{prefix}/{{record_id}}", _update, methods=["PATCH"])
        router.add_api_route(f"{prefix}/{{record_id}}", _delete, methods=["DELETE"])

    return router
