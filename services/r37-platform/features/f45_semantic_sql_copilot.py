"""Feature 45 (R37-F45) — Grounded NL-to-Semantic-SQL Copilot (4-layer production implementation)."""

from __future__ import annotations

import json
import re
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

FEATURE_ID = "R37-F45"
EVENT_TYPE = "com.strataiq.r37.grounded_nl_to_semantic_sql_copilot.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/grounded-nl-to-semantic-sql-copilot"

IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
PROMPT_INJECT_RE = re.compile(
    r"(;|--|\b(?:DROP|DELETE|UNION\s+SELECT|INFORMATION_SCHEMA|PG_SHADOW)\b)",
    re.IGNORECASE,
)


def _compile_grounded_sql(
    prompt: str,
    model_namespace: str,
    allowed_metrics: list[str],
    allowed_dimensions: list[str],
) -> tuple[str, bool, list[str], str]:
    lower = prompt.lower()
    matched_metrics = [
        m
        for m in allowed_metrics
        if m.lower().replace("_", " ") in lower or m.lower() in lower
    ]
    if not matched_metrics:
        matched_metrics = [allowed_metrics[0]]
    matched_dims = [d for d in allowed_dimensions if d.lower() in lower]
    needs_clarification = len(matched_metrics) > 1
    chosen_metric = matched_metrics[0]
    dim_clause = f", {', '.join(matched_dims)}" if matched_dims else ""
    group_clause = f" GROUP BY {', '.join(matched_dims)}" if matched_dims else ""
    sql = (
        f"SELECT metric('{chosen_metric}') AS {chosen_metric}{dim_clause} "
        f"FROM semantic.{model_namespace} "
        f"WHERE tenant_id = :r22_tenant_id{group_clause} LIMIT 1000"
    )
    return chosen_metric, needs_clarification, matched_metrics, sql


class SemanticCopilotCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    model_namespace: str = Field(..., min_length=2, max_length=64)
    prompt: str = Field(..., min_length=5, max_length=1000)
    allowed_metrics: list[str] = Field(..., min_length=1, max_length=20)
    allowed_dimensions: list[str] = Field(default_factory=list, max_length=20)
    send_raw_rows: Literal[False] = False
    stream: bool = False

    @field_validator("model_namespace")
    @classmethod
    def _check_ns(cls, v: str) -> str:
        if not IDENT_RE.match(v):
            raise ValueError("model_namespace must be a valid identifier")
        return v

    @field_validator("prompt")
    @classmethod
    def _check_prompt(cls, v: str) -> str:
        if PROMPT_INJECT_RE.search(v):
            raise ValueError("prompt injection or raw SQL exfiltration token blocked")
        return v

    @field_validator("allowed_metrics", "allowed_dimensions")
    @classmethod
    def _check_idents(cls, items: list[str]) -> list[str]:
        cleaned = sorted({i.strip() for i in items if i.strip()})
        for item in cleaned:
            if not IDENT_RE.match(item):
                raise ValueError(f"invalid semantic identifier: {item}")
        return cleaned


class SemanticCopilotUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "APPROVED", "ARCHIVED"] | None = None


