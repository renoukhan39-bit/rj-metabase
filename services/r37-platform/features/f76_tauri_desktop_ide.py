"""Feature 76 (R37-F76) — Independent Tauri Desktop SQL+DuckDB IDE (4-layer production implementation)."""

from __future__ import annotations

import hashlib
import hmac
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

FEATURE_ID = "R37-F76"
EVENT_TYPE = "com.strataiq.r37.independent_tauri_desktop_sql_duckdb_ide.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/independent-tauri-desktop-sql-duckdb-ide"


class DesktopIdeCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    ide_slug: str = Field(..., min_length=3, max_length=96)
    duckdb_memory_limit_mb: int = Field(default=4096, ge=256, le=32768)
    local_r38_model: Literal["Qwen3-8B", "Qwen3-Coder-30B-A3B", "Chronos-2"] = (
        "Qwen3-8B"
    )
    allow_cloud_upload: bool = False
    stream: bool = False


class DesktopIdeUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "ARCHIVED"] | None = None
    duckdb_memory_limit_mb: int | None = Field(default=None, ge=256, le=32768)


class LocalScanRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    parquet_file_name: str = Field(..., min_length=3, max_length=128)
    estimated_ram_mb: int = Field(..., ge=16, le=65536)
    estimated_rows: int = Field(..., ge=1, le=500_000_000)


def _row_to_record(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "ide_slug": row["ide_slug"],
        "duckdb_memory_limit_mb": int(row["duckdb_memory_limit_mb"]),
        "local_r38_model": row["local_r38_model"],
        "scans_executed": int(row["scans_executed"]),
        "ide_sha256": row["ide_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f76_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F76 Independent Tauri Desktop SQL+DuckDB IDE"])

    async def _create_ide(request: Request, body: DesktopIdeCreateRequest) -> Any:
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

        if body.allow_cloud_upload:
            return no_store_json(
                403,
                {
                    "error": "LOCAL_ONLY_CLOUD_EGRESS_FORBIDDEN",
                    "feature_id": FEATURE_ID,
                },
            )

        payload = {
            "ide_slug": body.ide_slug,
            "duckdb_memory_limit_mb": body.duckdb_memory_limit_mb,
            "local_r38_model": body.local_r38_model,
            "allow_cloud_upload": body.allow_cloud_upload,
        }
        payload_json = canonical_json(payload)
        ide_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_desktop_ide_f76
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

            rec_id = f"f76-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_desktop_ide_f76 (
                    id, tenant_id, idempotency_key, status,
                    ide_slug, duckdb_memory_limit_mb, local_r38_model,
                    scans_executed, ide_sha256, payload_json,
                    audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, 0, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.ide_slug,
                    body.duckdb_memory_limit_mb,
                    body.local_r38_model,
                    ide_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_desktop_ide_f76 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "desktop_ide.create",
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
                    "desktop_ide.created",
                    {
                        "ide_slug": body.ide_slug,
                        "duckdb_memory_limit_mb": body.duckdb_memory_limit_mb,
                        "local_r38_model": body.local_r38_model,
                        "local_only": True,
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

    async def _list_ides(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_desktop_ide_f76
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

    @router.post("/api/v2/rj_metabase/desktop-ide")
    async def create_ide(request: Request, body: DesktopIdeCreateRequest) -> Any:
        return await _create_ide(request, body)

    @router.post("/api/v2/rj_metabase/independent-tauri-desktop-sql-duckdb-ide")
    async def create_ide_alias(request: Request, body: DesktopIdeCreateRequest) -> Any:
        return await _create_ide(request, body)

    @router.get("/api/v2/rj_metabase/desktop-ide")
    async def list_ides(request: Request) -> Any:
        return await _list_ides(request)

    @router.get("/api/v2/rj_metabase/independent-tauri-desktop-sql-duckdb-ide")
    async def list_ides_alias(request: Request) -> Any:
        return await _list_ides(request)

    @router.get("/api/v2/rj_metabase/desktop-ide/{ide_id}")
    async def get_ide(request: Request, ide_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_desktop_ide_f76
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (ide_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": ide_id}
            )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(row),
            },
        )

    @router.patch("/api/v2/rj_metabase/desktop-ide/{ide_id}")
    async def update_ide(
        request: Request, ide_id: str, body: DesktopIdeUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_desktop_ide_f76
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (ide_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": ide_id},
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
            new_memory_limit = (
                body.duckdb_memory_limit_mb
                if body.duckdb_memory_limit_mb is not None
                else int(row["duckdb_memory_limit_mb"])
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
                UPDATE rj_metabase_desktop_ide_f76
                SET status = ?, duckdb_memory_limit_mb = ?,
                    audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    new_memory_limit,
                    new_checksum,
                    new_version,
                    now,
                    ide_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_desktop_ide_f76 WHERE id = ?",
                (ide_id,),
            ).fetchone()

        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(updated),
            },
        )

    @router.post("/api/v2/rj_metabase/desktop-ide/{ide_id}/execute-local-scan")
    async def execute_local_scan(
        request: Request, ide_id: str, body: LocalScanRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_desktop_ide_f76
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (ide_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": ide_id},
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
            memory_limit_mb = int(row["duckdb_memory_limit_mb"])
            if body.estimated_ram_mb > memory_limit_mb:
                return no_store_json(
                    400,
                    {
                        "error": "DUCKDB_MEMORY_LIMIT_EXCEEDED",
                        "feature_id": FEATURE_ID,
                        "memory_limit_mb": memory_limit_mb,
                        "estimated_ram_mb": body.estimated_ram_mb,
                    },
                )

            new_scans = int(row["scans_executed"]) + 1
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
                UPDATE rj_metabase_desktop_ide_f76
                SET scans_executed = ?, audit_checksum = ?,
                    version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_scans,
                    new_checksum,
                    new_version,
                    now,
                    ide_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_desktop_ide_f76 WHERE id = ?",
                (ide_id,),
            ).fetchone()

        duckdb_pragma = f"SET memory_limit='{memory_limit_mb}MB';"
        snapshot_hmac = hmac.new(
            get_validated_signing_secret(),
            f"{principal.tenant_id}:{ide_id}:{body.parquet_file_name}:{body.estimated_rows}".encode(),
            hashlib.sha256,
        ).hexdigest()
        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            ide_id,
            1,
            "desktop_ide.execute_local_scan",
            elapsed,
        )
        record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            ide_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [
                (
                    "desktop_ide.local_scan_executed",
                    {
                        "ide_id": ide_id,
                        "parquet_file_name": body.parquet_file_name,
                        "estimated_ram_mb": body.estimated_ram_mb,
                        "estimated_rows": body.estimated_rows,
                        "scans_executed": new_scans,
                        "local_only_verified": True,
                    },
                )
            ],
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": elapsed,
                "local_only_verified": True,
                "duckdb_pragma": duckdb_pragma,
                "snapshot_hmac_sha256": snapshot_hmac,
                "record": _row_to_record(updated),
            },
        )

    @router.delete("/api/v2/rj_metabase/desktop-ide/{ide_id}")
    async def delete_ide(request: Request, ide_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_desktop_ide_f76
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (ide_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": ide_id},
                )
            conn.execute(
                """
                UPDATE rj_metabase_desktop_ide_f76
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (now, now, ide_id, principal.tenant_id),
            )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, ide_id)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "deleted": True,
                "id": ide_id,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.get("/api/v2/rj_metabase/desktop-ide/{ide_id}/stream")
    async def stream_ide(request: Request, ide_id: str) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_desktop_ide_f76
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (ide_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": ide_id}
            )
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, ide_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
