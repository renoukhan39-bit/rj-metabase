"""Feature 77 (R37-F77) — Data-App Interactive Form & Workflow Builder (4-layer production implementation)."""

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

FEATURE_ID = "R37-F77"
EVENT_TYPE = "com.strataiq.r37.data_app_interactive_form_workflow_builder.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/data-app-interactive-form-workflow-builder"


class DataAppCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    app_slug: str = Field(..., min_length=3, max_length=96)
    workflow_target: Literal["R03", "R20", "R26"] = "R03"
    allowed_action_roles: list[str] = Field(
        default_factory=lambda: ["admin", "analyst"]
    )
    require_approval: bool = True
    stream: bool = False


class DataAppUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "ARCHIVED"] | None = None


class SubmitActionRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    action_name: str = Field(..., min_length=2, max_length=64)
    record_ref: str = Field(..., min_length=2, max_length=96)
    form_values: dict[str, Any] = Field(default_factory=dict)


def _load_payload(payload_json: str) -> dict[str, Any]:
    try:
        payload = json.loads(payload_json)
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _load_allowed_action_roles(payload_json: str) -> list[str]:
    payload = _load_payload(payload_json)
    roles = payload.get("allowed_action_roles", [])
    if not isinstance(roles, list):
        return []
    return [str(r) for r in roles]


def _load_require_approval(payload_json: str) -> bool:
    payload = _load_payload(payload_json)
    return bool(payload.get("require_approval", True))


def _row_to_record(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "app_slug": row["app_slug"],
        "workflow_target": row["workflow_target"],
        "allowed_action_roles": _load_allowed_action_roles(row["payload_json"]),
        "require_approval": _load_require_approval(row["payload_json"]),
        "actions_executed": int(row["actions_executed"]),
        "app_sha256": row["app_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f77_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F77 Data-App Interactive Form & Workflow Builder"])

    async def _create_app(request: Request, body: DataAppCreateRequest) -> Any:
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
            "app_slug": body.app_slug,
            "workflow_target": body.workflow_target,
            "allowed_action_roles": list(body.allowed_action_roles),
            "require_approval": body.require_approval,
        }
        payload_json = canonical_json(payload)
        app_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_data_apps_f77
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

            rec_id = f"f77-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_data_apps_f77 (
                    id, tenant_id, idempotency_key, status,
                    app_slug, workflow_target, actions_executed,
                    app_sha256, payload_json, audit_checksum,
                    schema_version, version, deleted_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, 0, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.app_slug,
                    body.workflow_target,
                    app_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_data_apps_f77 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "data_app.create",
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
                    "data_app.created",
                    {
                        "app_slug": body.app_slug,
                        "workflow_target": body.workflow_target,
                        "allowed_action_roles": list(body.allowed_action_roles),
                        "require_approval": body.require_approval,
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

    async def _list_apps(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_data_apps_f77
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

    @router.post("/api/v2/rj_metabase/data-apps")
    async def create_app(request: Request, body: DataAppCreateRequest) -> Any:
        return await _create_app(request, body)

    @router.post("/api/v2/rj_metabase/data-app-interactive-form-workflow-builder")
    async def create_app_alias(request: Request, body: DataAppCreateRequest) -> Any:
        return await _create_app(request, body)

    @router.get("/api/v2/rj_metabase/data-apps")
    async def list_apps(request: Request) -> Any:
        return await _list_apps(request)

    @router.get("/api/v2/rj_metabase/data-app-interactive-form-workflow-builder")
    async def list_apps_alias(request: Request) -> Any:
        return await _list_apps(request)

    @router.get("/api/v2/rj_metabase/data-apps/{app_id}")
    async def get_app(request: Request, app_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_data_apps_f77
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (app_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404,
                {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": app_id},
            )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(row),
            },
        )

    @router.patch("/api/v2/rj_metabase/data-apps/{app_id}")
    async def update_app(
        request: Request, app_id: str, body: DataAppUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_data_apps_f77
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (app_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": app_id},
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
                UPDATE rj_metabase_data_apps_f77
                SET status = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    new_checksum,
                    new_version,
                    now,
                    app_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_data_apps_f77 WHERE id = ?",
                (app_id,),
            ).fetchone()

        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(updated),
            },
        )

    @router.post("/api/v2/rj_metabase/data-apps/{app_id}/submit-action")
    async def submit_action(
        request: Request, app_id: str, body: SubmitActionRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_data_apps_f77
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (app_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": app_id},
                )
            allowed_action_roles = set(_load_allowed_action_roles(row["payload_json"]))
            principal_roles = set(principal.roles)
            if "admin" not in principal_roles and not (
                principal_roles & allowed_action_roles
            ):
                return no_store_json(
                    403,
                    {
                        "error": "R22_ACTION_ACL_FORBIDDEN",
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

            new_count = int(row["actions_executed"]) + 1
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
                UPDATE rj_metabase_data_apps_f77
                SET actions_executed = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_count,
                    new_checksum,
                    new_version,
                    now,
                    app_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_data_apps_f77 WHERE id = ?",
                (app_id,),
            ).fetchone()

        require_approval = _load_require_approval(updated["payload_json"])
        approval_status = "PENDING_APPROVAL" if require_approval else "DISPATCHED"
        workflow_receipt_hmac = hmac.new(
            get_validated_signing_secret(),
            f"{principal.tenant_id}:{app_id}:{body.action_name}:{body.record_ref}:{new_count}".encode(),
            hashlib.sha256,
        ).hexdigest()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            app_id,
            1,
            "data_app.submit_action",
            elapsed,
        )
        checkpoint_payload = {
            "app_id": app_id,
            "action_name": body.action_name,
            "record_ref": body.record_ref,
            "workflow_target": updated["workflow_target"],
            "approval_status": approval_status,
            "actions_executed": new_count,
            "workflow_receipt_hmac": workflow_receipt_hmac,
        }
        record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            app_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [("data_app.action_submitted", checkpoint_payload)],
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": elapsed,
                "workflow_target": updated["workflow_target"],
                "approval_status": approval_status,
                "workflow_receipt_hmac": workflow_receipt_hmac,
                "record": _row_to_record(updated),
            },
        )

    @router.delete("/api/v2/rj_metabase/data-apps/{app_id}")
    async def delete_app(request: Request, app_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_data_apps_f77
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (app_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": app_id},
                )
            conn.execute(
                """
                UPDATE rj_metabase_data_apps_f77
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (now, now, app_id, principal.tenant_id),
            )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, app_id)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "deleted": True,
                "id": app_id,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.get("/api/v2/rj_metabase/data-apps/{app_id}/stream")
    async def stream_app(request: Request, app_id: str) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_data_apps_f77
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (app_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404,
                {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": app_id},
            )
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, app_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
