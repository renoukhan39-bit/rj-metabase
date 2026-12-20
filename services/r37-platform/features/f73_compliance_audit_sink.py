"""Feature 73 (R37-F73) — Automated SOC2/HIPAA Query Audit Sink (4-layer production implementation)."""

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

FEATURE_ID = "R37-F73"
EVENT_TYPE = "com.strataiq.r37.automated_soc2_hipaa_query_audit_sink.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/automated-soc2-hipaa-query-audit-sink"


class AuditSinkCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    sink_slug: str = Field(..., min_length=3, max_length=96)
    compliance_standard: Literal["SOC2", "HIPAA", "ISO27001", "ALL"] = "SOC2"
    siem_target: Literal["R35", "clickhouse_zstd", "splunk_hec", "datadog"] = "R35"
    zstd_compression_level: int = Field(default=3, ge=1, le=22)
    siem_api_token: str | None = Field(default=None, min_length=12, max_length=256)
    stream: bool = False


class AuditSinkUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "ARCHIVED"] | None = None
    zstd_compression_level: int | None = Field(default=None, ge=1, le=22)


class IngestAuditEventRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    sql_text: str = Field(..., min_length=6, max_length=8000)
    ast_fingerprint: str = Field(..., min_length=8, max_length=128)
    subject_user_id: str = Field(..., min_length=2, max_length=96)
    rows_returned: int = Field(..., ge=0, le=100_000_000)
    pii_columns_accessed: list[str] = Field(default_factory=list, max_length=64)


