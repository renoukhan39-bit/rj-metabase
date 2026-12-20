"""Feature 02 (R37-F02) — White-Label React Embedding SDK v2 (4-layer production implementation)."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Literal

from auth_guard import issue_signed_bearer_token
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

FEATURE_ID = "R37-F02"
EVENT_TYPE = "com.strataiq.r37.white_label_react_embedding_sdk_v2.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/white-label-react-embedding-sdk-v2"


def _validate_origins(origins: list[str]) -> list[str]:
    if not origins:
        raise ValueError("allowed_origins must contain at least one origin")
    for o in origins:
        if not (o.startswith(("https://", "http://localhost"))):
            raise ValueError(f"Origin must use https:// or http://localhost: {o}")
    return origins


class EmbedSdkCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    portal_name: str = Field(..., min_length=2, max_length=120)
    allowed_origins: list[str] = Field(..., min_length=1)
    theme_tokens: dict[str, str] = Field(default_factory=dict)
    webhook_secret: str | None = Field(default=None, min_length=8, max_length=256)
    scoped_metrics: list[str] = Field(..., min_length=1)
    stream: bool = False

    @field_validator("allowed_origins")
    @classmethod
    def _check_origins(cls, v: list[str]) -> list[str]:
        return _validate_origins(v)


class EmbedSdkUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    portal_name: str | None = Field(default=None, min_length=2, max_length=120)
    allowed_origins: list[str] | None = None
    theme_tokens: dict[str, str] | None = None
    status: Literal["ACTIVE", "PAUSED"] | None = None

    @field_validator("allowed_origins")
    @classmethod
    def _check_origins(cls, v: list[str] | None) -> list[str] | None:
        if v is not None:
            return _validate_origins(v)
        return v


class EmbedTokenMintRequest(BaseModel):
    viewer_id: str = Field(..., min_length=1, max_length=128)
    scoped_metrics: list[str] = Field(..., min_length=1)
    ttl_seconds: int = Field(default=900, ge=60, le=3600)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "portal_name": payload.get("portal_name", row["id"]),
        "status": row["status"],
        "payload": payload,
        "config_sealed": bool(row["sealed_config_ct"]),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f02_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F02 White-Label React Embedding SDK v2"])

    def _create(body: EmbedSdkCreateRequest, request: Request):
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        idem_key = extract_idempotency_key(request, body.idempotency_key)

        payload_obj = {
            "portal_name": body.portal_name,
            "allowed_origins": sorted(set(body.allowed_origins)),
            "theme_tokens": body.theme_tokens,
            "scoped_metrics": sorted(set(body.scoped_metrics)),
            "has_webhook_secret": bool(body.webhook_secret),
        }
        payload_json = canonical_json(payload_obj)

        blocked = check_rate_and_degraded(
            ctx, principal, FEATURE_ID, idem_key, payload_obj
        )
        if blocked is not None:
            return blocked

        sealed_ct = encrypt_aes_gcm(
            get_validated_signing_secret(),
            canonical_json(
                {
                    "theme_tokens": body.theme_tokens,
                    "webhook_secret": body.webhook_secret,
                }
            ),
            aad=principal.tenant_id,
        )

        with ctx.db.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM rj_metabase_core_f02_state_f02 WHERE tenant_id = ? AND idempotency_key = ?",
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

            rec_id = f"r37f02-{uuid.uuid4().hex[:16]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem_key, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_core_f02_state_f02
                    (id, tenant_id, idempotency_key, status, payload_json, sealed_config_ct, audit_checksum, schema_version, version, deleted_at, created_at, updated_at)
                VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem_key,
                    payload_json,
                    sealed_ct,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            created_row = conn.execute(
                "SELECT * FROM rj_metabase_core_f02_state_f02 WHERE id = ?",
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
                ("submitted", {"portal_name": body.portal_name}),
                ("sealed", {"cipher": "AES-256-GCM"}),
                ("published", {"status": "ACTIVE"}),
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
            required_roles=(
                "admin",
                "metric_author",
                "metric_viewer",
                "embed_viewer",
                "analyst",
            ),
        )
        with ctx.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM rj_metabase_core_f02_state_f02 WHERE tenant_id = ? AND deleted_at IS NULL ORDER BY created_at DESC",
                (principal.tenant_id,),
            ).fetchall()
        return no_store_json(
            200, {"items": [_row_to_record(r) for r in rows], "count": len(rows)}
        )

    def _get(record_id: str, request: Request):
        principal = ctx.guard.authenticate_request(
            request,
            required_roles=(
                "admin",
                "metric_author",
                "metric_viewer",
                "embed_viewer",
                "analyst",
            ),
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM rj_metabase_core_f02_state_f02 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
        if not row:
            return no_store_json(
                404, {"error": "EMBED_PORTAL_NOT_FOUND", "id": record_id}
            )
        return no_store_json(200, _row_to_record(row))

    def _update(record_id: str, body: EmbedSdkUpdateRequest, request: Request):
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM rj_metabase_core_f02_state_f02 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
            if not row:
                return no_store_json(
                    404, {"error": "EMBED_PORTAL_NOT_FOUND", "id": record_id}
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
            if body.portal_name is not None:
                payload["portal_name"] = body.portal_name
            if body.allowed_origins is not None:
                payload["allowed_origins"] = sorted(set(body.allowed_origins))
            if body.theme_tokens is not None:
                payload["theme_tokens"] = body.theme_tokens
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
                UPDATE rj_metabase_core_f02_state_f02
                SET status = ?, payload_json = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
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
                "SELECT * FROM rj_metabase_core_f02_state_f02 WHERE id = ?",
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
                UPDATE rj_metabase_core_f02_state_f02
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (now, now, record_id, principal.tenant_id),
            )
            if cur.rowcount == 0:
                return no_store_json(
                    404, {"error": "EMBED_PORTAL_NOT_FOUND", "id": record_id}
                )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return no_store_json(200, {"id": record_id, "deleted": True, "deleted_at": now})

    def _stream(record_id: str, request: Request):
        principal = ctx.guard.authenticate_request(
            request,
            required_roles=(
                "admin",
                "metric_author",
                "metric_viewer",
                "embed_viewer",
                "analyst",
            ),
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT id FROM rj_metabase_core_f02_state_f02 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
        if not row:
            return no_store_json(
                404, {"error": "EMBED_PORTAL_NOT_FOUND", "id": record_id}
            )
        return sse_stream_response(
            EVENT_TYPE,
            load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id),
        )

    def _mint_token(record_id: str, body: EmbedTokenMintRequest, request: Request):
        principal = ctx.guard.authenticate_request(
            request,
            required_roles=("admin", "metric_author", "embed_viewer", "analyst"),
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM rj_metabase_core_f02_state_f02 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
        if not row:
            return no_store_json(
                404, {"error": "EMBED_PORTAL_NOT_FOUND", "id": record_id}
            )
        portal_payload = json.loads(row["payload_json"])
        allowed_metrics = set(portal_payload.get("scoped_metrics", []))
        requested_metrics = set(body.scoped_metrics)
        if not requested_metrics.issubset(allowed_metrics):
            return no_store_json(
                403,
                {
                    "error": "FORBIDDEN_METRIC_SCOPE",
                    "disallowed_metrics": sorted(requested_metrics - allowed_metrics),
                },
            )
        token = issue_signed_bearer_token(
            tenant_id=principal.tenant_id,
            actor_id=body.viewer_id,
            roles=["embed_viewer"],
            ttl_seconds=body.ttl_seconds,
        )
        return no_store_json(
            200,
            {
                "portal_id": record_id,
                "contract_id": "contracts.bi.embed.jwt.v1",
                "token": token,
                "scoped_metrics": body.scoped_metrics,
                "ttl_seconds": body.ttl_seconds,
            },
        )

    for prefix in (
        "/api/v2/rj_metabase/embed-sdk",
        "/api/v2/rj_metabase/white-label-react-embedding-sdk-v2",
    ):
        router.add_api_route(prefix, _create, methods=["POST"])
        router.add_api_route(prefix, _list, methods=["GET"])
        router.add_api_route(f"{prefix}/stream/{{record_id}}", _stream, methods=["GET"])
        router.add_api_route(
            f"{prefix}/{{record_id}}/mint-token", _mint_token, methods=["POST"]
        )
        router.add_api_route(f"{prefix}/{{record_id}}", _get, methods=["GET"])
        router.add_api_route(f"{prefix}/{{record_id}}", _update, methods=["PATCH"])
        router.add_api_route(f"{prefix}/{{record_id}}", _delete, methods=["DELETE"])

    return router
