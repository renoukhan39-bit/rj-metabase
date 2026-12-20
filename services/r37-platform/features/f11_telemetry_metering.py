"""Feature 11 (R37-F11) — R07 Telemetry, Error & Usage Metering Hook (4-layer production implementation)."""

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

FEATURE_ID = "R37-F11"
EVENT_TYPE = "com.strataiq.r37.r07_telemetry_error_usage_metering_hook.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/r07-telemetry-error-usage-metering-hook"


class TelemetryCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    service_name: str = Field(..., min_length=2, max_length=128)
    trace_id: str = Field(..., min_length=8, max_length=128)
    http_status: int = Field(default=200, ge=100, le=599)
    error_code: str | None = Field(default=None, max_length=64)
    latency_ms: float = Field(..., ge=0.0, le=600000.0)
    slo_p95_budget_ms: float = Field(default=250.0, gt=0.0, le=600000.0)
    cost_units: float = Field(default=1.0, ge=0.0, le=1000000.0)
    cost_anomaly_threshold: float = Field(default=50.0, gt=0.0)
    head_sample_rate: float = Field(default=0.1, ge=0.0, le=1.0)
    attributes: dict[str, Any] = Field(default_factory=dict)
    stream: bool = False


class TelemetryUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    slo_p95_budget_ms: float | None = Field(default=None, gt=0.0, le=600000.0)
    cost_anomaly_threshold: float | None = Field(default=None, gt=0.0)
    status: Literal["ACTIVE", "ARCHIVED"] | None = None


class SloEvaluateRequest(BaseModel):
    window_minutes: int = Field(default=60, ge=1, le=10080)
    target_availability_pct: float = Field(default=99.9, gt=90.0, le=100.0)