class CompileSemanticRequest(BaseModel):
    prompt: str = Field(..., min_length=5, max_length=1000)

    @field_validator("prompt")
    @classmethod
    def _check_prompt(cls, v: str) -> str:
        if PROMPT_INJECT_RE.search(v):
            raise ValueError("prompt injection or raw SQL exfiltration token blocked")
        return v


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "model_namespace": row["model_namespace"],
        "selected_metric": row["selected_metric"],
        "needs_clarification": bool(row["needs_clarification"]),
        "clarification_choices": payload.get("matched_metrics", []),
        "compiled_sql": row["compiled_sql"],
        "allowed_metrics": payload.get("allowed_metrics", []),
        "allowed_dimensions": payload.get("allowed_dimensions", []),
        "raw_rows_sent": False,
        "plan_sha256": row["plan_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f45_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F45 Grounded NL-to-Semantic-SQL Copilot"])

    async def _create_plan(request: Request, body: SemanticCopilotCreateRequest) -> Any:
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

        selected_metric, needs_clarif, matched_metrics, compiled_sql = (
            _compile_grounded_sql(
                body.prompt,
                body.model_namespace,
                body.allowed_metrics,
                body.allowed_dimensions,
            )
        )
        payload = {
            "model_namespace": body.model_namespace,
            "prompt": body.prompt,
            "allowed_metrics": body.allowed_metrics,
            "allowed_dimensions": body.allowed_dimensions,
            "matched_metrics": matched_metrics,
            "compiled_sql": compiled_sql,
        }
        payload_json = canonical_json(payload)
        plan_sha = sha256_hex(payload_json)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_semantic_sql_copilot_f45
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

            rec_id = f"f45-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_semantic_sql_copilot_f45 (
                    id, tenant_id, idempotency_key, status,
                    model_namespace, selected_metric, needs_clarification,
                    compiled_sql, plan_sha256, payload_json, audit_checksum,
                    schema_version, version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.model_namespace,
                    selected_metric,
                    1 if needs_clarif else 0,
                    compiled_sql,
                    plan_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_semantic_sql_copilot_f45 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "copilot.compile_semantic_sql",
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
                    "copilot.compiled",
                    {
                        "selected_metric": selected_metric,
                        "needs_clarification": needs_clarif,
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

    async def _list_plans(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_semantic_sql_copilot_f45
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

    @router.post("/api/v2/rj_metabase/semantic-sql-copilot")
    async def create_plan(request: Request, body: SemanticCopilotCreateRequest) -> Any:
        return await _create_plan(request, body)

    @router.post("/api/v2/rj_metabase/grounded-nl-to-semantic-sql-copilot")
    async def create_plan_alias(
        request: Request, body: SemanticCopilotCreateRequest
    ) -> Any:
        return await _create_plan(request, body)

    @router.get("/api/v2/rj_metabase/semantic-sql-copilot")
    async def list_plans(request: Request) -> Any:
        return await _list_plans(request)

    @router.get("/api/v2/rj_metabase/grounded-nl-to-semantic-sql-copilot")
    async def list_plans_alias(request: Request) -> Any:
        return await _list_plans(request)

    @router.get("/api/v2/rj_metabase/semantic-sql-copilot/{record_id}")
    async def get_plan(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_semantic_sql_copilot_f45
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

    @router.patch("/api/v2/rj_metabase/semantic-sql-copilot/{record_id}")
    async def update_plan(
        record_id: str, request: Request, body: SemanticCopilotUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_semantic_sql_copilot_f45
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
                UPDATE rj_metabase_semantic_sql_copilot_f45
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
                "SELECT * FROM rj_metabase_semantic_sql_copilot_f45 WHERE id = ?",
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

    @router.post(
        "/api/v2/rj_metabase/semantic-sql-copilot/{record_id}/compile-semantic-sql"
    )
    async def compile_semantic_sql(
        record_id: str, request: Request, body: CompileSemanticRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_semantic_sql_copilot_f45
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        payload = json.loads(row["payload_json"])
        selected, needs_clarif, matched, compiled = _compile_grounded_sql(
            body.prompt,
            row["model_namespace"],
            payload.get("allowed_metrics", ["arr_usd"]),
            payload.get("allowed_dimensions", []),
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "selected_metric": selected,
                "needs_clarification": needs_clarif,
                "clarification_choices": matched,
                "compiled_sql": compiled,
                "raw_rows_sent": False,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.delete("/api/v2/rj_metabase/semantic-sql-copilot/{record_id}")
    async def delete_plan(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_semantic_sql_copilot_f45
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

    @router.get("/api/v2/rj_metabase/semantic-sql-copilot/{record_id}/stream")
    async def stream_plan(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_semantic_sql_copilot_f45
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
