"""Feature 12 (R37-F12) — Typed MCP Server & Tool-Schema Contract (4-layer production implementation)."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
    get_validated_signing_secret,
    hmac_sha256_hex,
    sha256_hex,
    utc_now_iso,
    verify_hmac_sha256,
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

FEATURE_ID = "R37-F12"
EVENT_TYPE = "com.strataiq.r37.typed_mcp_server_tool_schema_contract.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/typed-mcp-server-tool-schema-contract"

_JSON_TYPE_CHECKS: dict[str, Any] = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


def validate_tool_arguments(
    schema: dict[str, Any], arguments: dict[str, Any]
) -> list[str]:
    """Strict JSON-Schema parameter validator for MCP tool invocations."""
    errors: list[str] = []
    properties = schema.get("properties", {})
    required = schema.get("required", [])
    additional_allowed = schema.get("additionalProperties", False)

    for req_field in required:
        if req_field not in arguments:
            errors.append(f"missing required argument: {req_field}")

    for key, val in arguments.items():
        if key not in properties:
            if not additional_allowed:
                errors.append(f"unexpected argument not in schema: {key}")
            continue
        spec = properties[key]
        expected_type = spec.get("type")
        if expected_type in _JSON_TYPE_CHECKS and not _JSON_TYPE_CHECKS[expected_type](
            val
        ):
            errors.append(f"argument '{key}' must be of type {expected_type}")
        if "enum" in spec and val not in spec["enum"]:
            errors.append(f"argument '{key}' must be one of {spec['enum']}")
    return errors


class McpInvocationCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    tool_name: str = Field(..., min_length=2, max_length=128)
    tool_schema: dict[str, Any] = Field(...)
    arguments: dict[str, Any] = Field(default_factory=dict)
    capability_token: str = Field(..., min_length=12, max_length=256)
    requires_approval: bool = True
    stream: bool = False


class McpInvocationUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED"] | None = None
    arguments: dict[str, Any] | None = None


class McpApprovalRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    reviewer_note: str = Field(default="Approved via R37-F12", max_length=256)


class McpExecuteRequest(BaseModel):
    capability_token: str = Field(..., min_length=12, max_length=256)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "tool_name": row["tool_name"],
        "approval_state": row["approval_state"],
        "capability_token_hmac": row["capability_token_hmac"],
        "schema_fingerprint": row["schema_fingerprint"],
        "tool_schema": payload.get("tool_schema", {}),
        "arguments": payload.get("arguments", {}),
        "requires_approval": payload.get("requires_approval", True),
        "reviewer_note": payload.get("reviewer_note"),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f12_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F12 Typed MCP Server"])

    async def _create_invocation(
        request: Request, body: McpInvocationCreateRequest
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
            body.model_dump(exclude={"capability_token"}),
        )
        if blocked is not None:
            return blocked

        validation_errors = validate_tool_arguments(body.tool_schema, body.arguments)
        if validation_errors:
            return no_store_json(
                422,
                {
                    "error": "MCP_SCHEMA_VALIDATION_FAILED",
                    "feature_id": FEATURE_ID,
                    "details": validation_errors,
                },
            )

        secret = get_validated_signing_secret()
        token_hmac = hmac_sha256_hex(
            secret, f"{principal.tenant_id}:{body.tool_name}:{body.capability_token}"
        )
        schema_fp = sha256_hex(canonical_json(body.tool_schema))
        approval_state = (
            "PENDING_APPROVAL" if body.requires_approval else "AUTO_APPROVED"
        )

        payload = {
            "tool_name": body.tool_name,
            "tool_schema": body.tool_schema,
            "arguments": body.arguments,
            "requires_approval": body.requires_approval,
            "schema_fingerprint": schema_fp,
        }
        payload_json = canonical_json(payload)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_mcp_tool_invocations_f12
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

            rec_id = f"f12-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_mcp_tool_invocations_f12 (
                    id, tenant_id, idempotency_key, status,
                    tool_name, approval_state, capability_token_hmac, schema_fingerprint,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.tool_name,
                    approval_state,
                    token_hmac,
                    schema_fp,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_mcp_tool_invocations_f12 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "mcp.register_invocation",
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
                    "mcp.schema_validated",
                    {"tool_name": body.tool_name, "schema_fingerprint": schema_fp},
                ),
                ("r22.capability_bound", {"approval_state": approval_state}),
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

    async def _list_invocations(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_mcp_tool_invocations_f12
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

    @router.post("/api/v2/rj_metabase/mcp")
    async def create_invocation(
        request: Request, body: McpInvocationCreateRequest
    ) -> Any:
        return await _create_invocation(request, body)

    @router.post("/api/v2/rj_metabase/typed-mcp-server-tool-schema-contract")
    async def create_invocation_alias(
        request: Request, body: McpInvocationCreateRequest
    ) -> Any:
        return await _create_invocation(request, body)

    @router.get("/api/v2/rj_metabase/mcp")
    async def list_invocations(request: Request) -> Any:
        return await _list_invocations(request)

    @router.get("/api/v2/rj_metabase/typed-mcp-server-tool-schema-contract")
    async def list_invocations_alias(request: Request) -> Any:
        return await _list_invocations(request)

    @router.get("/api/v2/rj_metabase/mcp/{record_id}")
    async def get_invocation(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_mcp_tool_invocations_f12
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

    @router.patch("/api/v2/rj_metabase/mcp/{record_id}")
    async def update_invocation(
        record_id: str, request: Request, body: McpInvocationUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_mcp_tool_invocations_f12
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
            if body.arguments is not None:
                errs = validate_tool_arguments(payload["tool_schema"], body.arguments)
                if errs:
                    return no_store_json(
                        422,
                        {"error": "MCP_SCHEMA_VALIDATION_FAILED", "details": errs},
                    )
                payload["arguments"] = body.arguments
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
                UPDATE rj_metabase_mcp_tool_invocations_f12
                SET status = ?, payload_json = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_mcp_tool_invocations_f12 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/mcp/{record_id}/approve")
    async def approve_invocation(
        record_id: str, request: Request, body: McpApprovalRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_mcp_tool_invocations_f12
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
            if row["approval_state"] not in ("PENDING_APPROVAL", "AUTO_APPROVED"):
                return no_store_json(
                    409,
                    {
                        "error": "INVALID_APPROVAL_TRANSITION",
                        "current_state": row["approval_state"],
                    },
                )
            payload = json.loads(row["payload_json"])
            payload["reviewer_note"] = body.reviewer_note
            payload["approved_by"] = principal.actor_id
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
                UPDATE rj_metabase_mcp_tool_invocations_f12
                SET approval_state = 'APPROVED', payload_json = ?,
                    audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_mcp_tool_invocations_f12 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/mcp/{record_id}/execute")
    async def execute_invocation(
        record_id: str, request: Request, body: McpExecuteRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_mcp_tool_invocations_f12
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID}
                )
            if row["approval_state"] not in ("APPROVED", "AUTO_APPROVED"):
                return no_store_json(
                    409,
                    {
                        "error": "APPROVAL_REQUIRED",
                        "approval_state": row["approval_state"],
                    },
                )
            secret = get_validated_signing_secret()
            expected_msg = (
                f"{principal.tenant_id}:{row['tool_name']}:{body.capability_token}"
            )
            if not verify_hmac_sha256(
                secret, expected_msg, row["capability_token_hmac"]
            ):
                return no_store_json(
                    403,
                    {"error": "CAPABILITY_TOKEN_MISMATCH", "feature_id": FEATURE_ID},
                )
            now = utc_now_iso()
            new_version = int(row["version"]) + 1
            conn.execute(
                """
                UPDATE rj_metabase_mcp_tool_invocations_f12
                SET approval_state = 'EXECUTED', version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (new_version, now, record_id, principal.tenant_id),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_mcp_tool_invocations_f12 WHERE id = ?",
                (record_id,),
            ).fetchone()
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "executed": True,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(updated),
            },
        )

    @router.delete("/api/v2/rj_metabase/mcp/{record_id}")
    async def delete_invocation(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_mcp_tool_invocations_f12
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

    @router.get("/api/v2/rj_metabase/mcp/{record_id}/stream")
    async def stream_invocation(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_mcp_tool_invocations_f12
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
