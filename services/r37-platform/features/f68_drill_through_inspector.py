"""Feature 68 (R37-F68) — Dynamic Drill-Through & Record Inspector (4-layer production implementation)."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
import uuid
from typing import Any, Literal
from urllib.parse import quote

from db import (
    canonical_json,
    chained_audit_checksum,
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

FEATURE_ID = "R37-F68"
EVENT_TYPE = "com.strataiq.r37.dynamic_drill_through_record_inspector.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/dynamic-drill-through-record-inspector"

_SAFE_DIM_RE = re.compile(r"[^a-zA-Z0-9_]")


class DrillInspectorCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    drill_slug: str = Field(..., min_length=3, max_length=96)
    source_chart_id: str = Field(..., min_length=2, max_length=96)
    target_app: Literal["R26", "R20", "R21"] = "R26"
    target_url_template: str = Field(..., min_length=10, max_length=256)
    row_limit: int = Field(default=1000, ge=1, le=1000)
    allowed_roles: list[str] = Field(default_factory=lambda: ["admin", "analyst"])
    stream: bool = False

    @field_validator("target_url_template")
    @classmethod
    def _validate_target_url_template(cls, value: str) -> str:
        cleaned = value.strip()
        lowered = cleaned.lower()
        if "javascript:" in lowered:
            raise ValueError("target_url_template must not use javascript: scheme")
        if not lowered.startswith("https://"):
            raise ValueError("target_url_template must start with https://")
        return cleaned


class DrillInspectorUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "ARCHIVED"] | None = None
    row_limit: int | None = Field(default=None, ge=1, le=1000)


class InspectDrillRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    dimension_key: str = Field(..., min_length=2, max_length=64)
    dimension_value: str = Field(..., min_length=1, max_length=128)
    record_id: str = Field(..., min_length=1, max_length=96)
    requested_limit: int = Field(default=100, ge=1, le=100000)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "drill_slug": row["drill_slug"],
        "source_chart_id": row["source_chart_id"],
        "target_app": row["target_app"],
        "target_url_template": row["target_url_template"],
        "row_limit": int(row["row_limit"]),
        "drills_executed": int(row["drills_executed"]),
        "allowed_roles": payload.get("allowed_roles", []),
        "drill_sha256": row["drill_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _safe_dimension_identifier(dimension_key: str) -> str:
    safe = _SAFE_DIM_RE.sub("_", dimension_key).strip("_")
    return safe or "dimension"


def build_f68_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F68 Dynamic Drill-Through & Record Inspector"])

    async def _create_drill(request: Request, body: DrillInspectorCreateRequest) -> Any:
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

        normalized_roles = sorted({r.strip() for r in body.allowed_roles if r.strip()})
        payload = {
            "drill_slug": body.drill_slug,
            "source_chart_id": body.source_chart_id,
            "target_app": body.target_app,
            "target_url_template": body.target_url_template,
            "row_limit": body.row_limit,
            "allowed_roles": normalized_roles,
        }
        payload_json = canonical_json(payload)
        drill_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_drill_inspector_f68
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

            rec_id = f"f68-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_drill_inspector_f68 (
                    id, tenant_id, idempotency_key, status,
                    drill_slug, source_chart_id, target_app,
                    target_url_template, row_limit, drills_executed,
                    drill_sha256, payload_json, audit_checksum,
                    schema_version, version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.drill_slug,
                    body.source_chart_id,
                    body.target_app,
                    body.target_url_template,
                    body.row_limit,
                    drill_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_drill_inspector_f68 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "drill_inspector.create",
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
                    "drill_inspector.created",
                    {
                        "source_chart_id": body.source_chart_id,
                        "target_app": body.target_app,
                        "row_limit": body.row_limit,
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

    async def _list_drills(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_drill_inspector_f68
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

    @router.post("/api/v2/rj_metabase/drill-through")
    async def create_drill(request: Request, body: DrillInspectorCreateRequest) -> Any:
        return await _create_drill(request, body)

    @router.post("/api/v2/rj_metabase/dynamic-drill-through-record-inspector")
    async def create_drill_alias(
        request: Request, body: DrillInspectorCreateRequest
    ) -> Any:
        return await _create_drill(request, body)

    @router.get("/api/v2/rj_metabase/drill-through")
    async def list_drills(request: Request) -> Any:
        return await _list_drills(request)

    @router.get("/api/v2/rj_metabase/dynamic-drill-through-record-inspector")
    async def list_drills_alias(request: Request) -> Any:
        return await _list_drills(request)

    @router.get("/api/v2/rj_metabase/drill-through/{drill_id}")
    async def get_drill(drill_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_drill_inspector_f68
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (drill_id, principal.tenant_id),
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

    @router.patch("/api/v2/rj_metabase/drill-through/{drill_id}")
    async def update_drill(
        drill_id: str, request: Request, body: DrillInspectorUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_drill_inspector_f68
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (drill_id, principal.tenant_id),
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
            new_row_limit = (
                body.row_limit if body.row_limit is not None else int(row["row_limit"])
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
                UPDATE rj_metabase_drill_inspector_f68
                SET status = ?, row_limit = ?, audit_checksum = ?,
                    version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_row_limit,
                    checksum,
                    new_version,
                    now,
                    drill_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_drill_inspector_f68 WHERE id = ?",
                (drill_id,),
            ).fetchone()
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(updated),
            },
        )

    @router.post("/api/v2/rj_metabase/drill-through/{drill_id}/inspect-drill")
    async def inspect_drill(
        drill_id: str, request: Request, body: InspectDrillRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_drill_inspector_f68
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (drill_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID}
                )

            payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
            allowed_roles = set(payload.get("allowed_roles", []))
            if "admin" not in principal.roles and not any(
                role in allowed_roles for role in principal.roles
            ):
                return no_store_json(
                    403,
                    {
                        "error": "R22_ROW_LEVEL_DRILL_FORBIDDEN",
                        "feature_id": FEATURE_ID,
                        "allowed_roles": sorted(allowed_roles),
                    },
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

            effective_limit = min(body.requested_limit, int(row["row_limit"]), 1000)
            limit_clamped = body.requested_limit > effective_limit

            safe_dim = _safe_dimension_identifier(body.dimension_key)
            drill_sql_preview = (
                f"SELECT * FROM records WHERE tenant_id = :tenant_id "
                f"AND {safe_dim} = :dim_val LIMIT {effective_limit}"
            )
            sql_params = {
                "tenant_id": principal.tenant_id,
                "dim_val": body.dimension_value,
            }

            signing_secret = get_validated_signing_secret()
            encoded_record_id = quote(body.record_id, safe="")
            token_payload = f"{principal.tenant_id}:{drill_id}:{body.record_id}"
            sig_token = hmac.new(
                signing_secret,
                token_payload.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()

            template = str(row["target_url_template"])
            if "{record_id}" in template:
                base_url = template.replace("{record_id}", encoded_record_id)
                sep = "&" if "?" in base_url else "?"
                deep_link_url = f"{base_url}{sep}sig={sig_token}"
            else:
                sep = "&" if "?" in template else "?"
                deep_link_url = (
                    f"{template}{sep}record_id={encoded_record_id}&sig={sig_token}"
                )

            new_drills_executed = int(row["drills_executed"]) + 1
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
                UPDATE rj_metabase_drill_inspector_f68
                SET drills_executed = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_drills_executed,
                    checksum,
                    new_version,
                    now,
                    drill_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_drill_inspector_f68 WHERE id = ?",
                (drill_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            drill_id,
            1,
            "drill_inspector.inspect_drill",
            elapsed,
        )
        events = record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            drill_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [
                (
                    "drill_inspector.inspected",
                    {
                        "dimension_key": safe_dim,
                        "effective_limit": effective_limit,
                        "limit_clamped": limit_clamped,
                    },
                ),
            ],
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "effective_limit": effective_limit,
                "limit_clamped": limit_clamped,
                "drill_sql_preview": drill_sql_preview,
                "sql_params": sql_params,
                "deep_link_token": sig_token,
                "deep_link_url": deep_link_url,
                "record": _row_to_record(updated),
                "events": events,
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/drill-through/{drill_id}")
    async def delete_drill(drill_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_drill_inspector_f68
                SET status = 'DELETED', deleted_at = ?, updated_at = ?, version = version + 1
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (now, now, drill_id, principal.tenant_id),
            )
            if cur.rowcount == 0:
                return no_store_json(
                    404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID}
                )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, drill_id)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "deleted": True,
                "id": drill_id,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.get("/api/v2/rj_metabase/drill-through/{drill_id}/stream")
    async def stream_drill(drill_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_drill_inspector_f68
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (drill_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, drill_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
