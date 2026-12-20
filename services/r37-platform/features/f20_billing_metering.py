"""Feature 20 (R37-F20) — Stripe/Usage Metering & Self-Serve Billing (4-layer production implementation)."""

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

FEATURE_ID = "R37-F20"
EVENT_TYPE = "com.strataiq.r37.stripe_usage_metering_self_serve_billing.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/stripe-usage-metering-self-serve-billing"


class BillingEntitlementCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    plan_tier: Literal["free", "pro", "team", "enterprise"] = "pro"
    stripe_customer_ref: str = Field(..., min_length=4, max_length=128)
    monthly_unit_quota: int = Field(default=10000, ge=1, le=100000000)
    overage_allowed: bool = False
    stripe_webhook_secret: str | None = Field(
        default=None, min_length=12, max_length=256
    )
    stream: bool = False


class BillingEntitlementUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    plan_tier: Literal["free", "pro", "team", "enterprise"] | None = None
    monthly_unit_quota: int | None = Field(default=None, ge=1, le=100000000)
    overage_allowed: bool | None = None
    status: Literal["ACTIVE", "PAST_DUE", "SUSPENDED"] | None = None


class MeterUsageRequest(BaseModel):
    units: int = Field(..., ge=1, le=1000000)
    operation: str = Field(default="query.execute", min_length=2, max_length=64)


