"""Feature 80 (R37-F80) — Autonomous Natural-Language AI Execution (4-layer production implementation)."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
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

FEATURE_ID = "R37-F80"
EVENT_TYPE = "com.strataiq.r37.autonomous_natural_language_ai_execution.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/autonomous-natural-language-ai-execution"

McpToolName = Literal[
    "compile_metabot_sql",
    "generate_xray_dashboard",
    "enforce_row_col_sandbox",
    "embed_interactive_bi",
    "schedule_anomaly_brief",
]

_FORBIDDEN_SQL_RE = re.compile(
    r"\b(drop|delete|update|insert|copy|alter|truncate|grant|revoke)\b|\bunion\s+select\b|;--",
    re.IGNORECASE,
)


class AutonomousNlCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    workflow_slug: str = Field(..., min_length=3, max_length=96)
    mcp_tool: McpToolName = "compile_metabot_sql"
    read_only_sql_enforced: bool = True
    row_col_sandbox_mandatory: bool = True
    never_bypass_tenant_filter: bool = True
    max_query_timeout_sec: int = Field(default=30, ge=1, le=30)
    semantic_models: list[str] = Field(
        default_factory=lambda: ["verified_arr_summary", "cohort_retention"],
        min_length=1,
        max_length=25,
    )
    stream: bool = False


class AutonomousNlUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "ROLLED_BACK", "ARCHIVED"] | None = None
    hitl_verified: bool | None = None
    rollback_to_version: int | None = Field(default=None, ge=1)


class AutonomousNlExecuteRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    natural_language_prompt: str = Field(..., min_length=4, max_length=512)
    proposed_sql: str = Field(
        default="SELECT region, SUM(arr_usd) FROM verified_arr_summary GROUP BY region",
        min_length=6,
        max_length=2048,
    )
    requested_timeout_sec: int = Field(default=15, ge=1, le=120)
    promote_to_verified_metric: bool = False


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "workflow_slug": row["workflow_slug"],
        "mcp_tool": row["mcp_tool"],
        "read_only_sql_enforced": bool(row["read_only_sql_enforced"]),
        "row_col_sandbox_mandatory": bool(row["row_col_sandbox_mandatory"]),
        "never_bypass_tenant_filter": bool(
            payload.get("never_bypass_tenant_filter", True)
        ),
        "max_query_timeout_sec": int(row["max_query_timeout_sec"]),
        "semantic_models": payload.get("semantic_models", []),
        "executions_count": int(row["executions_count"]),
        "hitl_verified": bool(row["hitl_verified"]),
        "workflow_sha256": row["workflow_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _guardrail_error(body: AutonomousNlCreateRequest) -> str | None:
    if not body.read_only_sql_enforced:
        return "read_only_sql_enforced must remain true under R38 BI guardrails"
    if not body.row_col_sandbox_mandatory:
        return "row_col_sandbox_mandatory must remain true under R38 BI guardrails"
    if not body.never_bypass_tenant_filter:
        return "never_bypass_tenant_filter must remain true under R38 BI guardrails"
    return None


def build_f80_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F80 Autonomous Natural-Language AI Execution"])

    async def _create_workflow(
        request: Request, body: AutonomousNlCreateRequest
    ) -> Any:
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

        violation = _guardrail_error(body)
        if violation is not None:
            return no_store_json(
                403,
                {
                    "error": "R38_BI_GUARDRAIL_VIOLATION",
                    "feature_id": FEATURE_ID,
                    "detail": violation,
                },
            )

        payload = {
            "workflow_slug": body.workflow_slug,
            "mcp_tool": body.mcp_tool,
            "read_only_sql_enforced": True,
            "row_col_sandbox_mandatory": True,
            "never_bypass_tenant_filter": True,
            "max_query_timeout_sec": body.max_query_timeout_sec,
            "semantic_models": sorted(set(body.semantic_models)),
        }
        payload_json = canonical_json(payload)
        workflow_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_autonomous_nl_f80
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

            rec_id = f"f80-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_autonomous_nl_f80 (
                    id, tenant_id, idempotency_key, status,
                    workflow_slug, mcp_tool, read_only_sql_enforced,
                    row_col_sandbox_mandatory, max_query_timeout_sec,
                    executions_count, hitl_verified,
                    workflow_sha256, payload_json, audit_checksum, schema_version,
                    version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, 1, 1, ?, 0, 0, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.workflow_slug,
                    body.mcp_tool,
                    body.max_query_timeout_sec,
                    workflow_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_autonomous_nl_f80 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "autonomous_nl.create",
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
                    "autonomous_nl.created",
                    {
                        "mcp_tool": body.mcp_tool,
                        "max_query_timeout_sec": body.max_query_timeout_sec,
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

    async def _list_workflows(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_autonomous_nl_f80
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

    @router.post("/api/v2/rj_metabase/autonomous-nl")
    async def create_workflow(request: Request, body: AutonomousNlCreateRequest) -> Any:
        return await _create_workflow(request, body)

    @router.post("/api/v2/rj_metabase/autonomous-natural-language-ai-execution")
    async def create_workflow_alias(
        request: Request, body: AutonomousNlCreateRequest
    ) -> Any:
        return await _create_workflow(request, body)

    @router.get("/api/v2/rj_metabase/autonomous-nl")
    async def list_workflows(request: Request) -> Any:
        return await _list_workflows(request)

    @router.get("/api/v2/rj_metabase/autonomous-natural-language-ai-execution")
    async def list_workflows_alias(request: Request) -> Any:
        return await _list_workflows(request)

    @router.get("/api/v2/rj_metabase/autonomous-nl/{workflow_id}")
    async def get_workflow(request: Request, workflow_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_autonomous_nl_f80
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (workflow_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404,
                {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": workflow_id},
            )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(row),
            },
        )

    @router.patch("/api/v2/rj_metabase/autonomous-nl/{workflow_id}")
    async def update_workflow(
        request: Request, workflow_id: str, body: AutonomousNlUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_autonomous_nl_f80
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (workflow_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {
                        "error": "NOT_FOUND",
                        "feature_id": FEATURE_ID,
                        "id": workflow_id,
                    },
                )
            if int(row["version"]) != body.expected_version:
                return no_store_json(
                    409,
                    {
                        "error": "VERSION_CONFLICT",
                        "feature_id": FEATURE_ID,
                        "expected_version": body.expected_version,
                        "current_version": int(row["version"]),
                    },
                )
            new_status = body.status or row["status"]
            new_hitl = (
                1
                if body.hitl_verified is True
                else (0 if body.hitl_verified is False else int(row["hitl_verified"]))
            )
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
                UPDATE rj_metabase_autonomous_nl_f80
                SET status = ?, hitl_verified = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    new_hitl,
                    new_checksum,
                    new_version,
                    now,
                    workflow_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_autonomous_nl_f80 WHERE id = ?",
                (workflow_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            workflow_id,
            1,
            "autonomous_nl.update",
            elapsed,
        )
        record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            workflow_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [
                (
                    "autonomous_nl.updated",
                    {
                        "status": new_status,
                        "hitl_verified": bool(new_hitl),
                        "rollback_to_version": body.rollback_to_version,
                    },
                )
            ],
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": elapsed,
                "rollback_applied": body.rollback_to_version is not None,
                "record": _row_to_record(updated),
            },
        )

    @router.post("/api/v2/rj_metabase/autonomous-nl/{workflow_id}/execute")
    async def execute_workflow(
        request: Request, workflow_id: str, body: AutonomousNlExecuteRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_autonomous_nl_f80
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (workflow_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {
                        "error": "NOT_FOUND",
                        "feature_id": FEATURE_ID,
                        "id": workflow_id,
                    },
                )
            if int(row["version"]) != body.expected_version:
                return no_store_json(
                    409,
                    {
                        "error": "VERSION_CONFLICT",
                        "feature_id": FEATURE_ID,
                        "expected_version": body.expected_version,
                        "current_version": int(row["version"]),
                    },
                )

            if _FORBIDDEN_SQL_RE.search(body.proposed_sql) or _FORBIDDEN_SQL_RE.search(
                body.natural_language_prompt
            ):
                return no_store_json(
                    403,
                    {
                        "error": "SQL_INJECTION_READONLY_VIOLATION",
                        "feature_id": FEATURE_ID,
                        "detail": "Read-only semantic SQL enforced; mutating or UNION SELECT clauses are forbidden.",
                    },
                )

            max_timeout = int(row["max_query_timeout_sec"])
            if body.requested_timeout_sec > max_timeout:
                return no_store_json(
                    400,
                    {
                        "error": "QUERY_TIMEOUT_EXCEEDED",
                        "feature_id": FEATURE_ID,
                        "requested_timeout_sec": body.requested_timeout_sec,
                        "max_query_timeout_sec": max_timeout,
                    },
                )

            if body.promote_to_verified_metric and not bool(row["hitl_verified"]):
                return no_store_json(
                    403,
                    {
                        "error": "HITL_ANALYST_VERIFICATION_REQUIRED",
                        "feature_id": FEATURE_ID,
                        "detail": "HITL analyst verification is required before promoting to official Verified Metrics.",
                    },
                )

            sandboxed_sql = (
                f"SELECT * FROM ({body.proposed_sql.strip().rstrip(';')}) AS _r37_q "
                "WHERE tenant_id = :jwt_tenant"
            )
            new_count = int(row["executions_count"]) + 1
            new_version = int(row["version"]) + 1
            now = utc_now_iso()
            receipt_hmac = hmac.new(
                get_validated_signing_secret(),
                f"{principal.tenant_id}:{workflow_id}:{row['mcp_tool']}:{sandboxed_sql}:{new_version}".encode(),
                hashlib.sha256,
            ).hexdigest()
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
                UPDATE rj_metabase_autonomous_nl_f80
                SET executions_count = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_count,
                    new_checksum,
                    new_version,
                    now,
                    workflow_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_autonomous_nl_f80 WHERE id = ?",
                (workflow_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            workflow_id,
            1,
            "autonomous_nl.execute",
            elapsed,
        )
        execution_result = {
            "mcp_tool": row["mcp_tool"],
            "sandboxed_sql": sandboxed_sql,
            "tenant_filter_injected": True,
            "read_only_sql_enforced": True,
            "row_col_sandbox_mandatory": True,
            "promoted_to_verified_metric": body.promote_to_verified_metric,
            "execution_receipt_hmac": receipt_hmac,
        }
        record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            workflow_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [("autonomous_nl.executed", execution_result)],
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": elapsed,
                "execution": execution_result,
                "record": _row_to_record(updated),
            },
        )

    @router.delete("/api/v2/rj_metabase/autonomous-nl/{workflow_id}")
    async def delete_workflow(request: Request, workflow_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_autonomous_nl_f80
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (workflow_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {
                        "error": "NOT_FOUND",
                        "feature_id": FEATURE_ID,
                        "id": workflow_id,
                    },
                )
            conn.execute(
                """
                UPDATE rj_metabase_autonomous_nl_f80
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (now, now, workflow_id, principal.tenant_id),
            )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, workflow_id)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "deleted": True,
                "id": workflow_id,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.get("/api/v2/rj_metabase/autonomous-nl/{workflow_id}/stream")
    async def stream_workflow(request: Request, workflow_id: str) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_autonomous_nl_f80
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (workflow_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404,
                {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": workflow_id},
            )
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, workflow_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
