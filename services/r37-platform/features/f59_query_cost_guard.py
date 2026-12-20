"""Feature 59 (R37-F59) — Query Cost-Guard & Warehouse Budgeter (4-layer production implementation)."""

from __future__ import annotations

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

FEATURE_ID = "R37-F59"
EVENT_TYPE = "com.strataiq.r37.query_cost_guard_warehouse_budgeter.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/query-cost-guard-warehouse-budgeter"


class QueryCostGuardCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    policy_slug: str = Field(..., min_length=3, max_length=96)
    warehouse_engine: Literal["snowflake", "bigquery", "clickhouse", "postgres"] = (
        "snowflake"
    )
    max_query_cost_usd: float = Field(default=25.0, ge=0.01, le=50.0)
    monthly_budget_usd: float = Field(default=5000.0, ge=10.0, le=1_000_000.0)
    hard_row_cap: int = Field(default=1_000_000, ge=100, le=50_000_000)
    timeout_seconds: int = Field(default=30, ge=1, le=300)
    stream: bool = False


class QueryCostGuardUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "ARCHIVED"] | None = None
    max_query_cost_usd: float | None = Field(default=None, ge=0.01, le=50.0)


class EvaluateCostRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    estimated_cost_usd: float = Field(..., ge=0.0, le=100_000.0)
    estimated_rows: int = Field(..., ge=0, le=10_000_000_000)
    has_cross_join: bool = False


def _row_to_record(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "policy_slug": row["policy_slug"],
        "warehouse_engine": row["warehouse_engine"],
        "max_query_cost_usd": float(row["max_query_cost_usd"]),
        "monthly_budget_usd": float(row["monthly_budget_usd"]),
        "hard_row_cap": int(row["hard_row_cap"]),
        "timeout_seconds": int(row["timeout_seconds"]),
        "spent_usd": float(row["spent_usd"]),
        "killed_count": int(row["killed_count"]),
        "guard_sha256": row["guard_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f59_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F59 Query Cost-Guard & Warehouse Budgeter"])

    async def _create_guard(request: Request, body: QueryCostGuardCreateRequest) -> Any:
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
            "warehouse_engine": body.warehouse_engine,
            "max_query_cost_usd": body.max_query_cost_usd,
            "monthly_budget_usd": body.monthly_budget_usd,
            "hard_row_cap": body.hard_row_cap,
            "timeout_seconds": body.timeout_seconds,
        }
        payload_json = canonical_json(payload)
        guard_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_query_cost_guards_f59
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

            rec_id = f"f59-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_query_cost_guards_f59 (
                    id, tenant_id, idempotency_key, status,
                    policy_slug, warehouse_engine, max_query_cost_usd,
                    monthly_budget_usd, hard_row_cap, timeout_seconds,
                    spent_usd, killed_count, guard_sha256, payload_json,
                    audit_checksum, schema_version, version, deleted_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, 0.0, 0, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.policy_slug,
                    body.warehouse_engine,
                    body.max_query_cost_usd,
                    body.monthly_budget_usd,
                    body.hard_row_cap,
                    body.timeout_seconds,
                    guard_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_query_cost_guards_f59 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "cost_guard.create",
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
                    "cost_guard.created",
                    {
                        "warehouse_engine": body.warehouse_engine,
                        "max_query_cost_usd": body.max_query_cost_usd,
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

    async def _list_guards(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_query_cost_guards_f59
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

    @router.post("/api/v2/rj_metabase/query-cost-guards")
    async def create_guard(request: Request, body: QueryCostGuardCreateRequest) -> Any:
        return await _create_guard(request, body)

    @router.post("/api/v2/rj_metabase/query-cost-guard-warehouse-budgeter")
    async def create_guard_alias(
        request: Request, body: QueryCostGuardCreateRequest
    ) -> Any:
        return await _create_guard(request, body)

    @router.get("/api/v2/rj_metabase/query-cost-guards")
    async def list_guards(request: Request) -> Any:
        return await _list_guards(request)

    @router.get("/api/v2/rj_metabase/query-cost-guard-warehouse-budgeter")
    async def list_guards_alias(request: Request) -> Any:
        return await _list_guards(request)

    @router.get("/api/v2/rj_metabase/query-cost-guards/{record_id}")
    async def get_guard(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_query_cost_guards_f59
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

    @router.patch("/api/v2/rj_metabase/query-cost-guards/{record_id}")
    async def update_guard(
        record_id: str, request: Request, body: QueryCostGuardUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_query_cost_guards_f59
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
            new_max = (
                body.max_query_cost_usd
                if body.max_query_cost_usd is not None
                else float(row["max_query_cost_usd"])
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
                UPDATE rj_metabase_query_cost_guards_f59
                SET status = ?, max_query_cost_usd = ?, audit_checksum = ?,
                    version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_max,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_query_cost_guards_f59 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/query-cost-guards/{record_id}/evaluate-cost")
    async def evaluate_cost(
        record_id: str, request: Request, body: EvaluateCostRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_query_cost_guards_f59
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
            max_cost = float(row["max_query_cost_usd"])
            budget = float(row["monthly_budget_usd"])
            spent = float(row["spent_usd"])
            row_cap = int(row["hard_row_cap"])
            reasons: list[str] = []
            if body.has_cross_join:
                reasons.append("CROSS_JOIN_BLOCKED")
            if body.estimated_cost_usd > max_cost:
                reasons.append("EXCEEDS_MAX_QUERY_COST")
            if spent + body.estimated_cost_usd > budget:
                reasons.append("EXCEEDS_MONTHLY_BUDGET")
            if body.estimated_rows > row_cap:
                reasons.append("EXCEEDS_HARD_ROW_CAP")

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
            if reasons:
                new_killed = int(row["killed_count"]) + 1
                conn.execute(
                    """
                    UPDATE rj_metabase_query_cost_guards_f59
                    SET killed_count = ?, audit_checksum = ?, version = ?, updated_at = ?
                    WHERE id = ? AND tenant_id = ?
                    """,
                    (
                        new_killed,
                        checksum,
                        new_version,
                        now,
                        record_id,
                        principal.tenant_id,
                    ),
                )
                updated = conn.execute(
                    "SELECT * FROM rj_metabase_query_cost_guards_f59 WHERE id = ?",
                    (record_id,),
                ).fetchone()
                return no_store_json(
                    403,
                    {
                        "error": "QUERY_COST_GUARD_KILLED",
                        "feature_id": FEATURE_ID,
                        "allowed": False,
                        "kill_switch_triggered": True,
                        "reasons": reasons,
                        "record": _row_to_record(updated),
                        "latency_ms": measure_ms(t0),
                    },
                )

            new_spent = round(spent + body.estimated_cost_usd, 4)
            conn.execute(
                """
                UPDATE rj_metabase_query_cost_guards_f59
                SET spent_usd = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_spent,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_query_cost_guards_f59 WHERE id = ?",
                (record_id,),
            ).fetchone()
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "allowed": True,
                "kill_switch_triggered": False,
                "remaining_budget_usd": round(budget - new_spent, 4),
                "record": _row_to_record(updated),
                "latency_ms": measure_ms(t0),
            },
        )

    @router.delete("/api/v2/rj_metabase/query-cost-guards/{record_id}")
    async def delete_guard(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_query_cost_guards_f59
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

    @router.get("/api/v2/rj_metabase/query-cost-guards/{record_id}/stream")
    async def stream_guard(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_query_cost_guards_f59
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
