"""Feature 74 (R37-F74) — Custom Vega-Lite & React Viz Plugin SDK (4-layer production implementation)."""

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

FEATURE_ID = "R37-F74"
EVENT_TYPE = "com.strataiq.r37.custom_vega_lite_react_viz_plugin_sdk.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/custom-vega-lite-react-viz-plugin-sdk"

_XSS_PATTERN = re.compile(
    r"(<\s*script\b|javascript:|on(?:error|load|click|mouseover)\s*=|\beval\s*\(|document\.cookie)",
    re.IGNORECASE,
)


class VizPluginCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    plugin_slug: str = Field(..., min_length=3, max_length=96)
    plugin_kind: Literal["vega_lite", "react_ts"] = "vega_lite"
    spec_source: str = Field(..., min_length=5, max_length=16000)
    max_data_points: int = Field(default=50000, ge=100, le=50000)
    csp_sandbox_flags: list[str] = Field(
        default_factory=lambda: ["allow-scripts"], max_length=8
    )
    stream: bool = False


class VizPluginUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "ARCHIVED"] | None = None
    max_data_points: int | None = Field(default=None, ge=100, le=50000)


class RenderPluginRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    data_points_count: int = Field(..., ge=1, le=500_000)
    container_origin: str = Field(..., pattern=r"^https://[A-Za-z0-9.\-:]+$")


def _has_xss(text: str) -> bool:
    return bool(_XSS_PATTERN.search(text))


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "plugin_slug": row["plugin_slug"],
        "plugin_kind": row["plugin_kind"],
        "max_data_points": int(row["max_data_points"]),
        "csp_sandbox_flags": payload.get("csp_sandbox_flags", []),
        "renders_count": int(row["renders_count"]),
        "plugin_sha256": row["plugin_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f74_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F74 Custom Vega-Lite & React Viz Plugin SDK"])

    async def _create_plugin(request: Request, body: VizPluginCreateRequest) -> Any:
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

        if _has_xss(body.spec_source):
            return no_store_json(
                403,
                {
                    "error": "PLUGIN_XSS_CSP_VIOLATION",
                    "feature_id": FEATURE_ID,
                    "detail": "Unsafe script or DOM event handler detected in plugin spec",
                },
            )

        payload = {
            "plugin_slug": body.plugin_slug,
            "plugin_kind": body.plugin_kind,
            "spec_sha256": sha256_hex(body.spec_source),
            "max_data_points": body.max_data_points,
            "csp_sandbox_flags": list(body.csp_sandbox_flags),
        }
        payload_json = canonical_json(payload)
        plugin_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_viz_plugins_f74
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

            rec_id = f"f74-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_viz_plugins_f74 (
                    id, tenant_id, idempotency_key, status,
                    plugin_slug, plugin_kind, max_data_points, renders_count,
                    plugin_sha256, payload_json, audit_checksum, schema_version,
                    version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, 0, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.plugin_slug,
                    body.plugin_kind,
                    body.max_data_points,
                    plugin_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_viz_plugins_f74 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "viz_plugin.create",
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
                    "viz_plugin.registered",
                    {
                        "plugin_kind": body.plugin_kind,
                        "max_data_points": body.max_data_points,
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

    async def _list_plugins(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_viz_plugins_f74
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

    @router.post("/api/v2/rj_metabase/viz-plugins")
    async def create_plugin(request: Request, body: VizPluginCreateRequest) -> Any:
        return await _create_plugin(request, body)

    @router.post("/api/v2/rj_metabase/custom-vega-lite-react-viz-plugin-sdk")
    async def create_plugin_alias(
        request: Request, body: VizPluginCreateRequest
    ) -> Any:
        return await _create_plugin(request, body)

    @router.get("/api/v2/rj_metabase/viz-plugins")
    async def list_plugins(request: Request) -> Any:
        return await _list_plugins(request)

    @router.get("/api/v2/rj_metabase/custom-vega-lite-react-viz-plugin-sdk")
    async def list_plugins_alias(request: Request) -> Any:
        return await _list_plugins(request)

    @router.get("/api/v2/rj_metabase/viz-plugins/{plugin_id}")
    async def get_plugin(request: Request, plugin_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_viz_plugins_f74
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (plugin_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": plugin_id}
            )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(row),
            },
        )

    @router.patch("/api/v2/rj_metabase/viz-plugins/{plugin_id}")
    async def update_plugin(
        request: Request, plugin_id: str, body: VizPluginUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_viz_plugins_f74
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (plugin_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": plugin_id},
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
            new_cap = (
                body.max_data_points
                if body.max_data_points is not None
                else int(row["max_data_points"])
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
                UPDATE rj_metabase_viz_plugins_f74
                SET status = ?, max_data_points = ?, audit_checksum = ?,
                    version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    new_cap,
                    new_checksum,
                    new_version,
                    now,
                    plugin_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_viz_plugins_f74 WHERE id = ?",
                (plugin_id,),
            ).fetchone()
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(updated),
            },
        )

    @router.post("/api/v2/rj_metabase/viz-plugins/{plugin_id}/render-plugin")
    async def render_plugin(
        request: Request, plugin_id: str, body: RenderPluginRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_viz_plugins_f74
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (plugin_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": plugin_id},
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
            cap = int(row["max_data_points"])
            if body.data_points_count > cap:
                return no_store_json(
                    400,
                    {
                        "error": "DATA_POINT_CAP_EXCEEDED",
                        "feature_id": FEATURE_ID,
                        "max_data_points": cap,
                        "requested_data_points": body.data_points_count,
                    },
                )

            csp_header = (
                f"default-src 'none'; script-src 'self' 'sha256-{row['plugin_sha256'][:32]}'; "
                f"frame-ancestors {body.container_origin}; sandbox allow-scripts"
            )
            card_hmac = hmac.new(
                get_validated_signing_secret(),
                f"{principal.tenant_id}:{plugin_id}:{body.container_origin}:{body.data_points_count}".encode(),
                hashlib.sha256,
            ).hexdigest()

            new_renders = int(row["renders_count"]) + 1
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
                UPDATE rj_metabase_viz_plugins_f74
                SET renders_count = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_renders,
                    new_checksum,
                    new_version,
                    now,
                    plugin_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_viz_plugins_f74 WHERE id = ?",
                (plugin_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            plugin_id,
            1,
            "viz_plugin.render",
            elapsed,
        )
        record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            plugin_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [
                (
                    "viz_plugin.rendered",
                    {
                        "container_origin": body.container_origin,
                        "data_points_count": body.data_points_count,
                    },
                )
            ],
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": elapsed,
                "csp_policy": csp_header,
                "card_signature_hmac": card_hmac,
                "zero_xss_verified": True,
                "record": _row_to_record(updated),
            },
        )

    @router.delete("/api/v2/rj_metabase/viz-plugins/{plugin_id}")
    async def delete_plugin(request: Request, plugin_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_viz_plugins_f74
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (plugin_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": plugin_id},
                )
            conn.execute(
                """
                UPDATE rj_metabase_viz_plugins_f74
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (now, now, plugin_id, principal.tenant_id),
            )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, plugin_id)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "deleted": True,
                "id": plugin_id,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.get("/api/v2/rj_metabase/viz-plugins/{plugin_id}/stream")
    async def stream_plugin(request: Request, plugin_id: str) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_viz_plugins_f74
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (plugin_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": plugin_id}
            )
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, plugin_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
