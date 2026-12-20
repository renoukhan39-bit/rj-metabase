"""Feature 63 (R37-F63) — Automated Warehouse Schema-Drift Alert."""

from __future__ import annotations

import json
import re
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

FEATURE_ID = "R37-F63"
EVENT_TYPE = "com.strataiq.r37.automated_warehouse_schema_drift_alert.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/automated-warehouse-schema-drift-alert"
TABLE_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_.]{1,63}$")


class SchemaDriftCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    monitor_slug: str = Field(..., min_length=3, max_length=96)
    target_table: str = Field(..., min_length=2, max_length=96)
    baseline_columns: dict[str, str] = Field(..., min_length=1, max_length=128)
    alert_channel: Literal["R03", "R25", "slack"] = "R03"
    retry_backoff_attempts: int = Field(default=3, ge=1, le=5)
    alert_webhook_secret: str | None = Field(
        default=None, min_length=12, max_length=256
    )
    stream: bool = False

    @field_validator("target_table")
    @classmethod
    def _validate_target_table(cls, value: str) -> str:
        if not TABLE_NAME_RE.fullmatch(value):
            raise ValueError("target_table must match ^[a-zA-Z_][a-zA-Z0-9_.]{1,63}$")
        return value


class SchemaDriftUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "ARCHIVED"] | None = None


class DiffSchemaRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    observed_columns: dict[str, str] = Field(..., min_length=1, max_length=128)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "monitor_slug": row["monitor_slug"],
        "target_table": row["target_table"],
        "baseline_columns": payload.get("baseline_columns", {}),
        "alert_channel": row["alert_channel"],
        "retry_backoff_attempts": int(row["retry_backoff_attempts"]),
        "drift_count": int(row["drift_count"]),
        "webhook_secret_sealed": bool(row["sealed_webhook_secret_ct"]),
        "monitor_sha256": row["monitor_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f63_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F63 Automated Warehouse Schema-Drift Alert"])

    async def _create_monitor(request: Request, body: SchemaDriftCreateRequest) -> Any:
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

        payload = {
            "monitor_slug": body.monitor_slug,
            "target_table": body.target_table,
            "baseline_columns": dict(sorted(body.baseline_columns.items())),
            "alert_channel": body.alert_channel,
            "retry_backoff_attempts": body.retry_backoff_attempts,
        }
        payload_json = canonical_json(payload)
        secret = get_validated_signing_secret()
        sealed_sec = (
            encrypt_aes_gcm(secret, body.alert_webhook_secret)
            if body.alert_webhook_secret
            else ""
        )
        monitor_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_schema_drift_f63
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

            rec_id = f"f63-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_schema_drift_f63 (
                    id, tenant_id, idempotency_key, status,
                    monitor_slug, target_table, alert_channel,
                    retry_backoff_attempts, drift_count,
                    sealed_webhook_secret_ct, monitor_sha256,
                    payload_json, audit_checksum, schema_version,
                    version, deleted_at, created_at, updated_at
                ) VALUES (
                    ?, ?, ?, 'ACTIVE',
                    ?, ?, ?,
                    ?, 0,
                    ?, ?,
                    ?, ?, ?,
                    1, NULL, ?, ?
                )
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.monitor_slug,
                    body.target_table,
                    body.alert_channel,
                    body.retry_backoff_attempts,
                    sealed_sec,
                    monitor_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_schema_drift_f63 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            len(body.baseline_columns),
            "schema_drift.create_monitor",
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
                    "schema_drift.monitor_registered",
                    {
                        "monitor_slug": body.monitor_slug,
                        "target_table": body.target_table,
                        "column_count": len(body.baseline_columns),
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

    async def _list_monitors(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_schema_drift_f63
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

    @router.post("/api/v2/rj_metabase/schema-drift")
    async def create_monitor(request: Request, body: SchemaDriftCreateRequest) -> Any:
        return await _create_monitor(request, body)

    @router.post("/api/v2/rj_metabase/automated-warehouse-schema-drift-alert")
    async def create_monitor_alias(
        request: Request, body: SchemaDriftCreateRequest
    ) -> Any:
        return await _create_monitor(request, body)

    @router.get("/api/v2/rj_metabase/schema-drift")
    async def list_monitors(request: Request) -> Any:
        return await _list_monitors(request)

    @router.get("/api/v2/rj_metabase/automated-warehouse-schema-drift-alert")
    async def list_monitors_alias(request: Request) -> Any:
        return await _list_monitors(request)

    @router.get("/api/v2/rj_metabase/schema-drift/{record_id}")
    async def get_monitor(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_schema_drift_f63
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

    @router.patch("/api/v2/rj_metabase/schema-drift/{record_id}")
    async def update_monitor(
        record_id: str, request: Request, body: SchemaDriftUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_schema_drift_f63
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
                UPDATE rj_metabase_schema_drift_f63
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
                "SELECT * FROM rj_metabase_schema_drift_f63 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/schema-drift/{record_id}/diff-schema")
    async def diff_schema(
        record_id: str, request: Request, body: DiffSchemaRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_schema_drift_f63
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
            baseline_columns: dict[str, str] = payload.get("baseline_columns", {})
            observed_columns = body.observed_columns

            dropped_columns = sorted(
                col for col in baseline_columns if col not in observed_columns
            )
            added_columns = sorted(
                col for col in observed_columns if col not in baseline_columns
            )
            type_changed_columns = [
                {
                    "column": col,
                    "expected": baseline_columns[col],
                    "observed": observed_columns[col],
                }
                for col in sorted(baseline_columns)
                if col in observed_columns
                and baseline_columns[col] != observed_columns[col]
            ]
            breaking_drift = bool(dropped_columns or type_changed_columns)

            if breaking_drift:
                new_drift_count = int(row["drift_count"]) + 1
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
                    UPDATE rj_metabase_schema_drift_f63
                    SET drift_count = ?, audit_checksum = ?,
                        version = ?, updated_at = ?
                    WHERE id = ? AND tenant_id = ?
                    """,
                    (
                        new_drift_count,
                        checksum,
                        new_version,
                        now,
                        record_id,
                        principal.tenant_id,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM rj_metabase_schema_drift_f63 WHERE id = ?",
                    (record_id,),
                ).fetchone()

        elapsed = measure_ms(t0)
        if breaking_drift:
            ctx.db.record_usage(
                principal.tenant_id,
                FEATURE_ID,
                principal.actor_id,
                record_id,
                len(dropped_columns) + len(type_changed_columns),
                "schema_drift.breaking_drift_detected",
                elapsed,
            )

        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "breaking_drift": breaking_drift,
                "dropped_columns": dropped_columns,
                "type_changed_columns": type_changed_columns,
                "added_columns": added_columns,
                "metadata_only": True,
                "record": _row_to_record(row),
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/schema-drift/{record_id}")
    async def delete_monitor(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_schema_drift_f63
                SET status = 'DELETED', deleted_at = ?,
                    updated_at = ?, version = version + 1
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

    @router.get("/api/v2/rj_metabase/schema-drift/{record_id}/stream")
    async def stream_monitor(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_schema_drift_f63
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
