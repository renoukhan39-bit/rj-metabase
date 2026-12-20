"""Feature 51 (R37-F51) — Proactive Anomaly & Threshold Watchdog (4-layer production implementation)."""

from __future__ import annotations

import json
import math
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

FEATURE_ID = "R37-F51"
EVENT_TYPE = "com.strataiq.r37.proactive_anomaly_threshold_watchdog.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/proactive-anomaly-threshold-watchdog"


class AnomalyWatchdogCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    watchdog_name: str = Field(..., min_length=3, max_length=96)
    metric_key: str = Field(..., min_length=2, max_length=96)
    seasonality_period: int = Field(default=24, ge=1, le=168)
    z_threshold: float = Field(default=2.5, ge=1.5, le=6.0)
    alert_channel: Literal["R03", "R25", "R21"] = "R25"
    baseline_series: list[float] = Field(..., min_length=4, max_length=256)
    alert_webhook_secret: str | None = Field(
        default=None, min_length=12, max_length=256
    )
    stream: bool = False


class AnomalyWatchdogUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "MUTED"] | None = None


class EvaluateAnomalyRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    observed_value: float


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "watchdog_name": row["watchdog_name"],
        "metric_key": row["metric_key"],
        "seasonality_period": int(row["seasonality_period"]),
        "z_threshold": float(row["z_threshold"]),
        "alert_channel": row["alert_channel"],
        "baseline_mean": float(row["baseline_mean"]),
        "baseline_std": float(row["baseline_std"]),
        "lower_band": payload.get("lower_band"),
        "upper_band": payload.get("upper_band"),
        "triggered_count": int(row["triggered_count"]),
        "webhook_secret_sealed": bool(row["sealed_webhook_secret_ct"]),
        "watchdog_sha256": row["watchdog_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f51_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F51 Proactive Anomaly & Threshold Watchdog"])

    async def _create_watchdog(
        request: Request, body: AnomalyWatchdogCreateRequest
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
            body.model_dump(exclude={"alert_webhook_secret"}),
        )
        if blocked is not None:
            return blocked

        series = body.baseline_series
        baseline_mean = sum(series) / len(series)
        baseline_std = math.sqrt(
            sum((x - baseline_mean) ** 2 for x in series) / len(series)
        )
        band_std = baseline_std if baseline_std > 1e-9 else 1.0
        lower_band = round(baseline_mean - body.z_threshold * band_std, 4)
        upper_band = round(baseline_mean + body.z_threshold * band_std, 4)

        payload = {
            "watchdog_name": body.watchdog_name,
            "metric_key": body.metric_key,
            "seasonality_period": body.seasonality_period,
            "z_threshold": body.z_threshold,
            "alert_channel": body.alert_channel,
            "baseline_mean": round(baseline_mean, 6),
            "baseline_std": round(baseline_std, 6),
            "lower_band": lower_band,
            "upper_band": upper_band,
            "sample_count": len(series),
        }
        payload_json = canonical_json(payload)
        watchdog_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")
        sealed_ct = (
            encrypt_aes_gcm(get_validated_signing_secret(), body.alert_webhook_secret)
            if body.alert_webhook_secret is not None
            else ""
        )

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_anomaly_watchdogs_f51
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

            rec_id = f"f51-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_anomaly_watchdogs_f51 (
                    id, tenant_id, idempotency_key, status,
                    watchdog_name, metric_key, seasonality_period, z_threshold,
                    alert_channel, baseline_mean, baseline_std, triggered_count,
                    sealed_webhook_secret_ct, watchdog_sha256, payload_json,
                    audit_checksum, schema_version, version, deleted_at,
                    created_at, updated_at
                ) VALUES (
                    ?, ?, ?, 'ACTIVE',
                    ?, ?, ?, ?,
                    ?, ?, ?, 0,
                    ?, ?, ?,
                    ?, ?, 1, NULL,
                    ?, ?
                )
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.watchdog_name,
                    body.metric_key,
                    body.seasonality_period,
                    body.z_threshold,
                    body.alert_channel,
                    baseline_mean,
                    baseline_std,
                    sealed_ct,
                    watchdog_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_anomaly_watchdogs_f51 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "watchdog.create",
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
                    "watchdog.created",
                    {
                        "watchdog_name": body.watchdog_name,
                        "metric_key": body.metric_key,
                        "alert_channel": body.alert_channel,
                        "lower_band": lower_band,
                        "upper_band": upper_band,
                        "p95_sla_met": elapsed < 100.0,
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
                "p95_sla_met": elapsed < 100.0,
                "record": _row_to_record(row),
                "events": events,
            },
        )

    async def _list_watchdogs(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_anomaly_watchdogs_f51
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

    @router.post("/api/v2/rj_metabase/anomaly-watchdogs")
    async def create_watchdog(
        request: Request, body: AnomalyWatchdogCreateRequest
    ) -> Any:
        return await _create_watchdog(request, body)

    @router.post("/api/v2/rj_metabase/proactive-anomaly-threshold-watchdog")
    async def create_watchdog_alias(
        request: Request, body: AnomalyWatchdogCreateRequest
    ) -> Any:
        return await _create_watchdog(request, body)

    @router.get("/api/v2/rj_metabase/anomaly-watchdogs")
    async def list_watchdogs(request: Request) -> Any:
        return await _list_watchdogs(request)

    @router.get("/api/v2/rj_metabase/proactive-anomaly-threshold-watchdog")
    async def list_watchdogs_alias(request: Request) -> Any:
        return await _list_watchdogs(request)

    @router.get("/api/v2/rj_metabase/anomaly-watchdogs/{record_id}")
    async def get_watchdog(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_anomaly_watchdogs_f51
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

    @router.patch("/api/v2/rj_metabase/anomaly-watchdogs/{record_id}")
    async def update_watchdog(
        record_id: str, request: Request, body: AnomalyWatchdogUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_anomaly_watchdogs_f51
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
                UPDATE rj_metabase_anomaly_watchdogs_f51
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
                "SELECT * FROM rj_metabase_anomaly_watchdogs_f51 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/anomaly-watchdogs/{record_id}/evaluate")
    async def evaluate_watchdog(
        record_id: str, request: Request, body: EvaluateAnomalyRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_anomaly_watchdogs_f51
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
            mean = float(row["baseline_mean"])
            std = float(row["baseline_std"])
            z_threshold = float(row["z_threshold"])
            band_std = std if std > 1e-9 else 1.0
            lower_band = round(mean - z_threshold * band_std, 4)
            upper_band = round(mean + z_threshold * band_std, 4)
            z_score = round((body.observed_value - mean) / band_std, 4)
            is_anomaly = abs(z_score) >= z_threshold
            severity = (
                "CRITICAL"
                if abs(z_score) >= z_threshold * 1.5
                else ("WARNING" if is_anomaly else "NONE")
            )
            result_row = row
            if is_anomaly:
                new_triggered = int(row["triggered_count"]) + 1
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
                    UPDATE rj_metabase_anomaly_watchdogs_f51
                    SET triggered_count = ?, audit_checksum = ?,
                        version = ?, updated_at = ?
                    WHERE id = ? AND tenant_id = ?
                    """,
                    (
                        new_triggered,
                        checksum,
                        new_version,
                        now,
                        record_id,
                        principal.tenant_id,
                    ),
                )
                result_row = conn.execute(
                    "SELECT * FROM rj_metabase_anomaly_watchdogs_f51 WHERE id = ?",
                    (record_id,),
                ).fetchone()
        elapsed = measure_ms(t0)
        if is_anomaly:
            ctx.db.record_usage(
                principal.tenant_id,
                FEATURE_ID,
                principal.actor_id,
                record_id,
                1,
                "watchdog.anomaly_triggered",
                elapsed,
            )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "is_anomaly": is_anomaly,
                "z_score": z_score,
                "severity": severity,
                "lower_band": lower_band,
                "upper_band": upper_band,
                "record": _row_to_record(result_row),
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/anomaly-watchdogs/{record_id}")
    async def delete_watchdog(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_anomaly_watchdogs_f51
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

    @router.get("/api/v2/rj_metabase/anomaly-watchdogs/{record_id}/stream")
    async def stream_watchdog(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_anomaly_watchdogs_f51
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
