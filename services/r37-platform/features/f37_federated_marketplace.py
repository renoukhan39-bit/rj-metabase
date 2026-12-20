"""Feature 37 (R37-F37) — Cross-Org Federated Sharing & Data Marketplace (4-layer production implementation)."""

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

FEATURE_ID = "R37-F37"
EVENT_TYPE = "com.strataiq.r37.cross_org_federated_sharing_data_marketplace.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/cross-org-federated-sharing-data-marketplace"
HANDSHAKE_PURPOSE = "r37-f37-federation-handshake"

ALLOWED_FED_CAPS = frozenset(
    {"delta_share_read", "arrow_flight_stream", "semantic_metric_sub", "audit_mirror"}
)


class FederationCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    partner_org_id: str = Field(..., min_length=3, max_length=96)
    partner_endpoint: str = Field(..., min_length=10, max_length=256)
    dataset_slug: str = Field(..., min_length=2, max_length=128)
    offered_capabilities: list[str] = Field(..., min_length=1, max_length=10)
    federation_shared_secret: str | None = Field(
        default=None, min_length=12, max_length=256
    )
    stream: bool = False

    @field_validator("partner_endpoint")
    @classmethod
    def _check_https(cls, v: str) -> str:
        if not v.startswith("https://"):
            raise ValueError("partner_endpoint must use https://")
        return v

    @field_validator("offered_capabilities")
    @classmethod
    def _check_caps(cls, caps: list[str]) -> list[str]:
        cleaned = sorted({c.strip() for c in caps if c.strip()})
        bad = [c for c in cleaned if c not in ALLOWED_FED_CAPS]
        if bad:
            raise ValueError(f"unsupported federation capabilities: {', '.join(bad)}")
        return cleaned


class FederationUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "SUSPENDED", "REVOKED"] | None = None


class NegotiateRequest(BaseModel):
    requested_capabilities: list[str] = Field(..., min_length=1, max_length=10)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "partner_org_id": row["partner_org_id"],
        "partner_endpoint": row["partner_endpoint"],
        "dataset_slug": row["dataset_slug"],
        "offered_capabilities": payload.get("offered_capabilities", []),
        "handshake_ed25519": row["handshake_ed25519"],
        "shared_secret_sealed": bool(row["sealed_shared_secret_ct"]),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f37_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F37 Federated Sharing & Marketplace"])

    async def _create_link(request: Request, body: FederationCreateRequest) -> Any:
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
            body.model_dump(exclude={"federation_shared_secret"}),
        )
        if blocked is not None:
            return blocked

        payload = {
            "partner_org_id": body.partner_org_id,
            "partner_endpoint": body.partner_endpoint,
            "dataset_slug": body.dataset_slug,
            "offered_capabilities": body.offered_capabilities,
        }
        payload_json = canonical_json(payload)
        secret = get_validated_signing_secret()
        handshake_sig = sign_ed25519_hex(secret, HANDSHAKE_PURPOSE, payload_json)
        sealed_secret = (
            encrypt_aes_gcm(secret, body.federation_shared_secret)
            if body.federation_shared_secret
            else ""
        )

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_ecosystem_federation_links_f37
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

            rec_id = f"f37-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_ecosystem_federation_links_f37 (
                    id, tenant_id, idempotency_key, status,
                    partner_org_id, partner_endpoint, dataset_slug,
                    handshake_ed25519, sealed_shared_secret_ct,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.partner_org_id,
                    body.partner_endpoint,
                    body.dataset_slug,
                    handshake_sig,
                    sealed_secret,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_ecosystem_federation_links_f37 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            len(body.offered_capabilities),
            "federation.link_create",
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
                    "federation.signed",
                    {"partner": body.partner_org_id, "sla_met": elapsed < 50.0},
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

    async def _list_links(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_ecosystem_federation_links_f37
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

    @router.post("/api/v2/rj_metabase/federated-sharing")
    async def create_link(request: Request, body: FederationCreateRequest) -> Any:
        return await _create_link(request, body)

    @router.post("/api/v2/rj_metabase/cross-org-federated-sharing-data-marketplace")
    async def create_link_alias(request: Request, body: FederationCreateRequest) -> Any:
        return await _create_link(request, body)

    @router.get("/api/v2/rj_metabase/federated-sharing")
    async def list_links(request: Request) -> Any:
        return await _list_links(request)

    @router.get("/api/v2/rj_metabase/cross-org-federated-sharing-data-marketplace")
    async def list_links_alias(request: Request) -> Any:
        return await _list_links(request)

    @router.get("/api/v2/rj_metabase/federated-sharing/{record_id}")
    async def get_link(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_ecosystem_federation_links_f37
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

    @router.patch("/api/v2/rj_metabase/federated-sharing/{record_id}")
    async def update_link(
        record_id: str, request: Request, body: FederationUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_ecosystem_federation_links_f37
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
                UPDATE rj_metabase_ecosystem_federation_links_f37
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
                "SELECT * FROM rj_metabase_ecosystem_federation_links_f37 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/federated-sharing/{record_id}/negotiate")
    async def negotiate_capabilities(
        record_id: str, request: Request, body: NegotiateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_ecosystem_federation_links_f37
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        payload = json.loads(row["payload_json"])
        offered = set(payload.get("offered_capabilities", []))
        agreed = sorted(offered & set(body.requested_capabilities))
        secret = get_validated_signing_secret()
        sig_ok = verify_ed25519_hex(
            secret, HANDSHAKE_PURPOSE, row["payload_json"], row["handshake_ed25519"]
        )
        elapsed = measure_ms(t0)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "handshake_valid": sig_ok and row["status"] == "ACTIVE",
                "negotiated_capabilities": agreed,
                "negotiation_sla_met": elapsed < 50.0,
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/federated-sharing/{record_id}")
    async def delete_link(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_ecosystem_federation_links_f37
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

    @router.get("/api/v2/rj_metabase/federated-sharing/{record_id}/stream")
    async def stream_link(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_ecosystem_federation_links_f37
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
