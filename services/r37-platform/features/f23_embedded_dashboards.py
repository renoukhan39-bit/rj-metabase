"""Feature 23 (R37-F23) — R37 Embedded Analytics & Executive Dashboards (4-layer production implementation)."""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
    get_validated_signing_secret,
    hmac_sha256_hex,
    sign_ed25519_hex,
    utc_now_iso,
    verify_ed25519_hex,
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

FEATURE_ID = "R37-F23"
EVENT_TYPE = "com.strataiq.r37.r37_embedded_analytics_executive_dashboards.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/r37-embedded-analytics-executive-dashboards"
ED25519_PURPOSE = "r37-f23-embed-token"


class EmbedDashboardCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    dashboard_slug: str = Field(..., min_length=2, max_length=128)
    allowed_widgets: list[str] = Field(..., min_length=1, max_length=50)
    ttl_seconds: int = Field(default=900, ge=60, le=3600)
    theme: Literal["light", "dark", "auto"] = "light"
    stream: bool = False


class EmbedDashboardUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "REVOKED"] | None = None
    allowed_widgets: list[str] | None = None


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "dashboard_slug": row["dashboard_slug"],
        "ttl_seconds": int(row["ttl_seconds"]),
        "expires_at": row["expires_at"],
        "embed_token_hmac": row["embed_token_hmac"],
        "signed_claim_ed25519": row["signed_claim_ed25519"],
        "allowed_widgets": payload.get("allowed_widgets", []),
        "theme": payload.get("theme", "light"),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f23_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F23 Embedded Analytics & Dashboards"])

    async def _create_embed(request: Request, body: EmbedDashboardCreateRequest) -> Any:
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

        widgets = sorted(set(body.allowed_widgets))
        payload = {
            "dashboard_slug": body.dashboard_slug,
            "allowed_widgets": widgets,
            "ttl_seconds": body.ttl_seconds,
            "theme": body.theme,
        }
        payload_json = canonical_json(payload)
        secret = get_validated_signing_secret()

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_report_schedules_f23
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

            rec_id = f"f23-{uuid.uuid4().hex[:12]}"
            now_dt = datetime.now(UTC)
            now = now_dt.isoformat().replace("+00:00", "Z")
            expires_at = (
                (now_dt + timedelta(seconds=body.ttl_seconds))
                .isoformat()
                .replace("+00:00", "Z")
            )
            claim = canonical_json(
                {
                    "tenant_id": principal.tenant_id,
                    "dashboard_slug": body.dashboard_slug,
                    "allowed_widgets": widgets,
                    "expires_at": expires_at,
                }
            )
            token_hmac = hmac_sha256_hex(secret, f"{ED25519_PURPOSE}:{claim}")
            sig_ed25519 = sign_ed25519_hex(secret, ED25519_PURPOSE, claim)
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_report_schedules_f23 (
                    id, tenant_id, idempotency_key, status,
                    dashboard_slug, ttl_seconds, expires_at,
                    embed_token_hmac, signed_claim_ed25519,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.dashboard_slug,
                    body.ttl_seconds,
                    expires_at,
                    token_hmac,
                    sig_ed25519,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_report_schedules_f23 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "embed.mint_token",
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
                    "embed.minted",
                    {"dashboard_slug": body.dashboard_slug, "ttl": body.ttl_seconds},
                ),
                ("signature.ed25519_issued", {"expires_at": expires_at}),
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

    async def _list_embeds(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_report_schedules_f23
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

    @router.post("/api/v2/rj_metabase/embedded-dashboards")
    async def create_embed(request: Request, body: EmbedDashboardCreateRequest) -> Any:
        return await _create_embed(request, body)

    @router.post("/api/v2/rj_metabase/r37-embedded-analytics-executive-dashboards")
    async def create_embed_alias(
        request: Request, body: EmbedDashboardCreateRequest
    ) -> Any:
        return await _create_embed(request, body)

    @router.get("/api/v2/rj_metabase/embedded-dashboards")
    async def list_embeds(request: Request) -> Any:
        return await _list_embeds(request)

    @router.get("/api/v2/rj_metabase/r37-embedded-analytics-executive-dashboards")
    async def list_embeds_alias(request: Request) -> Any:
        return await _list_embeds(request)

    @router.get("/api/v2/rj_metabase/embedded-dashboards/{record_id}")
    async def get_embed(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_report_schedules_f23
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

    @router.patch("/api/v2/rj_metabase/embedded-dashboards/{record_id}")
    async def update_embed(
        record_id: str, request: Request, body: EmbedDashboardUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_report_schedules_f23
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
            if body.allowed_widgets is not None:
                payload["allowed_widgets"] = sorted(set(body.allowed_widgets))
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
                UPDATE rj_metabase_report_schedules_f23
                SET status = ?, payload_json = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_report_schedules_f23 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/embedded-dashboards/{record_id}/verify-token")
    async def verify_embed_token(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_report_schedules_f23
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        payload = json.loads(row["payload_json"])
        claim = canonical_json(
            {
                "tenant_id": row["tenant_id"],
                "dashboard_slug": row["dashboard_slug"],
                "allowed_widgets": payload.get("allowed_widgets", []),
                "expires_at": row["expires_at"],
            }
        )
        secret = get_validated_signing_secret()
        sig_ok = verify_ed25519_hex(
            secret, ED25519_PURPOSE, claim, row["signed_claim_ed25519"]
        )
        not_expired = row["expires_at"] > utc_now_iso()
        active = row["status"] == "ACTIVE"
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "signature_valid": sig_ok,
                "not_expired": not_expired,
                "active": active,
                "token_valid": sig_ok and not_expired and active,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.delete("/api/v2/rj_metabase/embedded-dashboards/{record_id}")
    async def delete_embed(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_report_schedules_f23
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

    @router.get("/api/v2/rj_metabase/embedded-dashboards/{record_id}/stream")
    async def stream_embed(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_report_schedules_f23
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
