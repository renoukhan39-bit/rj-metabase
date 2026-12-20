"""Feature 70 (R37-F70) — Automated Dashboard Performance Profiler (4-layer production implementation)."""

from __future__ import annotations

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

FEATURE_ID = "R37-F70"
EVENT_TYPE = "com.strataiq.r37.automated_dashboard_performance_profiler.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/automated-dashboard-performance-profiler"

_SAFE_IDENT_RE = re.compile(r"[^a-zA-Z0-9_.]")


class DashboardProfilerCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    profiler_slug: str = Field(..., min_length=3, max_length=96)
    dashboard_id: str = Field(..., min_length=2, max_length=96)
    slow_threshold_ms: int = Field(default=2000, ge=100, le=60000)
    stream: bool = False


class DashboardProfilerUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "ARCHIVED"] | None = None
    slow_threshold_ms: int | None = Field(default=None, ge=100, le=60000)


class CardProfileSample(BaseModel):
    card_id: str = Field(..., min_length=2, max_length=96)
    table_name: str = Field(..., min_length=2, max_length=96)
    filter_columns: list[str] = Field(..., min_length=1, max_length=8)
    duration_ms: float = Field(..., ge=0.0)
    seq_scan_detected: bool = True
    explain_analyze_verified: bool = True


class ProfileDashboardRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    cards: list[CardProfileSample] = Field(..., min_length=1, max_length=100)


def _sanitize_ident(raw: str) -> str:
    return _SAFE_IDENT_RE.sub("", raw.strip())


