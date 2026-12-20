"""Feature 26 (R37-F26) — R25 Branded Email Edge & Inbound Reply Pipe (4-layer production implementation)."""

from __future__ import annotations

import re
import time
import uuid
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
    encrypt_aes_gcm,
    get_validated_signing_secret,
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

FEATURE_ID = "R37-F26"
EVENT_TYPE = "com.strataiq.r37.r25_branded_email_edge_inbound_reply_pipe.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/r25-branded-email-edge-inbound-reply-pipe"
DKIM_PURPOSE = "r37-f26-dkim-relay"

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9.-]+\.[a-z]{2,}$")


class EmailEdgeCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    sender_domain: str = Field(..., min_length=4, max_length=128)
    recipient_email: str = Field(..., min_length=5, max_length=160)
    subject: str = Field(..., min_length=2, max_length=200)
    mta_sts_mode: Literal["enforce", "testing"] = "enforce"
    relay_webhook_secret: str | None = Field(
        default=None, min_length=12, max_length=256
    )
    stream: bool = False

    @field_validator("sender_domain")
    @classmethod
    def _check_domain(cls, v: str) -> str:
        low = v.strip().lower()
        if not _DOMAIN_RE.match(low):
            raise ValueError("sender_domain must be a valid DNS domain")
        return low

    @field_validator("recipient_email")
    @classmethod
    def _check_email(cls, v: str) -> str:
        low = v.strip().lower()
        if not _EMAIL_RE.match(low):
            raise ValueError("recipient_email must be a valid email address")
        return low


class EmailEdgeUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "BOUNCED", "SUPPRESSED"] | None = None


def _row_to_record(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "sender_domain": row["sender_domain"],
        "recipient_email": row["recipient_email"],
        "subject": row["subject"],
        "dkim_signature_ed25519": row["dkim_signature_ed25519"],
        "mta_sts_mode": row["mta_sts_mode"],
        "relay_secret_sealed": bool(row["sealed_relay_secret_ct"]),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f26_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F26 Branded Email Edge & Reply Pipe"])

    async def _create_email(request: Request, body: EmailEdgeCreateRequest) -> Any:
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
            body.model_dump(exclude={"relay_webhook_secret"}),
        )
        if blocked is not None:
            return blocked

        payload = {
            "sender_domain": body.sender_domain,
            "recipient_email": body.recipient_email,
            "subject": body.subject,
            "mta_sts_mode": body.mta_sts_mode,
        }
        payload_json = canonical_json(payload)
        secret = get_validated_signing_secret()
        dkim_sig = sign_ed25519_hex(secret, DKIM_PURPOSE, payload_json)
        sealed_secret = (
            encrypt_aes_gcm(secret, body.relay_webhook_secret)
            if body.relay_webhook_secret
            else ""
        )

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_comms_delivery_log_f26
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

            rec_id = f"f26-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_comms_delivery_log_f26 (
                    id, tenant_id, idempotency_key, status,
                    sender_domain, recipient_email, subject,
                    dkim_signature_ed25519, mta_sts_mode, sealed_relay_secret_ct,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.sender_domain,
                    body.recipient_email,
                    body.subject,
                    dkim_sig,
                    body.mta_sts_mode,
                    sealed_secret,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_comms_delivery_log_f26 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "email_edge.enqueue",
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
                    "dkim.signed",
                    {"sender_domain": body.sender_domain, "mta_sts": body.mta_sts_mode},
                ),
                ("relay.enqueued", {"sla_met": elapsed < 120.0}),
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

    async def _list_emails(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_comms_delivery_log_f26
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

    @router.post("/api/v2/rj_metabase/email-edge")
    async def create_email(request: Request, body: EmailEdgeCreateRequest) -> Any:
        return await _create_email(request, body)

    @router.post("/api/v2/rj_metabase/r25-branded-email-edge-inbound-reply-pipe")
    async def create_email_alias(request: Request, body: EmailEdgeCreateRequest) -> Any:
        return await _create_email(request, body)

    @router.get("/api/v2/rj_metabase/email-edge")
    async def list_emails(request: Request) -> Any:
        return await _list_emails(request)

    @router.get("/api/v2/rj_metabase/r25-branded-email-edge-inbound-reply-pipe")
    async def list_emails_alias(request: Request) -> Any:
        return await _list_emails(request)

    @router.get("/api/v2/rj_metabase/email-edge/{record_id}")
    async def get_email(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_comms_delivery_log_f26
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

    @router.patch("/api/v2/rj_metabase/email-edge/{record_id}")
    async def update_email(
        record_id: str, request: Request, body: EmailEdgeUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_comms_delivery_log_f26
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
                UPDATE rj_metabase_comms_delivery_log_f26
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
                "SELECT * FROM rj_metabase_comms_delivery_log_f26 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/email-edge/{record_id}/verify-dkim")
    async def verify_dkim(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_comms_delivery_log_f26
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        secret = get_validated_signing_secret()
        sig_ok = verify_ed25519_hex(
            secret, DKIM_PURPOSE, row["payload_json"], row["dkim_signature_ed25519"]
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "dkim_valid": sig_ok,
                "mta_sts_enforced": row["mta_sts_mode"] == "enforce",
                "latency_ms": measure_ms(t0),
            },
        )

    @router.delete("/api/v2/rj_metabase/email-edge/{record_id}")
    async def delete_email(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_comms_delivery_log_f26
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

    @router.get("/api/v2/rj_metabase/email-edge/{record_id}/stream")
    async def stream_email(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_comms_delivery_log_f26
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
