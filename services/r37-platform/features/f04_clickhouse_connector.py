"""Feature 04 (R37-F04) — ClickHouse & Arrow Flight Connector (4-layer production implementation)."""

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

FEATURE_ID = "R37-F04"
EVENT_TYPE = "com.strataiq.r37.clickhouse_r07_arrow_flight_connector.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/clickhouse-r07-arrow-flight-connector"

_ALLOWED_TLS_SCHEMES = ("https://", "grpcs://", "grpc+tls://", "clickhouses://")


def _validate_tls_uri(uri: str) -> str:
    if not uri.startswith(_ALLOWED_TLS_SCHEMES):
        raise ValueError(
            f"endpoint_uri must use a TLS scheme ({', '.join(_ALLOWED_TLS_SCHEMES)})"
        )
    return uri


class ConnectorCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    connector_name: str = Field(..., min_length=2, max_length=120)
    engine: Literal["clickhouse", "arrow_flight", "duckdb_sidecar"] = "clickhouse"
    endpoint_uri: str = Field(..., min_length=10, max_length=256)
    database_name: str = Field(..., min_length=1, max_length=128)
    username: str = Field(..., min_length=1, max_length=128)
    password: str = Field(..., min_length=8, max_length=256)
    mtls_required: bool = True
    stream: bool = False

    @field_validator("endpoint_uri")
    @classmethod
    def _check_tls(cls, v: str) -> str:
        return _validate_tls_uri(v)


class ConnectorUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    connector_name: str | None = Field(default=None, min_length=2, max_length=120)
    endpoint_uri: str | None = Field(default=None, min_length=10, max_length=256)
    password: str | None = Field(default=None, min_length=8, max_length=256)
    status: Literal["ACTIVE", "PAUSED"] | None = None

    @field_validator("endpoint_uri")
    @classmethod
    def _check_tls(cls, v: str | None) -> str | None:
        if v is not None:
            return _validate_tls_uri(v)
        return v


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "connector_name": payload.get("connector_name", row["id"]),
        "engine": row["engine"],
        "status": row["status"],
        "payload": payload,
        "credentials_sealed": bool(row["sealed_credentials_ct"]),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f04_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F04 ClickHouse & Arrow Flight Connector"])

    def _create(body: ConnectorCreateRequest, request: Request):
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        idem_key = extract_idempotency_key(request, body.idempotency_key)

        # Public payload NEVER contains plaintext password
        payload_obj = {
            "connector_name": body.connector_name,
            "engine": body.engine,
            "endpoint_uri": body.endpoint_uri,
            "database_name": body.database_name,
            "username": body.username,
            "mtls_required": body.mtls_required,
        }
        payload_json = canonical_json(payload_obj)

        blocked = check_rate_and_degraded(
            ctx, principal, FEATURE_ID, idem_key, payload_obj
        )
        if blocked is not None:
            return blocked

        sealed_ct = encrypt_aes_gcm(
            get_validated_signing_secret(),
            canonical_json({"username": body.username, "password": body.password}),
            aad=principal.tenant_id,
        )

        with ctx.db.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM rj_metabase_core_f04_state_f04 WHERE tenant_id = ? AND idempotency_key = ?",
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

            rec_id = f"r37f04-{uuid.uuid4().hex[:16]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem_key, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_core_f04_state_f04
                    (id, tenant_id, idempotency_key, status, engine, payload_json, sealed_credentials_ct, audit_checksum, schema_version, version, deleted_at, created_at, updated_at)
                VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem_key,
                    body.engine,
                    payload_json,
                    sealed_ct,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            created_row = conn.execute(
                "SELECT * FROM rj_metabase_core_f04_state_f04 WHERE id = ?",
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
                ("tls_validated", {"engine": body.engine}),
                ("credentials_sealed", {"cipher": "AES-256-GCM"}),
                ("registered", {"status": "ACTIVE"}),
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
                "SELECT * FROM rj_metabase_core_f04_state_f04 WHERE tenant_id = ? AND deleted_at IS NULL ORDER BY created_at DESC",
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
                "SELECT * FROM rj_metabase_core_f04_state_f04 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
        if not row:
            return no_store_json(404, {"error": "CONNECTOR_NOT_FOUND", "id": record_id})
        return no_store_json(200, _row_to_record(row))

    def _update(record_id: str, body: ConnectorUpdateRequest, request: Request):
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM rj_metabase_core_f04_state_f04 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
            if not row:
                return no_store_json(
                    404, {"error": "CONNECTOR_NOT_FOUND", "id": record_id}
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
            if body.connector_name is not None:
                payload["connector_name"] = body.connector_name
            if body.endpoint_uri is not None:
                payload["endpoint_uri"] = body.endpoint_uri
            sealed_ct = row["sealed_credentials_ct"]
            if body.password is not None:
                sealed_ct = encrypt_aes_gcm(
                    get_validated_signing_secret(),
                    canonical_json(
                        {"username": payload["username"], "password": body.password}
                    ),
                    aad=principal.tenant_id,
                )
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
                UPDATE rj_metabase_core_f04_state_f04
                SET status = ?, payload_json = ?, sealed_credentials_ct = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    payload_json,
                    sealed_ct,
                    new_checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_core_f04_state_f04 WHERE id = ?",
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
                UPDATE rj_metabase_core_f04_state_f04
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (now, now, record_id, principal.tenant_id),
            )
            if cur.rowcount == 0:
                return no_store_json(
                    404, {"error": "CONNECTOR_NOT_FOUND", "id": record_id}
                )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return no_store_json(200, {"id": record_id, "deleted": True, "deleted_at": now})

    def _stream(record_id: str, request: Request):
        principal = ctx.guard.authenticate_request(
            request,
            required_roles=("admin", "metric_author", "metric_viewer", "analyst"),
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT id FROM rj_metabase_core_f04_state_f04 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
        if not row:
            return no_store_json(404, {"error": "CONNECTOR_NOT_FOUND", "id": record_id})
        return sse_stream_response(
            EVENT_TYPE,
            load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id),
        )

    for prefix in (
        "/api/v2/rj_metabase/connectors",
        "/api/v2/rj_metabase/clickhouse-r07-arrow-flight-connector",
    ):
        router.add_api_route(prefix, _create, methods=["POST"])
        router.add_api_route(prefix, _list, methods=["GET"])
        router.add_api_route(f"{prefix}/stream/{{record_id}}", _stream, methods=["GET"])
        router.add_api_route(f"{prefix}/{{record_id}}", _get, methods=["GET"])
        router.add_api_route(f"{prefix}/{{record_id}}", _update, methods=["PATCH"])
        router.add_api_route(f"{prefix}/{{record_id}}", _delete, methods=["DELETE"])

    return router
