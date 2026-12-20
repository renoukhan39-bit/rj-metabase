"""Feature 64 (R37-F64) — Multi-Tenant Usage & Billing Telemetry (4-layer production implementation)."""

from __future__ import annotations

import hashlib
import hmac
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

FEATURE_ID = "R37-F64"
EVENT_TYPE = "com.strataiq.r37.multi_tenant_usage_billing_telemetry.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/multi-tenant-usage-billing-telemetry"


class BillingTelemetryCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    meter_slug: str = Field(..., min_length=3, max_length=96)
    billing_target: Literal["R20", "R07", "stripe"] = "R20"
    unit_price_usd: float = Field(default=0.002, ge=0.0001, le=100.0)
    included_queries: int = Field(default=10000, ge=0, le=100_000_000)
    billing_webhook_secret: str | None = Field(
        default=None, min_length=12, max_length=256
    )
    stream: bool = False


class BillingTelemetryUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "ARCHIVED"] | None = None
    unit_price_usd: float | None = Field(default=None, ge=0.0001, le=100.0)
    included_queries: int | None = Field(default=None, ge=0, le=100_000_000)


class MeterUsageRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    query_units: int = Field(..., ge=0, le=10_000_000)
    export_units: int = Field(default=0, ge=0, le=1_000_000)
    customer_tenant_ref: str = Field(..., min_length=2, max_length=96)


