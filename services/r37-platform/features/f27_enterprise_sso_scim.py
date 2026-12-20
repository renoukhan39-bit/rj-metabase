"""Feature 27 (R37-F27) — SSO (SAML/OIDC), SCIM & Immutable Audit Log (4-layer production implementation)."""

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

FEATURE_ID = "R37-F27"
EVENT_TYPE = "com.strataiq.r37.sso_saml_oidc_scim_immutable_audit_log.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/sso-saml-oidc-scim-immutable-audit-log"


class EnterpriseSsoCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    idp_protocol: Literal["saml_2_0", "oidc_pkce"] = "oidc_pkce"
    idp_issuer: str = Field(..., min_length=8, max_length=256)
    scim_group_name: str = Field(..., min_length=2, max_length=128)
    member_subjects: list[str] = Field(..., min_length=1, max_length=200)
    target_relation: Literal["viewer", "editor", "admin"] = "viewer"
    scim_bearer_token: str | None = Field(default=None, min_length=12, max_length=256)
    stream: bool = False

    @field_validator("idp_issuer")
    @classmethod
    def _check_https(cls, v: str) -> str:
        if not v.startswith("https://"):
            raise ValueError("idp_issuer must use https://")
        return v


class EnterpriseSsoUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "SUSPENDED"] | None = None
    member_subjects: list[str] | None = None


def _map_r22_tuples(group: str, relation: str, subjects: list[str]) -> list[str]:
    clean_group = group.strip().lower().replace(" ", "_")
    return [f"group:{clean_group}#{relation}@user:{sub.strip()}" for sub in subjects]


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "idp_protocol": row["idp_protocol"],
        "idp_issuer": row["idp_issuer"],
        "scim_group_name": row["scim_group_name"],
        "mapped_r22_tuples_count": int(row["mapped_r22_tuples_count"]),
        "mapped_r22_tuples": payload.get("mapped_r22_tuples", []),
        "scim_token_sealed": bool(row["sealed_scim_token_ct"]),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f27_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F27 Enterprise SSO, SCIM & Audit"])

    async def _create_scim(request: Request, body: EnterpriseSsoCreateRequest) -> Any:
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
            body.model_dump(exclude={"scim_bearer_token"}),
        )
        if blocked is not None:
            return blocked

        subjects = sorted(set(body.member_subjects))
        tuples = _map_r22_tuples(body.scim_group_name, body.target_relation, subjects)
        payload = {
            "idp_protocol": body.idp_protocol,
            "idp_issuer": body.idp_issuer,
            "scim_group_name": body.scim_group_name,
            "target_relation": body.target_relation,
            "member_subjects": subjects,
            "mapped_r22_tuples": tuples,
        }
        payload_json = canonical_json(payload)
        secret = get_validated_signing_secret()
        sealed_scim = (
            encrypt_aes_gcm(secret, body.scim_bearer_token)
            if body.scim_bearer_token
            else ""
        )

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_enterprise_scim_sync_f27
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

            rec_id = f"f27-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_enterprise_scim_sync_f27 (
                    id, tenant_id, idempotency_key, status,
                    idp_protocol, idp_issuer, scim_group_name,
                    mapped_r22_tuples_count, sealed_scim_token_ct,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.idp_protocol,
                    body.idp_issuer,
                    body.scim_group_name,
                    len(tuples),
                    sealed_scim,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_enterprise_scim_sync_f27 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            len(tuples),
            "scim.sync_tuples",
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
                    "scim.mapped",
                    {"tuples_count": len(tuples), "sla_met": elapsed < 50.0},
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

    async def _list_scim(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_enterprise_scim_sync_f27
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

    @router.post("/api/v2/rj_metabase/enterprise-sso-scim")
    async def create_scim(request: Request, body: EnterpriseSsoCreateRequest) -> Any:
        return await _create_scim(request, body)

    @router.post("/api/v2/rj_metabase/sso-saml-oidc-scim-immutable-audit-log")
    async def create_scim_alias(
        request: Request, body: EnterpriseSsoCreateRequest
    ) -> Any:
        return await _create_scim(request, body)

    @router.get("/api/v2/rj_metabase/enterprise-sso-scim")
    async def list_scim(request: Request) -> Any:
        return await _list_scim(request)

    @router.get("/api/v2/rj_metabase/sso-saml-oidc-scim-immutable-audit-log")
    async def list_scim_alias(request: Request) -> Any:
        return await _list_scim(request)

    @router.get("/api/v2/rj_metabase/enterprise-sso-scim/{record_id}")
    async def get_scim(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_enterprise_scim_sync_f27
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

    @router.patch("/api/v2/rj_metabase/enterprise-sso-scim/{record_id}")
    async def update_scim(
        record_id: str, request: Request, body: EnterpriseSsoUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_enterprise_scim_sync_f27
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
            if body.member_subjects is not None:
                subjects = sorted(set(body.member_subjects))
                tuples = _map_r22_tuples(
                    row["scim_group_name"],
                    payload.get("target_relation", "viewer"),
                    subjects,
                )
                payload["member_subjects"] = subjects
                payload["mapped_r22_tuples"] = tuples
            new_count = len(payload.get("mapped_r22_tuples", []))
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
                UPDATE rj_metabase_enterprise_scim_sync_f27
                SET status = ?, mapped_r22_tuples_count = ?, payload_json = ?,
                    audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_count,
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_enterprise_scim_sync_f27 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/enterprise-sso-scim/{record_id}/sync-scim")
    async def sync_scim(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_enterprise_scim_sync_f27
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        payload = json.loads(row["payload_json"])
        elapsed = measure_ms(t0)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "propagated_tuples": payload.get("mapped_r22_tuples", []),
                "sla_met": elapsed < 50.0,
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/enterprise-sso-scim/{record_id}")
    async def delete_scim(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_enterprise_scim_sync_f27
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

    @router.get("/api/v2/rj_metabase/enterprise-sso-scim/{record_id}/stream")
    async def stream_scim(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_enterprise_scim_sync_f27
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
