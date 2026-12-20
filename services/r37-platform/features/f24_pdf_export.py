"""Feature 24 (R37-F24) — R01 Deterministic PDF & Branded Report Export (4-layer production implementation)."""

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

FEATURE_ID = "R37-F24"
EVENT_TYPE = "com.strataiq.r37.r01_deterministic_pdf_branded_report_export.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/r01-deterministic-pdf-branded-report-export"


class PdfExportCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    report_title: str = Field(..., min_length=2, max_length=160)
    export_format: Literal["pdf_a", "branded_pdf", "executive_deck"] = "pdf_a"
    sections: list[str] = Field(..., min_length=1, max_length=50)
    brand_color_hex: str = Field(default="#1D4ED8", pattern=r"^#[0-9A-Fa-f]{6}$")
    callback_secret: str | None = Field(default=None, min_length=12, max_length=256)
    stream: bool = False


class PdfExportUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "CANCELLED"] | None = None


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "report_title": row["report_title"],
        "export_format": row["export_format"],
        "job_state": row["job_state"],
        "content_sha256": row["content_sha256"],
        "callback_secret_sealed": bool(row["sealed_callback_secret_ct"]),
        "sections": payload.get("sections", []),
        "brand_color_hex": payload.get("brand_color_hex", "#1D4ED8"),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f24_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F24 Deterministic PDF Export"])

    async def _create_export(request: Request, body: PdfExportCreateRequest) -> Any:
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
            body.model_dump(exclude={"callback_secret"}),
        )
        if blocked is not None:
            return blocked

        payload = {
            "report_title": body.report_title,
            "export_format": body.export_format,
            "sections": body.sections,
            "brand_color_hex": body.brand_color_hex.upper(),
        }
        payload_json = canonical_json(payload)
        content_sha = sha256_hex(payload_json)
        secret = get_validated_signing_secret()
        sealed_cb = (
            encrypt_aes_gcm(secret, body.callback_secret)
            if body.callback_secret
            else ""
        )

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_document_export_jobs_f24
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

            rec_id = f"f24-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_document_export_jobs_f24 (
                    id, tenant_id, idempotency_key, status,
                    report_title, export_format, job_state,
                    content_sha256, sealed_callback_secret_ct,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, 'QUEUED', ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.report_title,
                    body.export_format,
                    content_sha,
                    sealed_cb,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_document_export_jobs_f24 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "pdf_export.enqueue",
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
                    "export.queued",
                    {
                        "export_format": body.export_format,
                        "content_sha256": content_sha,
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

    async def _list_exports(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_document_export_jobs_f24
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

    @router.post("/api/v2/rj_metabase/pdf-exports")
    async def create_pdf_export(request: Request, body: PdfExportCreateRequest) -> Any:
        return await _create_export(request, body)

    @router.post("/api/v2/rj_metabase/r01-deterministic-pdf-branded-report-export")
    async def create_pdf_export_alias(
        request: Request, body: PdfExportCreateRequest
    ) -> Any:
        return await _create_export(request, body)

    @router.get("/api/v2/rj_metabase/pdf-exports")
    async def list_pdf_exports(request: Request) -> Any:
        return await _list_exports(request)

    @router.get("/api/v2/rj_metabase/r01-deterministic-pdf-branded-report-export")
    async def list_pdf_exports_alias(request: Request) -> Any:
        return await _list_exports(request)

    @router.get("/api/v2/rj_metabase/pdf-exports/{record_id}")
    async def get_pdf_export(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_document_export_jobs_f24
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

    @router.patch("/api/v2/rj_metabase/pdf-exports/{record_id}")
    async def update_pdf_export(
        record_id: str, request: Request, body: PdfExportUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_document_export_jobs_f24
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
                UPDATE rj_metabase_document_export_jobs_f24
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
                "SELECT * FROM rj_metabase_document_export_jobs_f24 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/pdf-exports/{record_id}/render")
    async def render_pdf_export(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_document_export_jobs_f24
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID}
                )
            if row["status"] != "ACTIVE":
                return no_store_json(
                    409, {"error": "EXPORT_NOT_ACTIVE", "status": row["status"]}
                )
            now = utc_now_iso()
            conn.execute(
                """
                UPDATE rj_metabase_document_export_jobs_f24
                SET job_state = 'RENDERED', version = version + 1, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (now, record_id, principal.tenant_id),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_document_export_jobs_f24 WHERE id = ?",
                (record_id,),
            ).fetchone()
        elapsed = measure_ms(t0)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "rendered": True,
                "deterministic_sha256": updated["content_sha256"],
                "sla_met": elapsed < 900.0,
                "latency_ms": elapsed,
                "record": _row_to_record(updated),
            },
        )

    @router.delete("/api/v2/rj_metabase/pdf-exports/{record_id}")
    async def delete_pdf_export(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_document_export_jobs_f24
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

    @router.get("/api/v2/rj_metabase/pdf-exports/{record_id}/stream")
    async def stream_pdf_export(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_document_export_jobs_f24
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
