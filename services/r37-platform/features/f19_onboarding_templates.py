"""Feature 19 (R37-F19) — Zero-Friction Importer & Interactive Templates (4-layer production implementation)."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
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

FEATURE_ID = "R37-F19"
EVENT_TYPE = "com.strataiq.r37.zero_friction_importer_interactive_templates.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/zero-friction-importer-interactive-templates"

ONBOARDING_STAGES = (
    "CONNECT_SOURCE",
    "MAP_SCHEMA",
    "APPLY_TEMPLATE",
    "PUBLISH_DASHBOARD",
    "COMPLETED",
)


class OnboardingCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    workspace_slug: str = Field(..., min_length=2, max_length=128)
    source_type: Literal[
        "postgres", "clickhouse", "csv_upload", "snowflake", "bigquery"
    ] = "postgres"
    template_key: Literal["saas_arr", "ecommerce_funnel", "ops_slo", "custom"] = (
        "saas_arr"
    )
    sample_columns: list[str] = Field(
        default_factory=lambda: ["created_at", "amount_usd"]
    )
    stream: bool = False


class OnboardingUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    template_key: (
        Literal["saas_arr", "ecommerce_funnel", "ops_slo", "custom"] | None
    ) = None
    status: Literal["ACTIVE", "PAUSED"] | None = None


class OnboardingAdvanceRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    target_stage: Literal[
        "MAP_SCHEMA", "APPLY_TEMPLATE", "PUBLISH_DASHBOARD", "COMPLETED"
    ]


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    completed = int(row["completed_steps_count"])
    pct = round((completed / float(len(ONBOARDING_STAGES))) * 100.0, 2)
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "workspace_slug": row["workspace_slug"],
        "template_key": row["template_key"],
        "current_stage": row["current_stage"],
        "completed_steps_count": completed,
        "completion_pct": pct,
        "source_type": payload.get("source_type", "postgres"),
        "sample_columns": payload.get("sample_columns", []),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f19_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F19 Zero-Friction Onboarding & Templates"])

    async def _create_onboarding(
        request: Request, body: OnboardingCreateRequest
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

        payload = {
            "workspace_slug": body.workspace_slug,
            "source_type": body.source_type,
            "template_key": body.template_key,
            "sample_columns": sorted(set(body.sample_columns)),
        }
        payload_json = canonical_json(payload)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_onboarding_progress_f19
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

            rec_id = f"f19-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_onboarding_progress_f19 (
                    id, tenant_id, idempotency_key, status,
                    workspace_slug, template_key, current_stage, completed_steps_count,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, 'CONNECT_SOURCE', 1, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.workspace_slug,
                    body.template_key,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_onboarding_progress_f19 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "onboarding.start",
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
                    "onboarding.initialized",
                    {
                        "workspace_slug": body.workspace_slug,
                        "stage": "CONNECT_SOURCE",
                    },
                ),
                ("template.selected", {"template_key": body.template_key}),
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

    async def _list_onboarding(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_onboarding_progress_f19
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

    @router.post("/api/v2/rj_metabase/onboarding")
    async def create_onboarding(request: Request, body: OnboardingCreateRequest) -> Any:
        return await _create_onboarding(request, body)

    @router.post("/api/v2/rj_metabase/zero-friction-importer-interactive-templates")
    async def create_onboarding_alias(
        request: Request, body: OnboardingCreateRequest
    ) -> Any:
        return await _create_onboarding(request, body)

    @router.get("/api/v2/rj_metabase/onboarding")
    async def list_onboarding(request: Request) -> Any:
        return await _list_onboarding(request)

    @router.get("/api/v2/rj_metabase/zero-friction-importer-interactive-templates")
    async def list_onboarding_alias(request: Request) -> Any:
        return await _list_onboarding(request)

    @router.get("/api/v2/rj_metabase/onboarding/{record_id}")
    async def get_onboarding(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_onboarding_progress_f19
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

    @router.patch("/api/v2/rj_metabase/onboarding/{record_id}")
    async def update_onboarding(
        record_id: str, request: Request, body: OnboardingUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_onboarding_progress_f19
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
            new_template = body.template_key or row["template_key"]
            payload["template_key"] = new_template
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
                UPDATE rj_metabase_onboarding_progress_f19
                SET status = ?, template_key = ?, payload_json = ?,
                    audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_template,
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_onboarding_progress_f19 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/onboarding/{record_id}/advance")
    async def advance_stage(
        record_id: str, request: Request, body: OnboardingAdvanceRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_onboarding_progress_f19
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
            cur_idx = ONBOARDING_STAGES.index(row["current_stage"])
            tgt_idx = ONBOARDING_STAGES.index(body.target_stage)
            if tgt_idx != cur_idx + 1:
                return no_store_json(
                    409,
                    {
                        "error": "INVALID_STAGE_TRANSITION",
                        "current_stage": row["current_stage"],
                        "target_stage": body.target_stage,
                    },
                )
            now = utc_now_iso()
            new_version = int(row["version"]) + 1
            conn.execute(
                """
                UPDATE rj_metabase_onboarding_progress_f19
                SET current_stage = ?, completed_steps_count = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    body.target_stage,
                    tgt_idx + 1,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_onboarding_progress_f19 WHERE id = ?",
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

    @router.delete("/api/v2/rj_metabase/onboarding/{record_id}")
    async def delete_onboarding(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_onboarding_progress_f19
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

    @router.get("/api/v2/rj_metabase/onboarding/{record_id}/stream")
    async def stream_onboarding(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_onboarding_progress_f19
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
