"""Feature 52 (R37-F52) — Scheduled Branded PDF & Deck Reports (4-layer production implementation)."""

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
    hmac_sha256_hex,
    sign_ed25519_hex,
    utc_now_iso,
    verify_ed25519_hex,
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

FEATURE_ID = "R37-F52"
EVENT_TYPE = "com.strataiq.r37.scheduled_branded_pdf_deck_reports.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/scheduled-branded-pdf-deck-reports"
MANIFEST_PURPOSE = "r37-f52-branded-report-manifest"


class BrandedReportCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    report_name: str = Field(..., min_length=3, max_length=96)
    output_format: Literal["pdf_r01", "deck_r30", "both"] = "pdf_r01"
    cron_expression: str = Field(..., min_length=9, max_length=64)
    chart_ids: list[str] = Field(..., min_length=1, max_length=20)
    recipient_ids: list[str] = Field(..., min_length=1, max_length=25)
    prewarm_minutes: int = Field(default=10, ge=5, le=60)
    brand_webhook_secret: str | None = Field(
        default=None, min_length=12, max_length=256
    )
    stream: bool = False

    @field_validator("cron_expression")
    @classmethod
    def _check_cron(cls, v: str) -> str:
        parts = v.strip().split()
        if len(parts) != 5:
            raise ValueError(
                "cron_expression must contain exactly 5 whitespace-separated fields"
            )
        return " ".join(parts)


class BrandedReportUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "ARCHIVED"] | None = None


class RenderSnapshotRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    recipient_id: str = Field(..., min_length=2, max_length=128)


def _row_to_record(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "report_name": row["report_name"],
        "output_format": row["output_format"],
        "cron_expression": row["cron_expression"],
        "prewarm_minutes": int(row["prewarm_minutes"]),
        "render_count": int(row["render_count"]),
        "webhook_secret_sealed": bool(row["sealed_webhook_secret_ct"]),
        "report_ed25519": row["report_ed25519"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f52_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F52 Scheduled Branded PDF & Deck Reports"])

    async def _create_report(request: Request, body: BrandedReportCreateRequest) -> Any:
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
            body.model_dump(exclude={"brand_webhook_secret"}),
        )
        if blocked is not None:
            return blocked

        payload = {
            "report_name": body.report_name,
            "output_format": body.output_format,
            "cron_expression": body.cron_expression,
            "chart_ids": body.chart_ids,
            "recipient_ids": body.recipient_ids,
            "prewarm_minutes": body.prewarm_minutes,
        }
        payload_json = canonical_json(payload)
        secret = get_validated_signing_secret()
        sealed_wh = (
            encrypt_aes_gcm(secret, body.brand_webhook_secret)
            if body.brand_webhook_secret
            else ""
        )
        sig_hex = sign_ed25519_hex(secret, MANIFEST_PURPOSE, payload_json)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_branded_reports_f52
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

            rec_id = f"f52-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_branded_reports_f52 (
                    id, tenant_id, idempotency_key, status,
                    report_name, output_format, cron_expression,
                    prewarm_minutes, render_count, sealed_webhook_secret_ct,
                    report_ed25519, payload_json, audit_checksum,
                    schema_version, version, deleted_at, created_at, updated_at
                ) VALUES (
                    ?, ?, ?, 'ACTIVE',
                    ?, ?, ?,
                    ?, 0, ?,
                    ?, ?, ?,
                    ?, 1, NULL, ?, ?
                )
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.report_name,
                    body.output_format,
                    body.cron_expression,
                    body.prewarm_minutes,
                    sealed_wh,
                    sig_hex,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_branded_reports_f52 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "branded_report.create",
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
                    "branded_report.scheduled",
                    {
                        "output_format": body.output_format,
                        "prewarm_minutes": body.prewarm_minutes,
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

    async def _list_reports(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_branded_reports_f52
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

    @router.post("/api/v2/rj_metabase/branded-reports")
    async def create_report(request: Request, body: BrandedReportCreateRequest) -> Any:
        return await _create_report(request, body)

    @router.post("/api/v2/rj_metabase/scheduled-branded-pdf-deck-reports")
    async def create_report_alias(
        request: Request, body: BrandedReportCreateRequest
    ) -> Any:
        return await _create_report(request, body)

    @router.get("/api/v2/rj_metabase/branded-reports")
    async def list_reports(request: Request) -> Any:
        return await _list_reports(request)

    @router.get("/api/v2/rj_metabase/scheduled-branded-pdf-deck-reports")
    async def list_reports_alias(request: Request) -> Any:
        return await _list_reports(request)

    @router.get("/api/v2/rj_metabase/branded-reports/{record_id}")
    async def get_report(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_branded_reports_f52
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

    @router.patch("/api/v2/rj_metabase/branded-reports/{record_id}")
    async def update_report(
        record_id: str, request: Request, body: BrandedReportUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_branded_reports_f52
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
                UPDATE rj_metabase_branded_reports_f52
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
                "SELECT * FROM rj_metabase_branded_reports_f52 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/branded-reports/{record_id}/render-snapshot")
    async def render_snapshot(
        record_id: str, request: Request, body: RenderSnapshotRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_branded_reports_f52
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
            if body.recipient_id not in payload.get("recipient_ids", []):
                return no_store_json(
                    403,
                    {
                        "error": "RECIPIENT_NOT_AUTHORIZED",
                        "feature_id": FEATURE_ID,
                        "recipient_id": body.recipient_id,
                    },
                )
            new_render_count = int(row["render_count"]) + 1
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
                UPDATE rj_metabase_branded_reports_f52
                SET render_count = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_render_count,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_branded_reports_f52 WHERE id = ?",
                (record_id,),
            ).fetchone()

        secret = get_validated_signing_secret()
        watermark_hmac = hmac_sha256_hex(
            secret, f"{principal.tenant_id}:{record_id}:{body.recipient_id}"
        )
        manifest_valid = verify_ed25519_hex(
            secret, MANIFEST_PURPOSE, row["payload_json"], row["report_ed25519"]
        )
        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            record_id,
            1,
            "branded_report.render_snapshot",
            elapsed,
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "recipient_id": body.recipient_id,
                "recipient_watermark_hmac": watermark_hmac,
                "manifest_ed25519_valid": manifest_valid,
                "digest_sla_met": elapsed < 15000.0,
                "prewarm_minutes": int(row["prewarm_minutes"]),
                "latency_ms": elapsed,
                "record": _row_to_record(updated),
            },
        )

    @router.delete("/api/v2/rj_metabase/branded-reports/{record_id}")
    async def delete_report(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_branded_reports_f52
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

    @router.get("/api/v2/rj_metabase/branded-reports/{record_id}/stream")
    async def stream_report(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_branded_reports_f52
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
