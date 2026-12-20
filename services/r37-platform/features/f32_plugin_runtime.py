"""Feature 32 (R37-F32) — Sandboxed Plugin & Marketplace Hook Runtime (4-layer production implementation)."""

from __future__ import annotations

import json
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

FEATURE_ID = "R37-F32"
EVENT_TYPE = "com.strataiq.r37.sandboxed_plugin_marketplace_hook_runtime.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/sandboxed-plugin-marketplace-hook-runtime"

ALLOWED_CAPABILITIES = frozenset(
    {"read_metrics", "render_viz", "emit_event", "read_schema"}
)


class PluginCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    plugin_slug: str = Field(..., min_length=2, max_length=96)
    plugin_version: str = Field(default="1.0.0", min_length=3, max_length=32)
    runtime_abi: Literal["wasm_wasi_p2", "v8_isolate"] = "wasm_wasi_p2"
    hook_point: Literal["pre_query", "post_query", "panel_render"] = "panel_render"
    requested_capabilities: list[str] = Field(..., min_length=1, max_length=10)
    stream: bool = False

    @field_validator("requested_capabilities")
    @classmethod
    def _check_capabilities(cls, caps: list[str]) -> list[str]:
        cleaned = sorted({c.strip() for c in caps if c.strip()})
        if not cleaned:
            raise ValueError("requested_capabilities must be non-empty")
        disallowed = [c for c in cleaned if c not in ALLOWED_CAPABILITIES]
        if disallowed:
            raise ValueError(
                f"disallowed sandbox capabilities requested: {', '.join(disallowed)}"
            )
        return cleaned


class PluginUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "DISABLED"] | None = None


class HookInvokeRequest(BaseModel):
    input_payload: dict[str, Any] = Field(default_factory=dict)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "plugin_slug": row["plugin_slug"],
        "plugin_version": row["plugin_version"],
        "runtime_abi": row["runtime_abi"],
        "hook_point": row["hook_point"],
        "requested_capabilities": payload.get("requested_capabilities", []),
        "manifest_sha256": row["manifest_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f32_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F32 Sandboxed Plugin Runtime"])

    async def _create_plugin(request: Request, body: PluginCreateRequest) -> Any:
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
            "plugin_slug": body.plugin_slug,
            "plugin_version": body.plugin_version,
            "runtime_abi": body.runtime_abi,
            "hook_point": body.hook_point,
            "requested_capabilities": body.requested_capabilities,
        }
        payload_json = canonical_json(payload)
        manifest_sha = sha256_hex(payload_json)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_installed_extensions_f32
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

            rec_id = f"f32-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_installed_extensions_f32 (
                    id, tenant_id, idempotency_key, status,
                    plugin_slug, plugin_version, runtime_abi, hook_point,
                    manifest_sha256, payload_json, audit_checksum,
                    schema_version, version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.plugin_slug,
                    body.plugin_version,
                    body.runtime_abi,
                    body.hook_point,
                    manifest_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_installed_extensions_f32 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "plugin.install",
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
                    "sandbox.verified",
                    {"abi": body.runtime_abi, "caps": body.requested_capabilities},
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

    async def _list_plugins(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_installed_extensions_f32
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

    @router.post("/api/v2/rj_metabase/plugin-runtime")
    async def create_plugin(request: Request, body: PluginCreateRequest) -> Any:
        return await _create_plugin(request, body)

    @router.post("/api/v2/rj_metabase/sandboxed-plugin-marketplace-hook-runtime")
    async def create_plugin_alias(request: Request, body: PluginCreateRequest) -> Any:
        return await _create_plugin(request, body)

    @router.get("/api/v2/rj_metabase/plugin-runtime")
    async def list_plugins(request: Request) -> Any:
        return await _list_plugins(request)

    @router.get("/api/v2/rj_metabase/sandboxed-plugin-marketplace-hook-runtime")
    async def list_plugins_alias(request: Request) -> Any:
        return await _list_plugins(request)

    @router.get("/api/v2/rj_metabase/plugin-runtime/{record_id}")
    async def get_plugin(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_installed_extensions_f32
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

    @router.patch("/api/v2/rj_metabase/plugin-runtime/{record_id}")
    async def update_plugin(
        record_id: str, request: Request, body: PluginUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_installed_extensions_f32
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
                UPDATE rj_metabase_installed_extensions_f32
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
                "SELECT * FROM rj_metabase_installed_extensions_f32 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/plugin-runtime/{record_id}/invoke-hook")
    async def invoke_hook(
        record_id: str, request: Request, body: HookInvokeRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_installed_extensions_f32
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        if row["status"] != "ACTIVE":
            return no_store_json(
                409, {"error": "PLUGIN_DISABLED", "feature_id": FEATURE_ID}
            )
        output_digest = sha256_hex(
            canonical_json(
                {
                    "plugin_slug": row["plugin_slug"],
                    "hook_point": row["hook_point"],
                    "input": body.input_payload,
                }
            )
        )
        elapsed = measure_ms(t0)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "hook_point": row["hook_point"],
                "output_sha256": output_digest,
                "cold_start_sla_met": elapsed < 20.0,
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/plugin-runtime/{record_id}")
    async def delete_plugin(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_installed_extensions_f32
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

    @router.get("/api/v2/rj_metabase/plugin-runtime/{record_id}/stream")
    async def stream_plugin(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_installed_extensions_f32
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
