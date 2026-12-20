"""Feature 47 (R37-F47) — R07 ClickHouse Live Funnel & Cohort BI (4-layer production implementation)."""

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

FEATURE_ID = "R37-F47"
EVENT_TYPE = "com.strataiq.r37.r07_clickhouse_live_funnel_cohort_bi.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/r07-clickhouse-live-funnel-cohort-bi"


class FunnelCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    funnel_name: str = Field(..., min_length=3, max_length=96)
    cohort_key: str = Field(..., min_length=2, max_length=64)
    funnel_steps: list[str] = Field(..., min_length=2, max_length=12)
    r20_arr_join_column: str = Field(default="account_id", min_length=2, max_length=64)
    use_materialized_view: bool = True
    max_scan_rows: int = Field(default=100_000_000, ge=1_000, le=100_000_000)
    clickhouse_dsn_secret: str | None = Field(
        default=None, min_length=12, max_length=256
    )
    stream: bool = False

    @field_validator("funnel_steps")
    @classmethod
    def _check_steps(cls, steps: list[str]) -> list[str]:
        cleaned = [s.strip() for s in steps if s.strip()]
        if len(cleaned) < 2 or len(set(cleaned)) != len(cleaned):
            raise ValueError("funnel_steps must have >= 2 distinct ordered steps")
        return cleaned


class FunnelUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "WARMING", "ARCHIVED"] | None = None


class ComputeFunnelRequest(BaseModel):
    step_counts: list[int] = Field(..., min_length=2, max_length=12)
    cohort_arr_usd: float = Field(..., ge=0.0)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "funnel_name": row["funnel_name"],
        "cohort_key": row["cohort_key"],
        "funnel_steps": payload.get("funnel_steps", []),
        "step_count": int(row["step_count"]),
        "r20_arr_join_column": payload.get("r20_arr_join_column", "account_id"),
        "use_materialized_view": bool(payload.get("use_materialized_view", True)),
        "max_scan_rows": int(row["max_scan_rows"]),
        "dsn_secret_sealed": bool(row["sealed_dsn_secret_ct"]),
        "funnel_sha256": row["funnel_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f47_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F47 R07 ClickHouse Live Funnel & Cohort BI"])

    async def _create_funnel(request: Request, body: FunnelCreateRequest) -> Any:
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
            body.model_dump(exclude={"clickhouse_dsn_secret"}),
        )
        if blocked is not None:
            return blocked

        payload = {
            "funnel_name": body.funnel_name,
            "cohort_key": body.cohort_key,
            "funnel_steps": body.funnel_steps,
            "r20_arr_join_column": body.r20_arr_join_column,
            "use_materialized_view": body.use_materialized_view,
            "max_scan_rows": body.max_scan_rows,
        }
        payload_json = canonical_json(payload)
        funnel_sha = sha256_hex(payload_json)
        secret = get_validated_signing_secret()
        sealed_dsn = (
            encrypt_aes_gcm(secret, body.clickhouse_dsn_secret)
            if body.clickhouse_dsn_secret
            else ""
        )

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_clickhouse_funnels_f47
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

            rec_id = f"f47-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_clickhouse_funnels_f47 (
                    id, tenant_id, idempotency_key, status,
                    funnel_name, cohort_key, step_count, max_scan_rows,
                    sealed_dsn_secret_ct, funnel_sha256, payload_json,
                    audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.funnel_name,
                    body.cohort_key,
                    len(body.funnel_steps),
                    body.max_scan_rows,
                    sealed_dsn,
                    funnel_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_clickhouse_funnels_f47 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            len(body.funnel_steps),
            "clickhouse.funnel_create",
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
                ("funnel.registered", {"step_count": len(body.funnel_steps)}),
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

    async def _list_funnels(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_clickhouse_funnels_f47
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

    @router.post("/api/v2/rj_metabase/clickhouse-funnels")
    async def create_funnel(request: Request, body: FunnelCreateRequest) -> Any:
        return await _create_funnel(request, body)

    @router.post("/api/v2/rj_metabase/r07-clickhouse-live-funnel-cohort-bi")
    async def create_funnel_alias(request: Request, body: FunnelCreateRequest) -> Any:
        return await _create_funnel(request, body)

    @router.get("/api/v2/rj_metabase/clickhouse-funnels")
    async def list_funnels(request: Request) -> Any:
        return await _list_funnels(request)

    @router.get("/api/v2/rj_metabase/r07-clickhouse-live-funnel-cohort-bi")
    async def list_funnels_alias(request: Request) -> Any:
        return await _list_funnels(request)

    @router.get("/api/v2/rj_metabase/clickhouse-funnels/{record_id}")
    async def get_funnel(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_clickhouse_funnels_f47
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

    @router.patch("/api/v2/rj_metabase/clickhouse-funnels/{record_id}")
    async def update_funnel(
        record_id: str, request: Request, body: FunnelUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_clickhouse_funnels_f47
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
                UPDATE rj_metabase_clickhouse_funnels_f47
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
                "SELECT * FROM rj_metabase_clickhouse_funnels_f47 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/clickhouse-funnels/{record_id}/compute-funnel")
    async def compute_funnel(
        record_id: str, request: Request, body: ComputeFunnelRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_clickhouse_funnels_f47
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        payload = json.loads(row["payload_json"])
        steps = payload.get("funnel_steps", [])
        if len(body.step_counts) != len(steps) or any(c < 0 for c in body.step_counts):
            return no_store_json(
                422,
                {
                    "error": "STEP_COUNT_MISMATCH",
                    "feature_id": FEATURE_ID,
                    "expected_steps": len(steps),
                },
            )
        top = max(1, body.step_counts[0])
        breakdown = []
        for idx, (step_name, count) in enumerate(zip(steps, body.step_counts)):
            prev = body.step_counts[idx - 1] if idx > 0 else count
            step_rate = round((count / max(1, prev)) * 100.0, 2)
            overall_rate = round((count / top) * 100.0, 2)
            breakdown.append(
                {
                    "step": step_name,
                    "count": count,
                    "step_conversion_pct": step_rate,
                    "overall_conversion_pct": overall_rate,
                }
            )
        final_count = max(1, body.step_counts[-1])
        elapsed = measure_ms(t0)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "cohort_key": row["cohort_key"],
                "overall_conversion_pct": breakdown[-1]["overall_conversion_pct"],
                "arr_per_converted_account_usd": round(
                    body.cohort_arr_usd / final_count, 2
                ),
                "steps": breakdown,
                "query_sla_met": elapsed < 800.0,
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/clickhouse-funnels/{record_id}")
    async def delete_funnel(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_clickhouse_funnels_f47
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

    @router.get("/api/v2/rj_metabase/clickhouse-funnels/{record_id}/stream")
    async def stream_funnel(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_clickhouse_funnels_f47
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