class EntitlementCheckRequest(BaseModel):
    requested_units: int = Field(default=1, ge=1, le=1000000)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    quota = int(row["monthly_unit_quota"])
    consumed = int(row["consumed_units"])
    remaining = max(0, quota - consumed)
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "plan_tier": row["plan_tier"],
        "stripe_customer_ref": row["stripe_customer_ref"],
        "monthly_unit_quota": quota,
        "consumed_units": consumed,
        "remaining_units": remaining,
        "overage_allowed": bool(payload.get("overage_allowed", False)),
        "stripe_secret_sealed": bool(row["sealed_stripe_secret_ct"]),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f20_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F20 Stripe Usage Metering & Billing"])

    async def _create_entitlement(
        request: Request, body: BillingEntitlementCreateRequest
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
            body.model_dump(exclude={"stripe_webhook_secret"}),
        )
        if blocked is not None:
            return blocked

        secret = get_validated_signing_secret()
        sealed_stripe = (
            encrypt_aes_gcm(secret, body.stripe_webhook_secret)
            if body.stripe_webhook_secret
            else ""
        )
        payload = {
            "plan_tier": body.plan_tier,
            "stripe_customer_ref": body.stripe_customer_ref,
            "monthly_unit_quota": body.monthly_unit_quota,
            "overage_allowed": body.overage_allowed,
        }
        payload_json = canonical_json(payload)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_billing_entitlements_f20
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

            rec_id = f"f20-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_billing_entitlements_f20 (
                    id, tenant_id, idempotency_key, status,
                    plan_tier, stripe_customer_ref, monthly_unit_quota, consumed_units,
                    sealed_stripe_secret_ct, payload_json, audit_checksum,
                    schema_version, version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, 0, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.plan_tier,
                    body.stripe_customer_ref,
                    body.monthly_unit_quota,
                    sealed_stripe,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_billing_entitlements_f20 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "billing.provision_entitlement",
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
                    "billing.entitlement_created",
                    {"plan_tier": body.plan_tier, "quota": body.monthly_unit_quota},
                ),
                ("stripe.webhook_sealed", {"sealed": bool(sealed_stripe)}),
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

    async def _list_entitlements(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_billing_entitlements_f20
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

    @router.post("/api/v2/rj_metabase/billing-entitlements")
    async def create_entitlement(
        request: Request, body: BillingEntitlementCreateRequest
    ) -> Any:
        return await _create_entitlement(request, body)

    @router.post("/api/v2/rj_metabase/stripe-usage-metering-self-serve-billing")
    async def create_entitlement_alias(
        request: Request, body: BillingEntitlementCreateRequest
    ) -> Any:
        return await _create_entitlement(request, body)

    @router.get("/api/v2/rj_metabase/billing-entitlements")
    async def list_entitlements(request: Request) -> Any:
        return await _list_entitlements(request)

    @router.get("/api/v2/rj_metabase/stripe-usage-metering-self-serve-billing")
    async def list_entitlements_alias(request: Request) -> Any:
        return await _list_entitlements(request)

    @router.get("/api/v2/rj_metabase/billing-entitlements/{record_id}")
    async def get_entitlement(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_billing_entitlements_f20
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

    @router.patch("/api/v2/rj_metabase/billing-entitlements/{record_id}")
    async def update_entitlement(
        record_id: str, request: Request, body: BillingEntitlementUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_billing_entitlements_f20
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
            new_tier = body.plan_tier or row["plan_tier"]
            new_quota = (
                body.monthly_unit_quota
                if body.monthly_unit_quota is not None
                else int(row["monthly_unit_quota"])
            )
            if body.overage_allowed is not None:
                payload["overage_allowed"] = body.overage_allowed
            payload["plan_tier"] = new_tier
            payload["monthly_unit_quota"] = new_quota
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
                UPDATE rj_metabase_billing_entitlements_f20
                SET status = ?, plan_tier = ?, monthly_unit_quota = ?,
                    payload_json = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_tier,
                    new_quota,
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_billing_entitlements_f20 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/billing-entitlements/{record_id}/meter")
    async def meter_usage(
        record_id: str, request: Request, body: MeterUsageRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_billing_entitlements_f20
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID}
                )
            payload = json.loads(row["payload_json"])
            quota = int(row["monthly_unit_quota"])
            consumed = int(row["consumed_units"])
            overage_allowed = bool(payload.get("overage_allowed", False))
            if row["status"] != "ACTIVE":
                return no_store_json(
                    403,
                    {"error": "BILLING_ACCOUNT_INACTIVE", "status": row["status"]},
                )
            if consumed + body.units > quota and not overage_allowed:
                return no_store_json(
                    402,
                    {
                        "error": "QUOTA_EXCEEDED",
                        "monthly_unit_quota": quota,
                        "consumed_units": consumed,
                        "requested_units": body.units,
                    },
                )
            new_consumed = consumed + body.units
            now = utc_now_iso()
            conn.execute(
                """
                UPDATE rj_metabase_billing_entitlements_f20
                SET consumed_units = ?, version = version + 1, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (new_consumed, now, record_id, principal.tenant_id),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_billing_entitlements_f20 WHERE id = ?",
                (record_id,),
            ).fetchone()
        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            record_id,
            body.units,
            body.operation,
            elapsed,
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "metered_units": body.units,
                "latency_ms": elapsed,
                "record": _row_to_record(updated),
            },
        )

    @router.post(
        "/api/v2/rj_metabase/billing-entitlements/{record_id}/check-entitlement"
    )
    async def check_entitlement(
        record_id: str, request: Request, body: EntitlementCheckRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_billing_entitlements_f20
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        payload = json.loads(row["payload_json"])
        quota = int(row["monthly_unit_quota"])
        consumed = int(row["consumed_units"])
        overage_allowed = bool(payload.get("overage_allowed", False))
        entitled = row["status"] == "ACTIVE" and (
            consumed + body.requested_units <= quota or overage_allowed
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "entitled": entitled,
                "remaining_units": max(0, quota - consumed),
                "overage_allowed": overage_allowed,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.delete("/api/v2/rj_metabase/billing-entitlements/{record_id}")
    async def delete_entitlement(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_billing_entitlements_f20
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

    @router.get("/api/v2/rj_metabase/billing-entitlements/{record_id}/stream")
    async def stream_entitlement(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_billing_entitlements_f20
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
