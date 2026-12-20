"""Feature 61 (R37-F61) — MCP Governed BI & Semantic Analyst (4-layer production implementation)."""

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

FEATURE_ID = "R37-F61"
EVENT_TYPE = "com.strataiq.r37.mcp_governed_bi_semantic_analyst.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/mcp-governed-bi-semantic-analyst"
CANONICAL_MCP_TOOLS = {
    "list_metrics",
    "describe_metric",
    "query_metric",
    "list_dashboards",
    "explain_variance",
    "check_lineage",
    "get_kpi_summary",
    "preview_filter",
}


class McpGovernedBiCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    server_slug: str = Field(..., min_length=3, max_length=96)
    allowed_tools: list[str] = Field(..., min_length=1, max_length=8)
    semantic_models: list[str] = Field(..., min_length=1, max_length=32)
    max_rows: int = Field(default=1000, ge=1, le=10000)
    oauth_client_secret: str | None = Field(default=None, min_length=12, max_length=256)
    stream: bool = False

    @field_validator("allowed_tools")
    @classmethod
    def _check_tools(cls, tools: list[str]) -> list[str]:
        cleaned = sorted({t.strip() for t in tools if t.strip()})
        if not cleaned:
            raise ValueError("allowed_tools must not be empty")
        for tool in cleaned:
            if tool not in CANONICAL_MCP_TOOLS:
                raise ValueError(f"unsupported MCP BI tool: {tool}")
        return cleaned


class McpGovernedBiUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "REVOKED"] | None = None
    max_rows: int | None = Field(default=None, ge=1, le=10000)


class InvokeMcpToolRequest(BaseModel):
    tool_name: str = Field(..., min_length=2, max_length=64)
    semantic_model: str = Field(..., min_length=2, max_length=96)
    raw_sql: str | None = None


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "server_slug": row["server_slug"],
        "allowed_tools": payload.get("allowed_tools", []),
        "semantic_models": payload.get("semantic_models", []),
        "max_rows": int(row["max_rows"]),
        "oauth_secret_sealed": bool(row["sealed_oauth_secret_ct"]),
        "mcp_sha256": row["mcp_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f61_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F61 MCP Governed BI & Semantic Analyst"])

    async def _create_server(request: Request, body: McpGovernedBiCreateRequest) -> Any:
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
            body.model_dump(exclude={"oauth_client_secret"}),
        )
        if blocked is not None:
            return blocked

        payload = {
            "server_slug": body.server_slug,
            "allowed_tools": body.allowed_tools,
            "semantic_models": sorted(
                {m.strip() for m in body.semantic_models if m.strip()}
            ),
            "max_rows": body.max_rows,
        }
        payload_json = canonical_json(payload)
        secret = get_validated_signing_secret()
        sealed_sec = (
            encrypt_aes_gcm(secret, body.oauth_client_secret)
            if body.oauth_client_secret
            else ""
        )
        mcp_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_mcp_governed_bi_f61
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

            rec_id = f"f61-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_mcp_governed_bi_f61 (
                    id, tenant_id, idempotency_key, status,
                    server_slug, max_rows, sealed_oauth_secret_ct,
                    mcp_sha256, payload_json, audit_checksum,
                    schema_version, version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.server_slug,
                    body.max_rows,
                    sealed_sec,
                    mcp_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_mcp_governed_bi_f61 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            len(body.allowed_tools),
            "mcp.register_server",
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
                    "mcp.server_registered",
                    {
                        "server_slug": body.server_slug,
                        "tool_count": len(body.allowed_tools),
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

    async def _list_servers(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_mcp_governed_bi_f61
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

    @router.post("/api/v2/rj_metabase/mcp-governed-bi")
    async def create_server(request: Request, body: McpGovernedBiCreateRequest) -> Any:
        return await _create_server(request, body)

    @router.post("/api/v2/rj_metabase/mcp-governed-bi-semantic-analyst")
    async def create_server_alias(
        request: Request, body: McpGovernedBiCreateRequest
    ) -> Any:
        return await _create_server(request, body)

    @router.get("/api/v2/rj_metabase/mcp-governed-bi")
    async def list_servers(request: Request) -> Any:
        return await _list_servers(request)

    @router.get("/api/v2/rj_metabase/mcp-governed-bi-semantic-analyst")
    async def list_servers_alias(request: Request) -> Any:
        return await _list_servers(request)

    @router.get("/api/v2/rj_metabase/mcp-governed-bi/{record_id}")
    async def get_server(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_mcp_governed_bi_f61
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

    @router.patch("/api/v2/rj_metabase/mcp-governed-bi/{record_id}")
    async def update_server(
        record_id: str, request: Request, body: McpGovernedBiUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_mcp_governed_bi_f61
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
            new_rows = (
                body.max_rows if body.max_rows is not None else int(row["max_rows"])
            )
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
                UPDATE rj_metabase_mcp_governed_bi_f61
                SET status = ?, max_rows = ?, audit_checksum = ?,
                    version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_rows,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_mcp_governed_bi_f61 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/mcp-governed-bi/{record_id}/invoke-tool")
    async def invoke_tool(
        record_id: str, request: Request, body: InvokeMcpToolRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_mcp_governed_bi_f61
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        payload = json.loads(row["payload_json"])
        if (
            body.raw_sql is not None
            or body.tool_name not in payload.get("allowed_tools", [])
            or body.semantic_model not in payload.get("semantic_models", [])
        ):
            return no_store_json(
                403,
                {
                    "error": "SEMANTIC_AST_LOCK_VIOLATION",
                    "feature_id": FEATURE_ID,
                    "raw_sql_rejected": body.raw_sql is not None,
                },
            )
        max_rows = int(row["max_rows"])
        compiled = (
            f"SELECT * FROM semantic.{body.semantic_model} "
            f"WHERE tenant_id = :tenant_id LIMIT {max_rows}"
        )
        elapsed = measure_ms(t0)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "tool_name": body.tool_name,
                "semantic_model": body.semantic_model,
                "rls_tenant_injected": True,
                "row_cap": max_rows,
                "compiled_semantic_query": compiled,
                "mcp_sla_met": elapsed < 200.0,
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/mcp-governed-bi/{record_id}")
    async def delete_server(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_mcp_governed_bi_f61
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

    @router.get("/api/v2/rj_metabase/mcp-governed-bi/{record_id}/stream")
    async def stream_server(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_mcp_governed_bi_f61
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