def _row_to_record(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "profiler_slug": row["profiler_slug"],
        "dashboard_id": row["dashboard_id"],
        "slow_threshold_ms": int(row["slow_threshold_ms"]),
        "profiles_run": int(row["profiles_run"]),
        "profiler_sha256": row["profiler_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f70_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F70 Automated Dashboard Performance Profiler"])

    async def _create_profiler(
        request: Request, body: DashboardProfilerCreateRequest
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
            body.model_dump(),
        )
        if blocked is not None:
            return blocked

        payload = {
            "profiler_slug": body.profiler_slug,
            "dashboard_id": body.dashboard_id,
            "slow_threshold_ms": body.slow_threshold_ms,
        }
        payload_json = canonical_json(payload)
        profiler_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_dashboard_profilers_f70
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

            rec_id = f"f70-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_dashboard_profilers_f70 (
                    id, tenant_id, idempotency_key, status,
                    profiler_slug, dashboard_id, slow_threshold_ms, profiles_run,
                    profiler_sha256, payload_json, audit_checksum, schema_version,
                    version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, 0, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.profiler_slug,
                    body.dashboard_id,
                    body.slow_threshold_ms,
                    profiler_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_dashboard_profilers_f70 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "dashboard_profiler.create",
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
                    "dashboard_profiler.created",
                    {
                        "dashboard_id": body.dashboard_id,
                        "slow_threshold_ms": body.slow_threshold_ms,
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

    async def _list_profilers(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_dashboard_profilers_f70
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

    @router.post("/api/v2/rj_metabase/dashboard-profilers")
    async def create_profiler(
        request: Request, body: DashboardProfilerCreateRequest
    ) -> Any:
        return await _create_profiler(request, body)

    @router.post("/api/v2/rj_metabase/automated-dashboard-performance-profiler")
    async def create_profiler_alias(
        request: Request, body: DashboardProfilerCreateRequest
    ) -> Any:
        return await _create_profiler(request, body)

    @router.get("/api/v2/rj_metabase/dashboard-profilers")
    async def list_profilers(request: Request) -> Any:
        return await _list_profilers(request)

    @router.get("/api/v2/rj_metabase/automated-dashboard-performance-profiler")
    async def list_profilers_alias(request: Request) -> Any:
        return await _list_profilers(request)

    @router.get("/api/v2/rj_metabase/dashboard-profilers/{profiler_id}")
    async def get_profiler(request: Request, profiler_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_dashboard_profilers_f70
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (profiler_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": profiler_id}
            )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(row),
            },
        )

    @router.patch("/api/v2/rj_metabase/dashboard-profilers/{profiler_id}")
    async def update_profiler(
        request: Request, profiler_id: str, body: DashboardProfilerUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_dashboard_profilers_f70
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (profiler_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": profiler_id},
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
            new_threshold = (
                body.slow_threshold_ms
                if body.slow_threshold_ms is not None
                else int(row["slow_threshold_ms"])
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
                UPDATE rj_metabase_dashboard_profilers_f70
                SET status = ?, slow_threshold_ms = ?,
                    audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    new_threshold,
                    new_checksum,
                    new_version,
                    now,
                    profiler_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_dashboard_profilers_f70 WHERE id = ?",
                (profiler_id,),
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
        "/api/v2/rj_metabase/dashboard-profilers/{profiler_id}/profile-dashboard"
    )
    async def profile_dashboard(
        request: Request, profiler_id: str, body: ProfileDashboardRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_dashboard_profilers_f70
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (profiler_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": profiler_id},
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

            threshold_ms = int(row["slow_threshold_ms"])
            slow_cards_count = 0
            skipped_unverified_count = 0
            index_recommendations: list[dict[str, Any]] = []
            waterfall: list[dict[str, Any]] = []

            for card in body.cards:
                is_slow = card.duration_ms > threshold_ms
                if is_slow:
                    slow_cards_count += 1
                    if not card.explain_analyze_verified:
                        skipped_unverified_count += 1
                    elif card.seq_scan_detected:
                        safe_table = _sanitize_ident(card.table_name)
                        safe_cols = [
                            c
                            for c in (
                                _sanitize_ident(col) for col in card.filter_columns
                            )
                            if c
                        ]
                        if safe_table and safe_cols:
                            idx_table = safe_table.replace(".", "_")
                            idx_cols = "_".join(c.replace(".", "_") for c in safe_cols)
                            cols_sql = ", ".join(safe_cols)
                            suggested_sql = (
                                f"CREATE INDEX CONCURRENTLY idx_{idx_table}_{idx_cols} "
                                f"ON {safe_table} ({cols_sql});"
                            )
                            index_recommendations.append(
                                {
                                    "card_id": card.card_id,
                                    "duration_ms": card.duration_ms,
                                    "suggested_index_sql": suggested_sql,
                                }
                            )
                waterfall.append(
                    {
                        "card_id": card.card_id,
                        "table_name": card.table_name,
                        "filter_columns": card.filter_columns,
                        "duration_ms": card.duration_ms,
                        "is_slow": is_slow,
                        "seq_scan_detected": card.seq_scan_detected,
                        "explain_analyze_verified": card.explain_analyze_verified,
                    }
                )

            waterfall.sort(key=lambda item: item["duration_ms"], reverse=True)

            new_profiles_run = int(row["profiles_run"]) + 1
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
                UPDATE rj_metabase_dashboard_profilers_f70
                SET profiles_run = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_profiles_run,
                    new_checksum,
                    new_version,
                    now,
                    profiler_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_dashboard_profilers_f70 WHERE id = ?",
                (profiler_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            profiler_id,
            len(body.cards),
            "dashboard_profiler.profile_dashboard",
            elapsed,
        )
        record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            profiler_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [
                (
                    "dashboard_profiler.profiled",
                    {
                        "dashboard_id": updated["dashboard_id"],
                        "cards_profiled": len(body.cards),
                        "slow_cards_count": slow_cards_count,
                        "skipped_unverified_count": skipped_unverified_count,
                        "recommendations_count": len(index_recommendations),
                    },
                )
            ],
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "slow_cards_count": slow_cards_count,
                "skipped_unverified_count": skipped_unverified_count,
                "index_recommendations": index_recommendations,
                "waterfall": waterfall,
                "record": _row_to_record(updated),
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/dashboard-profilers/{profiler_id}")
    async def delete_profiler(request: Request, profiler_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_dashboard_profilers_f70
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (profiler_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": profiler_id},
                )
            conn.execute(
                """
                UPDATE rj_metabase_dashboard_profilers_f70
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (now, now, profiler_id, principal.tenant_id),
            )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, profiler_id)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "deleted": True,
                "id": profiler_id,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.get("/api/v2/rj_metabase/dashboard-profilers/{profiler_id}/stream")
    async def stream_profiler(request: Request, profiler_id: str) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_dashboard_profilers_f70
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (profiler_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": profiler_id}
            )
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, profiler_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