def _row_to_record(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "sink_slug": row["sink_slug"],
        "compliance_standard": row["compliance_standard"],
        "siem_target": row["siem_target"],
        "zstd_compression_level": int(row["zstd_compression_level"]),
        "events_ingested": int(row["events_ingested"]),
        "last_event_hash": row["last_event_hash"],
        "siem_token_sealed": bool(row["sealed_siem_token_ct"]),
        "sink_sha256": row["sink_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f73_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F73 Automated SOC2/HIPAA Query Audit Sink"])

    async def _create_sink(request: Request, body: AuditSinkCreateRequest) -> Any:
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
            body.model_dump(exclude={"siem_api_token"}),
        )
        if blocked is not None:
            return blocked

        payload = {
            "sink_slug": body.sink_slug,
            "compliance_standard": body.compliance_standard,
            "siem_target": body.siem_target,
            "zstd_compression_level": body.zstd_compression_level,
        }
        payload_json = canonical_json(payload)
        secret = get_validated_signing_secret()
        sealed_token = (
            encrypt_aes_gcm(secret, body.siem_api_token) if body.siem_api_token else ""
        )
        sink_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")
        genesis_hash = sha256_hex(f"genesis:{principal.tenant_id}:{body.sink_slug}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_compliance_audit_sinks_f73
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

            rec_id = f"f73-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_compliance_audit_sinks_f73 (
                    id, tenant_id, idempotency_key, status,
                    sink_slug, compliance_standard, siem_target,
                    zstd_compression_level, events_ingested, last_event_hash,
                    sealed_siem_token_ct, sink_sha256, payload_json,
                    audit_checksum, schema_version, version, deleted_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.sink_slug,
                    body.compliance_standard,
                    body.siem_target,
                    body.zstd_compression_level,
                    genesis_hash,
                    sealed_token,
                    sink_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_compliance_audit_sinks_f73 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "audit_sink.create",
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
                    "audit_sink.created",
                    {
                        "compliance_standard": body.compliance_standard,
                        "siem_target": body.siem_target,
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

    async def _list_sinks(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_compliance_audit_sinks_f73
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

    @router.post("/api/v2/rj_metabase/compliance-audit-sinks")
    async def create_sink(request: Request, body: AuditSinkCreateRequest) -> Any:
        return await _create_sink(request, body)

    @router.post("/api/v2/rj_metabase/automated-soc2-hipaa-query-audit-sink")
    async def create_sink_alias(request: Request, body: AuditSinkCreateRequest) -> Any:
        return await _create_sink(request, body)

    @router.get("/api/v2/rj_metabase/compliance-audit-sinks")
    async def list_sinks(request: Request) -> Any:
        return await _list_sinks(request)

    @router.get("/api/v2/rj_metabase/automated-soc2-hipaa-query-audit-sink")
    async def list_sinks_alias(request: Request) -> Any:
        return await _list_sinks(request)

    @router.get("/api/v2/rj_metabase/compliance-audit-sinks/{sink_id}")
    async def get_sink(request: Request, sink_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_compliance_audit_sinks_f73
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (sink_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": sink_id}
            )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(row),
            },
        )

    @router.patch("/api/v2/rj_metabase/compliance-audit-sinks/{sink_id}")
    async def update_sink(
        request: Request, sink_id: str, body: AuditSinkUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_compliance_audit_sinks_f73
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (sink_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": sink_id},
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
            new_zstd = (
                body.zstd_compression_level
                if body.zstd_compression_level is not None
                else int(row["zstd_compression_level"])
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
                UPDATE rj_metabase_compliance_audit_sinks_f73
                SET status = ?, zstd_compression_level = ?, audit_checksum = ?,
                    version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    new_zstd,
                    new_checksum,
                    new_version,
                    now,
                    sink_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_compliance_audit_sinks_f73 WHERE id = ?",
                (sink_id,),
            ).fetchone()
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(updated),
            },
        )

    @router.post("/api/v2/rj_metabase/compliance-audit-sinks/{sink_id}/ingest-audit")
    async def ingest_audit_event(
        request: Request, sink_id: str, body: IngestAuditEventRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_compliance_audit_sinks_f73
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (sink_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": sink_id},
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

            prev_hash = str(row["last_event_hash"])
            sql_sha = sha256_hex(body.sql_text.strip())
            event_body = {
                "prev_hash": prev_hash,
                "sql_sha256": sql_sha,
                "ast_fingerprint": body.ast_fingerprint,
                "subject_user_id": body.subject_user_id,
                "rows_returned": body.rows_returned,
                "pii_columns_accessed": sorted(
                    {c.strip() for c in body.pii_columns_accessed if c.strip()}
                ),
            }
            event_hash = sha256_hex(
                f"{prev_hash}:{principal.tenant_id}:{canonical_json(event_body)}"
            )
            secret = get_validated_signing_secret()
            event_hmac = hmac.new(
                secret,
                f"{sink_id}:{event_hash}".encode(),
                hashlib.sha256,
            ).hexdigest()

            new_count = int(row["events_ingested"]) + 1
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
                UPDATE rj_metabase_compliance_audit_sinks_f73
                SET events_ingested = ?, last_event_hash = ?,
                    audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_count,
                    event_hash,
                    new_checksum,
                    new_version,
                    now,
                    sink_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_compliance_audit_sinks_f73 WHERE id = ?",
                (sink_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            sink_id,
            1,
            "audit_sink.ingest_audit",
            elapsed,
        )
        forensic_entry = {
            **event_body,
            "event_hash": event_hash,
            "siem_hmac_sha256": event_hmac,
            "compliance_standard": updated["compliance_standard"],
            "siem_target": updated["siem_target"],
            "immutable_chain_seq": new_count,
        }
        record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            sink_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [("audit_sink.event_chained", forensic_entry)],
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": elapsed,
                "forensic_entry": forensic_entry,
                "record": _row_to_record(updated),
            },
        )

    @router.delete("/api/v2/rj_metabase/compliance-audit-sinks/{sink_id}")
    async def delete_sink(request: Request, sink_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_compliance_audit_sinks_f73
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (sink_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": sink_id},
                )
            conn.execute(
                """
                UPDATE rj_metabase_compliance_audit_sinks_f73
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (now, now, sink_id, principal.tenant_id),
            )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, sink_id)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "deleted": True,
                "id": sink_id,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.get("/api/v2/rj_metabase/compliance-audit-sinks/{sink_id}/stream")
    async def stream_sink(request: Request, sink_id: str) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_compliance_audit_sinks_f73
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (sink_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": sink_id}
            )
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, sink_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