def _adaptive_sample_decision(
    tenant_id: str,
    trace_id: str,
    http_status: int,
    error_code: str | None,
    latency_ms: float,
    slo_p95_budget_ms: float,
    cost_units: float,
    cost_anomaly_threshold: float,
    head_sample_rate: float,
) -> tuple[str, bool, list[str]]:
    """Head + tail-based adaptive sampling preserving 100% of error, high-latency, and cost anomalies."""
    reasons: list[str] = []
    if http_status >= 500 or bool(error_code):
        reasons.append("error_trace")
    if latency_ms > slo_p95_budget_ms:
        reasons.append("high_latency_breach")
    if cost_units > cost_anomaly_threshold:
        reasons.append("cost_anomaly")

    if reasons:
        return "KEEP_TAIL_ANOMALY", True, reasons

    # Deterministic head sampling using SHA-256 bucket in [0, 1)
    bucket_int = int(sha256_hex(f"{tenant_id}:{trace_id}")[:8], 16)
    bucket = bucket_int / float(0xFFFFFFFF)
    if bucket <= head_sample_rate:
        return "KEEP_HEAD_SAMPLED", False, ["head_sample_hit"]
    return "DROP_HEAD_SAMPLED", False, ["head_sample_miss"]


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "service_name": row["service_name"],
        "trace_id": row["trace_id"],
        "sampled_decision": row["sampled_decision"],
        "is_anomaly": bool(row["is_anomaly"]),
        "latency_ms": float(row["latency_ms"]),
        "cost_units": float(row["cost_units"]),
        "http_status": payload.get("http_status", 200),
        "error_code": payload.get("error_code"),
        "slo_p95_budget_ms": payload.get("slo_p95_budget_ms", 250.0),
        "cost_anomaly_threshold": payload.get("cost_anomaly_threshold", 50.0),
        "head_sample_rate": payload.get("head_sample_rate", 0.1),
        "sample_reasons": payload.get("sample_reasons", []),
        "attributes": payload.get("attributes", {}),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f11_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F11 Telemetry & Metering"])

    async def _create_telemetry(request: Request, body: TelemetryCreateRequest) -> Any:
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

        decision, is_anomaly, reasons = _adaptive_sample_decision(
            tenant_id=principal.tenant_id,
            trace_id=body.trace_id,
            http_status=body.http_status,
            error_code=body.error_code,
            latency_ms=body.latency_ms,
            slo_p95_budget_ms=body.slo_p95_budget_ms,
            cost_units=body.cost_units,
            cost_anomaly_threshold=body.cost_anomaly_threshold,
            head_sample_rate=body.head_sample_rate,
        )
        payload = {
            "service_name": body.service_name,
            "trace_id": body.trace_id,
            "http_status": body.http_status,
            "error_code": body.error_code,
            "latency_ms": body.latency_ms,
            "slo_p95_budget_ms": body.slo_p95_budget_ms,
            "cost_units": body.cost_units,
            "cost_anomaly_threshold": body.cost_anomaly_threshold,
            "head_sample_rate": body.head_sample_rate,
            "sampled_decision": decision,
            "is_anomaly": is_anomaly,
            "sample_reasons": reasons,
            "attributes": body.attributes,
        }
        payload_json = canonical_json(payload)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_telemetry_slo_windows_f11
                WHERE tenant_id = ? AND idempotency_key = ?
                """,
                (principal.tenant_id, idem),
            ).fetchone()
            if existing is not None:
                if existing["payload_json"] == payload_json:
                    rec = _row_to_record(existing)
                    return no_store_json(
                        200,
                        {
                            "feature_id": FEATURE_ID,
                            "idempotent_replay": True,
                            "latency_ms": measure_ms(t0),
                            "record": rec,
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

            rec_id = f"f11-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_telemetry_slo_windows_f11 (
                    id, tenant_id, idempotency_key, status,
                    service_name, trace_id, sampled_decision, is_anomaly,
                    latency_ms, cost_units, payload_json, audit_checksum,
                    schema_version, version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.service_name,
                    body.trace_id,
                    decision,
                    1 if is_anomaly else 0,
                    body.latency_ms,
                    body.cost_units,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_telemetry_slo_windows_f11 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            max(1, round(body.cost_units)),
            "telemetry.ingest",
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
                    "otel.ingested",
                    {"service_name": body.service_name, "trace_id": body.trace_id},
                ),
                (
                    "tail_sampler.decided",
                    {"sampled_decision": decision, "is_anomaly": is_anomaly},
                ),
                (
                    "slo_window.recorded",
                    {"latency_ms": body.latency_ms, "cost_units": body.cost_units},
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

    async def _list_telemetry(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_telemetry_slo_windows_f11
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

    @router.post("/api/v2/rj_metabase/telemetry")
    async def create_telemetry(request: Request, body: TelemetryCreateRequest) -> Any:
        return await _create_telemetry(request, body)

    @router.post("/api/v2/rj_metabase/r07-telemetry-error-usage-metering-hook")
    async def create_telemetry_alias(
        request: Request, body: TelemetryCreateRequest
    ) -> Any:
        return await _create_telemetry(request, body)

    @router.get("/api/v2/rj_metabase/telemetry")
    async def list_telemetry(request: Request) -> Any:
        return await _list_telemetry(request)

    @router.get("/api/v2/rj_metabase/r07-telemetry-error-usage-metering-hook")
    async def list_telemetry_alias(request: Request) -> Any:
        return await _list_telemetry(request)

    @router.get("/api/v2/rj_metabase/telemetry/{record_id}")
    async def get_telemetry(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_telemetry_slo_windows_f11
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

    @router.patch("/api/v2/rj_metabase/telemetry/{record_id}")
    async def update_telemetry(
        record_id: str, request: Request, body: TelemetryUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_telemetry_slo_windows_f11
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
            if body.slo_p95_budget_ms is not None:
                payload["slo_p95_budget_ms"] = body.slo_p95_budget_ms
            if body.cost_anomaly_threshold is not None:
                payload["cost_anomaly_threshold"] = body.cost_anomaly_threshold
            decision, is_anomaly, reasons = _adaptive_sample_decision(
                tenant_id=principal.tenant_id,
                trace_id=row["trace_id"],
                http_status=int(payload.get("http_status", 200)),
                error_code=payload.get("error_code"),
                latency_ms=float(row["latency_ms"]),
                slo_p95_budget_ms=float(payload["slo_p95_budget_ms"]),
                cost_units=float(row["cost_units"]),
                cost_anomaly_threshold=float(payload["cost_anomaly_threshold"]),
                head_sample_rate=float(payload.get("head_sample_rate", 0.1)),
            )
            payload["sampled_decision"] = decision
            payload["is_anomaly"] = is_anomaly
            payload["sample_reasons"] = reasons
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
                UPDATE rj_metabase_telemetry_slo_windows_f11
                SET status = ?, sampled_decision = ?, is_anomaly = ?,
                    payload_json = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    decision,
                    1 if is_anomaly else 0,
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_telemetry_slo_windows_f11 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/telemetry/{record_id}/evaluate-slo")
    async def evaluate_slo(
        record_id: str, request: Request, body: SloEvaluateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            anchor = conn.execute(
                """
                SELECT * FROM rj_metabase_telemetry_slo_windows_f11
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
            if anchor is None:
                return no_store_json(
                    404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID}
                )
            rows = conn.execute(
                """
                SELECT latency_ms, is_anomaly, cost_units FROM rj_metabase_telemetry_slo_windows_f11
                WHERE tenant_id = ? AND service_name = ? AND deleted_at IS NULL
                """,
                (principal.tenant_id, anchor["service_name"]),
            ).fetchall()
        total = len(rows)
        anomalies = sum(1 for r in rows if int(r["is_anomaly"]) == 1)
        error_rate_pct = round((anomalies / total) * 100.0, 4) if total else 0.0
        allowed_error_pct = round(100.0 - body.target_availability_pct, 4)
        burn_rate = (
            round(error_rate_pct / allowed_error_pct, 4)
            if allowed_error_pct > 0
            else 0.0
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "service_name": anchor["service_name"],
                "window_minutes": body.window_minutes,
                "total_traces": total,
                "anomaly_traces": anomalies,
                "error_rate_pct": error_rate_pct,
                "burn_rate": burn_rate,
                "slo_healthy": burn_rate <= 1.0,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.delete("/api/v2/rj_metabase/telemetry/{record_id}")
    async def delete_telemetry(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_telemetry_slo_windows_f11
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

    @router.get("/api/v2/rj_metabase/telemetry/{record_id}/stream")
    async def stream_telemetry(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_telemetry_slo_windows_f11
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
