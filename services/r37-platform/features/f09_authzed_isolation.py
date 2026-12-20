"""Feature 09 (R37-F09) — R22 Authzed ReBAC & Tenant Isolation (4-layer production implementation)."""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
    get_validated_signing_secret,
    sha256_hex,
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

FEATURE_ID = "R37-F09"
EVENT_TYPE = "com.strataiq.r37.r22_authzed_rebac_tenant_isolation.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/r22-authzed-rebac-tenant-isolation"

_TUPLE_RE = re.compile(
    r"^[a-z][a-z0-9_]*:[A-Za-z0-9_\-\.]+#[a-z][a-z0-9_]*@[a-z][a-z0-9_]*:[A-Za-z0-9_\-\.]+$"
)


def _validate_tuple(v: str) -> str:
    if not _TUPLE_RE.fullmatch(v.strip()):
        raise ValueError(
            "relationship_tuple must match resource_type:resource_id#relation@subject_type:subject_id"
        )
    return v.strip()


class AuthzedTupleCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    relationship_tuple: str = Field(..., min_length=9, max_length=256)
    caveat_name: str | None = Field(default=None, max_length=128)
    slo_target_pct: float = Field(default=99.95, ge=95.0, le=100.0)
    stream: bool = False

    @field_validator("relationship_tuple")
    @classmethod
    def _check_tuple(cls, v: str) -> str:
        return _validate_tuple(v)


class AuthzedTupleUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    caveat_name: str | None = Field(default=None, max_length=128)
    status: Literal["ACTIVE", "REVOKED"] | None = None


