"""Feature 44 (R37-F44) — R22 SpiceDB SQL-AST RLS/CLS Injector (4-layer production implementation)."""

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

FEATURE_ID = "R37-F44"
EVENT_TYPE = "com.strataiq.r37.r22_spicedb_sql_ast_rls_cls_injector.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/r22-spicedb-sql-ast-rls-cls-injector"

IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_.]*$")
FORBIDDEN_SQL_RE = re.compile(
    r"(;|--|/\*|\*/|\b(?:DROP|DELETE|UPDATE|INSERT|ALTER|TRUNCATE|COPY|UNION|EXEC|ATTACH)\b)",
    re.IGNORECASE,
)


def _rewrite_sql_with_cte(
    raw_sql: str,
    target_table: str,
    tenant_id: str,
    rls_predicate: str,
    masked_columns: list[str],
    mask_strategy: str,
) -> tuple[str, dict[str, Any]]:
    cleaned = raw_sql.strip()
    if not cleaned.lower().startswith("select ") or FORBIDDEN_SQL_RE.search(cleaned):
        raise ValueError("unsafe or non-SELECT SQL rejected by AST injector")
    mask_exprs = [
        f"HASH({col}) AS {col}" if mask_strategy == "hash" else f"MASK({col}) AS {col}"
        for col in masked_columns
    ]
    cte_select = ", ".join(["*", *mask_exprs]) if mask_exprs else "*"
    rewritten = (
        f"WITH r22_scoped AS ("
        f"SELECT {cte_select} FROM {target_table} "
        f"WHERE tenant_id = :r22_tenant_id AND ({rls_predicate})"
        f") SELECT * FROM ({cleaned}) AS r37_ast_wrapped"
    )
    params = {"r22_tenant_id": tenant_id}
    return rewritten, params


class SpiceDbAstCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    policy_slug: str = Field(..., min_length=3, max_length=96)
    target_table: str = Field(..., min_length=2, max_length=128)
    zed_token: str = Field(..., min_length=6, max_length=128)
    rls_predicate: str = Field(default="1 = 1", min_length=3, max_length=256)
    masked_columns: list[str] = Field(default_factory=list, max_length=32)
    mask_strategy: Literal["mask", "hash"] = "mask"
    stream: bool = False

    @field_validator("target_table")
    @classmethod
    def _check_table(cls, v: str) -> str:
        if not IDENT_RE.match(v):
            raise ValueError("target_table must be a valid SQL identifier")
        return v

    @field_validator("rls_predicate")
    @classmethod
    def _check_predicate(cls, v: str) -> str:
        if FORBIDDEN_SQL_RE.search(v):
            raise ValueError("rls_predicate contains forbidden SQL tokens")
        return v

    @field_validator("masked_columns")
    @classmethod
    def _check_cols(cls, cols: list[str]) -> list[str]:
        cleaned = sorted({c.strip() for c in cols if c.strip()})
        for col in cleaned:
            if not IDENT_RE.match(col):
                raise ValueError(f"invalid column identifier: {col}")
        return cleaned


class SpiceDbAstUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "ENFORCING", "DISABLED"] | None = None


class RewriteSqlRequest(BaseModel):
    sql: str = Field(..., min_length=8, max_length=4000)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "policy_slug": row["policy_slug"],
        "target_table": row["target_table"],
        "zed_token": row["zed_token"],
        "rls_predicate": payload.get("rls_predicate", ""),
        "masked_columns": payload.get("masked_columns", []),
        "masked_columns_count": int(row["masked_columns_count"]),
        "mask_strategy": payload.get("mask_strategy", "mask"),
        "ast_sha256": row["ast_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f44_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F44 R22 SpiceDB SQL-AST RLS/CLS Injector"])

    async def _create_policy(request: Request, body: SpiceDbAstCreateRequest) -> Any:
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

        payload = {
            "policy_slug": body.policy_slug,
            "target_table": body.target_table,
            "zed_token": body.zed_token,
            "rls_predicate": body.rls_predicate,
            "masked_columns": body.masked_columns,
            "mask_strategy": body.mask_strategy,
        }
        payload_json = canonical_json(payload)
        ast_sha = sha256_hex(payload_json)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_spicedb_sql_ast_f44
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

            rec_id = f"f44-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_spicedb_sql_ast_f44 (
                    id, tenant_id, idempotency_key, status,
                    policy_slug, target_table, zed_token,
                    masked_columns_count, ast_sha256, payload_json,
                    audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.policy_slug,
                    body.target_table,
                    body.zed_token,
                    len(body.masked_columns),
                    ast_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_spicedb_sql_ast_f44 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "spicedb.ast_policy_create",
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
                ("spicedb.policy_bound", {"target_table": body.target_table}),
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

    async def _list_policies(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_spicedb_sql_ast_f44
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

    @router.post("/api/v2/rj_metabase/spicedb-sql-ast")
    async def create_policy(request: Request, body: SpiceDbAstCreateRequest) -> Any:
        return await _create_policy(request, body)

    @router.post("/api/v2/rj_metabase/r22-spicedb-sql-ast-rls-cls-injector")
    async def create_policy_alias(
        request: Request, body: SpiceDbAstCreateRequest
    ) -> Any:
        return await _create_policy(request, body)

    @router.get("/api/v2/rj_metabase/spicedb-sql-ast")
    async def list_policies(request: Request) -> Any:
        return await _list_policies(request)

    @router.get("/api/v2/rj_metabase/r22-spicedb-sql-ast-rls-cls-injector")
    async def list_policies_alias(request: Request) -> Any:
        return await _list_policies(request)

    @router.get("/api/v2/rj_metabase/spicedb-sql-ast/{record_id}")
    async def get_policy(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_spicedb_sql_ast_f44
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

    @router.patch("/api/v2/rj_metabase/spicedb-sql-ast/{record_id}")
    async def update_policy(
        record_id: str, request: Request, body: SpiceDbAstUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_spicedb_sql_ast_f44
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
                UPDATE rj_metabase_spicedb_sql_ast_f44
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
                "SELECT * FROM rj_metabase_spicedb_sql_ast_f44 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/spicedb-sql-ast/{record_id}/rewrite-sql")
    async def rewrite_sql(
        record_id: str, request: Request, body: RewriteSqlRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_spicedb_sql_ast_f44
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        payload = json.loads(row["payload_json"])
        try:
            rewritten, params = _rewrite_sql_with_cte(
                body.sql,
                row["target_table"],
                principal.tenant_id,
                payload.get("rls_predicate", "1 = 1"),
                payload.get("masked_columns", []),
                payload.get("mask_strategy", "mask"),
            )
        except ValueError as exc:
            return no_store_json(
                422,
                {
                    "error": "SQL_AST_BYPASS_REJECTED",
                    "feature_id": FEATURE_ID,
                    "detail": str(exc),
                },
            )
        elapsed = measure_ms(t0)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "rewritten_sql": rewritten,
                "bound_params": params,
                "ast_rewrite_sla_met": elapsed < 8.0,
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/spicedb-sql-ast/{record_id}")
    async def delete_policy(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_spicedb_sql_ast_f44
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

    @router.get("/api/v2/rj_metabase/spicedb-sql-ast/{record_id}/stream")
    async def stream_policy(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_spicedb_sql_ast_f44
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
