"""Feature 57 (R37-F57) — Spreadsheet-Style Pivot & What-If Grid."""

from __future__ import annotations

import json
import math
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

FEATURE_ID = "R37-F57"
EVENT_TYPE = "com.strataiq.r37.spreadsheet_style_pivot_what_if_grid.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/spreadsheet-style-pivot-what-if-grid"


class PivotGridCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    grid_name: str = Field(..., min_length=3, max_length=96)
    row_dimensions: list[str] = Field(..., min_length=1, max_length=6)
    col_dimensions: list[str] = Field(..., min_length=1, max_length=6)
    measures: list[str] = Field(..., min_length=1, max_length=8)
    max_cells: int = Field(default=50000, ge=1, le=50000)
    scenario_vars: dict[str, float] = Field(
        default_factory=lambda: {"growth_mult": 1.0}
    )
    base_totals: dict[str, float] = Field(..., min_length=1, max_length=16)
    stream: bool = False


class PivotGridUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "ARCHIVED"] | None = None


class EvaluateWhatIfRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    overrides: dict[str, float] = Field(..., min_length=1, max_length=16)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "grid_name": row["grid_name"],
        "row_dimensions": payload.get("row_dimensions", []),
        "col_dimensions": payload.get("col_dimensions", []),
        "measures": payload.get("measures", []),
        "max_cells": int(row["max_cells"]),
        "scenario_vars": payload.get("scenario_vars", {}),
        "base_totals": payload.get("base_totals", {}),
        "eval_count": int(row["eval_count"]),
        "read_only_sandbox": True,
        "grid_sha256": row["grid_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f57_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F57 Spreadsheet-Style Pivot & What-If Grid"])

    async def _create_pivot_grid(request: Request, body: PivotGridCreateRequest) -> Any:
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
            "grid_name": body.grid_name,
            "row_dimensions": body.row_dimensions,
            "col_dimensions": body.col_dimensions,
            "measures": body.measures,
            "max_cells": body.max_cells,
            "scenario_vars": body.scenario_vars,
            "base_totals": body.base_totals,
            "read_only_sandbox": True,
        }
        payload_json = canonical_json(payload)
        grid_sha256 = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_pivot_grids_f57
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

            rec_id = f"f57-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_pivot_grids_f57 (
                    id, tenant_id, idempotency_key, status,
                    grid_name, max_cells, eval_count, grid_sha256,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, 0, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.grid_name,
                    body.max_cells,
                    grid_sha256,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_pivot_grids_f57 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            len(body.measures),
            "pivot_grid.create",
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
                    "pivot_grid.created",
                    {
                        "max_cells": body.max_cells,
                        "measure_count": len(body.measures),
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
                "read_only_sandbox": True,
                "record": _row_to_record(row),
                "events": events,
            },
        )

    async def _list_pivot_grids(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_pivot_grids_f57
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

    @router.post("/api/v2/rj_metabase/pivot-grids")
    async def create_pivot_grid(request: Request, body: PivotGridCreateRequest) -> Any:
        return await _create_pivot_grid(request, body)

    @router.post("/api/v2/rj_metabase/spreadsheet-style-pivot-what-if-grid")
    async def create_pivot_grid_alias(
        request: Request, body: PivotGridCreateRequest
    ) -> Any:
        return await _create_pivot_grid(request, body)

    @router.get("/api/v2/rj_metabase/pivot-grids")
    async def list_pivot_grids(request: Request) -> Any:
        return await _list_pivot_grids(request)

    @router.get("/api/v2/rj_metabase/spreadsheet-style-pivot-what-if-grid")
    async def list_pivot_grids_alias(request: Request) -> Any:
        return await _list_pivot_grids(request)

    @router.get("/api/v2/rj_metabase/pivot-grids/{record_id}")
    async def get_pivot_grid(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_pivot_grids_f57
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

    @router.patch("/api/v2/rj_metabase/pivot-grids/{record_id}")
    async def update_pivot_grid(
        record_id: str, request: Request, body: PivotGridUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_pivot_grids_f57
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
                UPDATE rj_metabase_pivot_grids_f57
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
                "SELECT * FROM rj_metabase_pivot_grids_f57 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/pivot-grids/{record_id}/evaluate-what-if")
    async def evaluate_what_if(
        record_id: str, request: Request, body: EvaluateWhatIfRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        combined_mult = 1.0
        for val in body.overrides.values():
            if not math.isfinite(val):
                return no_store_json(
                    422,
                    {
                        "error": "INVALID_OVERRIDE_VALUE",
                        "feature_id": FEATURE_ID,
                    },
                )
            combined_mult *= val
        if not math.isfinite(combined_mult):
            return no_store_json(
                422,
                {
                    "error": "NON_FINITE_MULTIPLIER",
                    "feature_id": FEATURE_ID,
                },
            )

        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_pivot_grids_f57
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
            base_totals: dict[str, float] = payload.get("base_totals", {})
            projected_totals = {
                k: round(v * combined_mult, 4) for k, v in base_totals.items()
            }
            delta_totals = {
                k: round(projected_totals[k] - v, 4) for k, v in base_totals.items()
            }

            new_eval_count = int(row["eval_count"]) + 1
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
            conn.execute(
                """
                UPDATE rj_metabase_pivot_grids_f57
                SET eval_count = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_eval_count,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_pivot_grids_f57 WHERE id = ?",
                (record_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            record_id,
            len(body.overrides),
            "pivot_grid.evaluate_what_if",
            elapsed,
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "projected_totals": projected_totals,
                "delta_totals": delta_totals,
                "read_only_sandbox": True,
                "pivot_sla_met": elapsed < 100.0,
                "record": _row_to_record(updated),
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/pivot-grids/{record_id}")
    async def delete_pivot_grid(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_pivot_grids_f57
                SET status = 'DELETED', deleted_at = ?, updated_at = ?,
                    version = version + 1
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

    @router.get("/api/v2/rj_metabase/pivot-grids/{record_id}/stream")
    async def stream_pivot_grid(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_pivot_grids_f57
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