class AuthzedCheckRequest(BaseModel):
    resource: str = Field(..., min_length=3, max_length=128)
    relation: str = Field(..., min_length=2, max_length=64)
    subject: str = Field(..., min_length=3, max_length=128)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "relationship_tuple": row["relationship_tuple"],
        "zedtoken": row["zedtoken"],
        "policy_digest_ed25519": row["policy_digest_ed25519"],
        "status": row["status"],
        "payload": payload,
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f09_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F09 R22 Authzed ReBAC & Tenant Isolation"])

    def _create(body: AuthzedTupleCreateRequest, request: Request):
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        idem_key = extract_idempotency_key(request, body.idempotency_key)
        payload_obj = {
            "relationship_tuple": body.relationship_tuple,
            "caveat_name": body.caveat_name,
            "slo_target_pct": body.slo_target_pct,
        }
        payload_json = canonical_json(payload_obj)

        blocked = check_rate_and_degraded(
            ctx, principal, FEATURE_ID, idem_key, payload_obj
        )
        if blocked is not None:
            return blocked

        with ctx.db.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM rj_metabase_reliability_incidents_f09 WHERE tenant_id = ? AND idempotency_key = ?",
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

            rec_id = f"r37f09-{uuid.uuid4().hex[:16]}"
            now = utc_now_iso()
            zedtoken = f"zt-{sha256_hex(f'{principal.tenant_id}|{rec_id}|{payload_json}')[:24]}"
            sig_hex = sign_ed25519_hex(
                get_validated_signing_secret(),
                f"authzed:{principal.tenant_id}",
                f"{zedtoken}|{payload_json}",
            )
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem_key, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_reliability_incidents_f09
                    (id, tenant_id, idempotency_key, status, relationship_tuple, zedtoken, policy_digest_ed25519, payload_json, audit_checksum, schema_version, version, deleted_at, created_at, updated_at)
                VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem_key,
                    body.relationship_tuple,
                    zedtoken,
                    sig_hex,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            created_row = conn.execute(
                "SELECT * FROM rj_metabase_reliability_incidents_f09 WHERE id = ?",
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
                ("tuple_validated", {"relationship_tuple": body.relationship_tuple}),
                ("zedtoken_minted", {"zedtoken": zedtoken}),
                ("committed", {"status": "ACTIVE"}),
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
                "SELECT * FROM rj_metabase_reliability_incidents_f09 WHERE tenant_id = ? AND deleted_at IS NULL ORDER BY created_at DESC",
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
                "SELECT * FROM rj_metabase_reliability_incidents_f09 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
        if not row:
            return no_store_json(
                404, {"error": "AUTHZED_TUPLE_NOT_FOUND", "id": record_id}
            )
        return no_store_json(200, _row_to_record(row))

    def _update(record_id: str, body: AuthzedTupleUpdateRequest, request: Request):
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM rj_metabase_reliability_incidents_f09 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
            if not row:
                return no_store_json(
                    404, {"error": "AUTHZED_TUPLE_NOT_FOUND", "id": record_id}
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
            if body.caveat_name is not None:
                payload["caveat_name"] = body.caveat_name
            new_status = body.status or row["status"]
            new_version = int(row["version"]) + 1
            payload_json = canonical_json(payload)
            zedtoken = f"zt-{sha256_hex(f'{principal.tenant_id}|{record_id}|{new_version}|{payload_json}')[:24]}"
            new_sig = sign_ed25519_hex(
                get_validated_signing_secret(),
                f"authzed:{principal.tenant_id}",
                f"{zedtoken}|{payload_json}",
            )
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
                UPDATE rj_metabase_reliability_incidents_f09
                SET status = ?, zedtoken = ?, policy_digest_ed25519 = ?, payload_json = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    zedtoken,
                    new_sig,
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
                "SELECT * FROM rj_metabase_reliability_incidents_f09 WHERE id = ?",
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
        principal = ctx.guard.authenticate_request(request, required_roles=("admin",))
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_reliability_incidents_f09
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (now, now, record_id, principal.tenant_id),
            )
            if cur.rowcount == 0:
                return no_store_json(
                    404, {"error": "AUTHZED_TUPLE_NOT_FOUND", "id": record_id}
                )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return no_store_json(200, {"id": record_id, "deleted": True, "deleted_at": now})

    def _check(body: AuthzedCheckRequest, request: Request):
        principal = ctx.guard.authenticate_request(
            request,
            required_roles=("admin", "metric_author", "metric_viewer", "analyst"),
        )
        expected_tuple = f"{body.resource}#{body.relation}@{body.subject}"
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_reliability_incidents_f09
                WHERE tenant_id = ? AND relationship_tuple = ? AND status = 'ACTIVE' AND deleted_at IS NULL
                ORDER BY version DESC LIMIT 1
                """,
                (principal.tenant_id, expected_tuple),
            ).fetchone()
        if not row:
            return no_store_json(
                200,
                {
                    "permission": "DENIED",
                    "tenant_id": principal.tenant_id,
                    "relationship_tuple": expected_tuple,
                    "signature_verified": False,
                },
            )
        sig_ok = verify_ed25519_hex(
            get_validated_signing_secret(),
            f"authzed:{principal.tenant_id}",
            f"{row['zedtoken']}|{row['payload_json']}",
            row["policy_digest_ed25519"],
        )
        return no_store_json(
            200,
            {
                "permission": "GRANTED" if sig_ok else "DENIED",
                "tenant_id": principal.tenant_id,
                "relationship_tuple": expected_tuple,
                "zedtoken": row["zedtoken"],
                "signature_verified": sig_ok,
            },
        )

    def _stream(record_id: str, request: Request):
        principal = ctx.guard.authenticate_request(
            request,
            required_roles=("admin", "metric_author", "metric_viewer", "analyst"),
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT id FROM rj_metabase_reliability_incidents_f09 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
        if not row:
            return no_store_json(
                404, {"error": "AUTHZED_TUPLE_NOT_FOUND", "id": record_id}
            )
        return sse_stream_response(
            EVENT_TYPE,
            load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id),
        )

    for prefix in (
        "/api/v2/rj_metabase/authzed",
        "/api/v2/rj_metabase/r22-authzed-rebac-tenant-isolation",
    ):
        router.add_api_route(prefix, _create, methods=["POST"])
        router.add_api_route(prefix, _list, methods=["GET"])
        router.add_api_route(f"{prefix}/check", _check, methods=["POST"])
        router.add_api_route(f"{prefix}/stream/{{record_id}}", _stream, methods=["GET"])
        router.add_api_route(f"{prefix}/{{record_id}}", _get, methods=["GET"])
        router.add_api_route(f"{prefix}/{{record_id}}", _update, methods=["PATCH"])
        router.add_api_route(f"{prefix}/{{record_id}}", _delete, methods=["DELETE"])

    return router