def _row_to_record(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "meter_slug": row["meter_slug"],
        "billing_target": row["billing_target"],
        "unit_price_usd": float(row["unit_price_usd"]),
        "included_queries": int(row["included_queries"]),
        "queries_metered": int(row["queries_metered"]),
        "exports_metered": int(row["exports_metered"]),
        "billable_usd": round(float(row["billable_usd"]), 6),
        "billing_secret_sealed": bool(row["sealed_billing_secret_ct"]),
        "meter_sha256": row["meter_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _sign_billing_digest(secret: bytes, tenant_id: str, summary: dict[str, Any]) -> str:
    msg = f"{tenant_id}:{canonical_json(summary)}".encode()
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


def build_f64_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F64 Multi-Tenant Usage & Billing Telemetry"])

    async def _create_meter(
        request: Request, body: BillingTelemetryCreateRequest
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
            body.model_dump(exclude={"billing_webhook_secret"}),
        )
        if blocked is not None:
            return blocked

        payload = {
            "meter_slug": body.meter_slug,
            "billing_target": body.billing_target,
            "unit_price_usd": body.unit_price_usd,
            "included_queries": body.included_queries,
        }
        payload_json = canonical_json(payload)
        secret = get_validated_signing_secret()
        sealed_sec = (
            encrypt_aes_gcm(secret, body.billing_webhook_secret)
            if body.billing_webhook_secret
            else ""
        )
        meter_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_billing_telemetry_f64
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

            rec_id = f"f64-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_billing_telemetry_f64 (
                    id, tenant_id, idempotency_key, status,
                    meter_slug, billing_target, unit_price_usd, included_queries,
                    queries_metered, exports_metered, billable_usd,
                    sealed_billing_secret_ct, meter_sha256, payload_json,
                    audit_checksum, schema_version, version, deleted_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, 0, 0, 0.0, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.meter_slug,
                    body.billing_target,
                    body.unit_price_usd,
                    body.included_queries,
                    sealed_sec,
                    meter_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_billing_telemetry_f64 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "billing_meter.create",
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
                    "billing_meter.created",
                    {
                        "billing_target": body.billing_target,
                        "unit_price_usd": body.unit_price_usd,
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

    async def _list_meters(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_billing_telemetry_f64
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

    @router.post("/api/v2/rj_metabase/billing-telemetry")
    async def create_meter(
        request: Request, body: BillingTelemetryCreateRequest
    ) -> Any:
        return await _create_meter(request, body)

    @router.post("/api/v2/rj_metabase/multi-tenant-usage-billing-telemetry")
    async def create_meter_alias(
        request: Request, body: BillingTelemetryCreateRequest
    ) -> Any:
        return await _create_meter(request, body)

    @router.get("/api/v2/rj_metabase/billing-telemetry")
    async def list_meters(request: Request) -> Any:
        return await _list_meters(request)

    @router.get("/api/v2/rj_metabase/multi-tenant-usage-billing-telemetry")
    async def list_meters_alias(request: Request) -> Any:
        return await _list_meters(request)

    @router.get("/api/v2/rj_metabase/billing-telemetry/{meter_id}")
    async def get_meter(request: Request, meter_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_billing_telemetry_f64
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (meter_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": meter_id}
            )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(row),
            },
        )

    @router.patch("/api/v2/rj_metabase/billing-telemetry/{meter_id}")
    async def update_meter(
        request: Request, meter_id: str, body: BillingTelemetryUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_billing_telemetry_f64
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (meter_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": meter_id},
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
            new_price = (
                body.unit_price_usd
                if body.unit_price_usd is not None
                else float(row["unit_price_usd"])
            )
            new_included = (
                body.included_queries
                if body.included_queries is not None
                else int(row["included_queries"])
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
                UPDATE rj_metabase_billing_telemetry_f64
                SET status = ?, unit_price_usd = ?, included_queries = ?,
                    audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    new_price,
                    new_included,
                    new_checksum,
                    new_version,
                    now,
                    meter_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_billing_telemetry_f64 WHERE id = ?",
                (meter_id,),
            ).fetchone()

        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(updated),
            },
        )

    @router.post("/api/v2/rj_metabase/billing-telemetry/{meter_id}/record-usage")
    async def record_usage_event(
        request: Request, meter_id: str, body: MeterUsageRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        if body.query_units == 0 and body.export_units == 0:
            return no_store_json(
                400,
                {
                    "error": "ZERO_USAGE_BATCH",
                    "feature_id": FEATURE_ID,
                    "detail": "At least one of query_units or export_units must be positive.",
                },
            )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_billing_telemetry_f64
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (meter_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": meter_id},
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
            new_queries = int(row["queries_metered"]) + body.query_units
            new_exports = int(row["exports_metered"]) + body.export_units
            included = int(row["included_queries"])
            unit_price = float(row["unit_price_usd"])
            overage_queries = max(0, new_queries - included)
            new_billable = round(
                (overage_queries * unit_price) + (new_exports * unit_price * 5.0), 6
            )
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
                UPDATE rj_metabase_billing_telemetry_f64
                SET queries_metered = ?, exports_metered = ?, billable_usd = ?,
                    audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_queries,
                    new_exports,
                    new_billable,
                    new_checksum,
                    new_version,
                    now,
                    meter_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_billing_telemetry_f64 WHERE id = ?",
                (meter_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        total_units = body.query_units + body.export_units
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            meter_id,
            total_units,
            "billing_meter.record_usage",
            elapsed,
        )
        summary = {
            "meter_id": meter_id,
            "customer_tenant_ref": body.customer_tenant_ref,
            "queries_metered": new_queries,
            "exports_metered": new_exports,
            "overage_queries": overage_queries,
            "billable_usd": new_billable,
            "billing_target": updated["billing_target"],
        }
        secret = get_validated_signing_secret()
        invoice_hmac = _sign_billing_digest(secret, principal.tenant_id, summary)
        record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            meter_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [("billing_meter.usage_recorded", summary)],
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": elapsed,
                "invoice_hmac_sha256": invoice_hmac,
                "billing_summary": summary,
                "record": _row_to_record(updated),
            },
        )

    @router.delete("/api/v2/rj_metabase/billing-telemetry/{meter_id}")
    async def delete_meter(request: Request, meter_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_billing_telemetry_f64
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (meter_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": meter_id},
                )
            conn.execute(
                """
                UPDATE rj_metabase_billing_telemetry_f64
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (now, now, meter_id, principal.tenant_id),
            )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, meter_id)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "deleted": True,
                "id": meter_id,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.get("/api/v2/rj_metabase/billing-telemetry/{meter_id}/stream")
    async def stream_meter(request: Request, meter_id: str) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_billing_telemetry_f64
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (meter_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": meter_id}
            )
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, meter_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
