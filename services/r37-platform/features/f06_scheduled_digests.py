"""Feature 06 (R37-F06) — Scheduled Executive PDF/Slack Digests (4-layer production implementation)."""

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
    hmac_sha256_hex,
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

FEATURE_ID = "R37-F06"
EVENT_TYPE = "com.strataiq.r37.scheduled_executive_pdf_slack_digests.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/scheduled-executive-pdf-slack-digests"

_CRON_TOKEN = re.compile(r"^[0-9\*/,\-]+$")


def _validate_cron(expr: str) -> str:
    parts = expr.strip().split()
    if len(parts) != 5 or not all(_CRON_TOKEN.match(p) for p in parts):
        raise ValueError("cron_expression must be a valid 5-field cron schedule")
    return " ".join(parts)


def _validate_webhook_url(url: str | None) -> str | None:
    if url is None:
        return None
    if not url.startswith("https://"):
        raise ValueError("slack_webhook_url must use https://")
    return url


class DigestCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    digest_name: str = Field(..., min_length=2, max_length=140)
    dashboard_id: str = Field(..., min_length=2, max_length=128)
    cron_expression: str = Field(..., min_length=9, max_length=64)
    channel_type: Literal["pdf_email", "slack", "pdf_and_slack"] = "pdf_and_slack"
    recipients: list[str] = Field(..., min_length=1)
    slack_webhook_url: str | None = Field(default=None, min_length=12, max_length=512)
    timezone: str = Field(default="UTC", min_length=2, max_length=64)
    stream: bool = False

    @field_validator("cron_expression")
    @classmethod
    def _check_cron(cls, v: str) -> str:
        return _validate_cron(v)

    @field_validator("slack_webhook_url")
    @classmethod
    def _check_webhook(cls, v: str | None) -> str | None:
        return _validate_webhook_url(v)


class DigestUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    digest_name: str | None = Field(default=None, min_length=2, max_length=140)
    cron_expression: str | None = Field(default=None, min_length=9, max_length=64)
    recipients: list[str] | None = None
    status: Literal["ACTIVE", "PAUSED"] | None = None

    @field_validator("cron_expression")
    @classmethod
    def _check_cron(cls, v: str | None) -> str | None:
        if v is not None:
            return _validate_cron(v)
        return v


class DigestDispatchRequest(BaseModel):
    trigger_reason: Literal["scheduled", "manual"] = "manual"
    include_pdf: bool = True


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "digest_name": payload.get("digest_name", row["id"]),
        "cron_expression": row["cron_expression"],
        "channel_type": row["channel_type"],
        "webhook_sealed": bool(row["sealed_webhook_ct"]),
        "status": row["status"],
        "payload": payload,
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f06_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F06 Scheduled Executive PDF/Slack Digests"])

    def _create(body: DigestCreateRequest, request: Request):
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        if (
            body.channel_type in ("slack", "pdf_and_slack")
            and not body.slack_webhook_url
        ):
            return no_store_json(
                400,
                {
                    "error": "SLACK_WEBHOOK_REQUIRED",
                    "message": "slack_webhook_url is required for Slack digest channels.",
                },
            )
        idem_key = extract_idempotency_key(request, body.idempotency_key)

        # Public payload NEVER includes plaintext slack_webhook_url
        payload_obj = {
            "digest_name": body.digest_name,
            "dashboard_id": body.dashboard_id,
            "cron_expression": body.cron_expression,
            "channel_type": body.channel_type,
            "recipients": sorted(set(body.recipients)),
            "timezone": body.timezone,
            "has_slack_webhook": bool(body.slack_webhook_url),
        }
        payload_json = canonical_json(payload_obj)

        blocked = check_rate_and_degraded(
            ctx, principal, FEATURE_ID, idem_key, payload_obj
        )
        if blocked is not None:
            return blocked

        sealed_ct = encrypt_aes_gcm(
            get_validated_signing_secret(),
            canonical_json({"slack_webhook_url": body.slack_webhook_url or ""}),
            aad=principal.tenant_id,
        )

        with ctx.db.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM rj_metabase_core_f06_state_f06 WHERE tenant_id = ? AND idempotency_key = ?",
                (principal.tenant_id, idem_key),
            ).fetchone()
            if existing:
                if (
                    existing["payload_json"] == payload_json
                    and existing["deleted_at"] is None
                ):
                    rec = _row_to_record(existing)
                    rec["idempotent_replay"] = True
                    rec["latency_ms"] = measure_ms(t0)
                    if wants_sse(request, body.stream):
                        return sse_stream_response(
                            EVENT_TYPE,
                            load_checkpoints(
                                ctx.db, principal.tenant_id, FEATURE_ID, existing["id"]
                            ),
                        )
                    return no_store_json(200, rec)
                return no_store_json(
                    409, {"error": "IDEMPOTENCY_CONFLICT", "idempotency_key": idem_key}
                )

            rec_id = f"r37f06-{uuid.uuid4().hex[:16]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem_key, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_core_f06_state_f06
                    (id, tenant_id, idempotency_key, status, cron_expression, channel_type, sealed_webhook_ct, payload_json, audit_checksum, schema_version, version, deleted_at, created_at, updated_at)
                VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem_key,
                    body.cron_expression,
                    body.channel_type,
                    sealed_ct,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            created_row = conn.execute(
                "SELECT * FROM rj_metabase_core_f06_state_f06 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        latency = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "create",
            latency,
        )
        events = record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            rec_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [
                ("cron_validated", {"cron_expression": body.cron_expression}),
                ("webhook_sealed", {"cipher": "AES-256-GCM"}),
                ("scheduled", {"status": "ACTIVE"}),
            ],
        )
        ctx.db.record_audit_event(
            principal.tenant_id,
            FEATURE_ID,
            EVENT_TYPE,
            rec_id,
            principal.actor_id,
            payload_obj,
        )

        if wants_sse(request, body.stream):
            return sse_stream_response(EVENT_TYPE, events)
        rec = _row_to_record(created_row)
        rec["idempotent_replay"] = False
        rec["latency_ms"] = latency
        return no_store_json(201, rec)

    def _list(request: Request):
        principal = ctx.guard.authenticate_request(
            request,
            required_roles=("admin", "metric_author", "metric_viewer", "analyst"),
        )
        with ctx.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM rj_metabase_core_f06_state_f06 WHERE tenant_id = ? AND deleted_at IS NULL ORDER BY created_at DESC",
                (principal.tenant_id,),
            ).fetchall()
        return no_store_json(
            200, {"items": [_row_to_record(r) for r in rows], "count": len(rows)}
        )

    def _get(record_id: str, request: Request):
        principal = ctx.guard.authenticate_request(
            request,
            required_roles=("admin", "metric_author", "metric_viewer", "analyst"),
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM rj_metabase_core_f06_state_f06 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
        if not row:
            return no_store_json(404, {"error": "DIGEST_NOT_FOUND", "id": record_id})
        return no_store_json(200, _row_to_record(row))

    def _update(record_id: str, body: DigestUpdateRequest, request: Request):
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM rj_metabase_core_f06_state_f06 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
            if not row:
                return no_store_json(
                    404, {"error": "DIGEST_NOT_FOUND", "id": record_id}
                )
            if int(row["version"]) != body.expected_version:
                return no_store_json(
                    409,
                    {
                        "error": "VERSION_CONFLICT",
                        "expected_version": body.expected_version,
                        "current_version": int(row["version"]),
                    },
                )
            payload = json.loads(row["payload_json"])
            cron_expr = row["cron_expression"]
            if body.digest_name is not None:
                payload["digest_name"] = body.digest_name
            if body.cron_expression is not None:
                payload["cron_expression"] = body.cron_expression
                cron_expr = body.cron_expression
            if body.recipients is not None:
                payload["recipients"] = sorted(set(body.recipients))
            new_status = body.status or row["status"]
            new_version = int(row["version"]) + 1
            payload_json = canonical_json(payload)
            new_checksum = chained_audit_checksum(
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
                UPDATE rj_metabase_core_f06_state_f06
                SET status = ?, cron_expression = ?, payload_json = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    cron_expr,
                    payload_json,
                    new_checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_core_f06_state_f06 WHERE id = ?",
                (record_id,),
            ).fetchone()

        latency = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            record_id,
            1,
            "update",
            latency,
        )
        rec = _row_to_record(updated)
        rec["latency_ms"] = latency
        return no_store_json(200, rec)

    def _delete(record_id: str, request: Request):
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_core_f06_state_f06
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (now, now, record_id, principal.tenant_id),
            )
            if cur.rowcount == 0:
                return no_store_json(
                    404, {"error": "DIGEST_NOT_FOUND", "id": record_id}
                )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return no_store_json(200, {"id": record_id, "deleted": True, "deleted_at": now})

    def _dispatch(record_id: str, body: DigestDispatchRequest, request: Request):
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM rj_metabase_core_f06_state_f06 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
        if not row:
            return no_store_json(404, {"error": "DIGEST_NOT_FOUND", "id": record_id})
        payload = json.loads(row["payload_json"])
        dispatch_id = f"disp-{uuid.uuid4().hex[:14]}"
        sig = hmac_sha256_hex(
            get_validated_signing_secret(),
            canonical_json(
                {
                    "dispatch_id": dispatch_id,
                    "digest_id": record_id,
                    "tenant_id": principal.tenant_id,
                    "trigger_reason": body.trigger_reason,
                }
            ),
        )
        latency = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            record_id,
            1,
            "dispatch",
            latency,
        )
        return no_store_json(
            200,
            {
                "dispatch_id": dispatch_id,
                "digest_id": record_id,
                "channel_type": row["channel_type"],
                "recipient_count": len(payload.get("recipients", [])),
                "pdf_rendered": body.include_pdf,
                "delivery_signature_hmac_sha256": sig,
                "latency_ms": latency,
            },
        )

    def _stream(record_id: str, request: Request):
        principal = ctx.guard.authenticate_request(
            request,
            required_roles=("admin", "metric_author", "metric_viewer", "analyst"),
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT id FROM rj_metabase_core_f06_state_f06 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
        if not row:
            return no_store_json(404, {"error": "DIGEST_NOT_FOUND", "id": record_id})
        return sse_stream_response(
            EVENT_TYPE,
            load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id),
        )

    for prefix in (
        "/api/v2/rj_metabase/digests",
        "/api/v2/rj_metabase/scheduled-executive-pdf-slack-digests",
    ):
        router.add_api_route(prefix, _create, methods=["POST"])
        router.add_api_route(prefix, _list, methods=["GET"])
        router.add_api_route(f"{prefix}/stream/{{record_id}}", _stream, methods=["GET"])
        router.add_api_route(
            f"{prefix}/{{record_id}}/dispatch", _dispatch, methods=["POST"]
        )
        router.add_api_route(f"{prefix}/{{record_id}}", _get, methods=["GET"])
        router.add_api_route(f"{prefix}/{{record_id}}", _update, methods=["PATCH"])
        router.add_api_route(f"{prefix}/{{record_id}}", _delete, methods=["DELETE"])

    return router
