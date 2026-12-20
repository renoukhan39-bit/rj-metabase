"""Feature 16 (R37-F16) — Frozen v1.0 OpenAPI/gRPC & Typed Client SDKs (4-layer production implementation)."""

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
    hmac_sha256_hex,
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

FEATURE_ID = "R37-F16"
EVENT_TYPE = "com.strataiq.r37.frozen_v1_0_openapi_grpc_typed_client_sdks.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/frozen-v1-0-openapi-grpc-typed-client-sdks"
ED25519_PURPOSE = "r37-f16-frozen-contract"

_SEMVER_V1_RE = re.compile(r"^1\.0\.\d+$")


class SdkContractCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    sdk_name: str = Field(..., min_length=2, max_length=128)
    contract_version: str = Field(default="1.0.0", min_length=5, max_length=32)
    protocol: Literal["openapi_3_1", "grpc_proto3", "dual_openapi_grpc"] = (
        "dual_openapi_grpc"
    )
    target_languages: list[Literal["typescript", "python", "go", "java"]] = Field(
        default_factory=lambda: ["typescript", "python"]
    )
    operations: list[str] = Field(..., min_length=1, max_length=200)
    scopes: list[str] = Field(default_factory=lambda: ["r37:read"])
    stream: bool = False

    @field_validator("contract_version")
    @classmethod
    def _check_frozen_v1(cls, v: str) -> str:
        if not _SEMVER_V1_RE.match(v.strip()):
            raise ValueError("contract_version must follow frozen 1.0.x semver")
        return v.strip()


class SdkContractUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "DEPRECATED"] | None = None
    scopes: list[str] | None = None


class SdkContractVerifyRequest(BaseModel):
    proposed_operations: list[str] | None = None


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "sdk_name": row["sdk_name"],
        "contract_version": row["contract_version"],
        "protocol": row["protocol"],
        "schema_sha256": row["schema_sha256"],
        "grant_hmac": row["grant_hmac"],
        "signed_contract_ed25519": row["signed_contract_ed25519"],
        "target_languages": payload.get("target_languages", []),
        "operations": payload.get("operations", []),
        "scopes": payload.get("scopes", []),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f16_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F16 Frozen v1.0 OpenAPI/gRPC & SDKs"])

    async def _create_contract(request: Request, body: SdkContractCreateRequest) -> Any:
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

        sorted_ops = sorted(set(body.operations))
        sorted_langs = sorted(set(body.target_languages))
        sorted_scopes = sorted(set(body.scopes))
        payload = {
            "sdk_name": body.sdk_name,
            "contract_version": body.contract_version,
            "protocol": body.protocol,
            "target_languages": sorted_langs,
            "operations": sorted_ops,
            "scopes": sorted_scopes,
        }
        payload_json = canonical_json(payload)
        schema_sha256 = sha256_hex(payload_json)
        secret = get_validated_signing_secret()
        grant_hmac = hmac_sha256_hex(
            secret, f"{principal.tenant_id}:{body.sdk_name}:{schema_sha256}"
        )
        sig_ed25519 = sign_ed25519_hex(secret, ED25519_PURPOSE, payload_json)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_api_key_grants_f16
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

            rec_id = f"f16-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_api_key_grants_f16 (
                    id, tenant_id, idempotency_key, status,
                    sdk_name, contract_version, protocol, schema_sha256,
                    grant_hmac, signed_contract_ed25519, payload_json,
                    audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.sdk_name,
                    body.contract_version,
                    body.protocol,
                    schema_sha256,
                    grant_hmac,
                    sig_ed25519,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_api_key_grants_f16 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            len(sorted_ops),
            "sdk_contract.freeze",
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
                    "contract.frozen",
                    {
                        "contract_version": body.contract_version,
                        "schema_sha256": schema_sha256,
                    },
                ),
                (
                    "sdk.signed_ed25519",
                    {"protocol": body.protocol, "languages": sorted_langs},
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

    async def _list_contracts(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_api_key_grants_f16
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

    @router.post("/api/v2/rj_metabase/sdk-contracts")
    async def create_contract(request: Request, body: SdkContractCreateRequest) -> Any:
        return await _create_contract(request, body)

    @router.post("/api/v2/rj_metabase/frozen-v1-0-openapi-grpc-typed-client-sdks")
    async def create_contract_alias(
        request: Request, body: SdkContractCreateRequest
    ) -> Any:
        return await _create_contract(request, body)

    @router.get("/api/v2/rj_metabase/sdk-contracts")
    async def list_contracts(request: Request) -> Any:
        return await _list_contracts(request)

    @router.get("/api/v2/rj_metabase/frozen-v1-0-openapi-grpc-typed-client-sdks")
    async def list_contracts_alias(request: Request) -> Any:
        return await _list_contracts(request)

    @router.get("/api/v2/rj_metabase/sdk-contracts/{record_id}")
    async def get_contract(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_api_key_grants_f16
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

    @router.patch("/api/v2/rj_metabase/sdk-contracts/{record_id}")
    async def update_contract(
        record_id: str, request: Request, body: SdkContractUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_api_key_grants_f16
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
            if body.scopes is not None:
                payload["scopes"] = sorted(set(body.scopes))
            new_status = body.status or row["status"]
            new_version = int(row["version"]) + 1
            payload_json = canonical_json(payload)
            schema_sha256 = sha256_hex(payload_json)
            secret = get_validated_signing_secret()
            sig_ed25519 = sign_ed25519_hex(secret, ED25519_PURPOSE, payload_json)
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
                UPDATE rj_metabase_api_key_grants_f16
                SET status = ?, schema_sha256 = ?, signed_contract_ed25519 = ?,
                    payload_json = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    schema_sha256,
                    sig_ed25519,
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_api_key_grants_f16 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/sdk-contracts/{record_id}/verify-contract")
    async def verify_contract(
        record_id: str, request: Request, body: SdkContractVerifyRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_api_key_grants_f16
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        secret = get_validated_signing_secret()
        sig_valid = verify_ed25519_hex(
            secret, ED25519_PURPOSE, row["payload_json"], row["signed_contract_ed25519"]
        )
        payload = json.loads(row["payload_json"])
        frozen_ops = set(payload.get("operations", []))
        removed_ops: list[str] = []
        if body.proposed_operations is not None:
            removed_ops = sorted(frozen_ops - set(body.proposed_operations))
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "signature_valid": sig_valid,
                "breaking_change_detected": bool(removed_ops),
                "removed_operations": removed_ops,
                "compatible": sig_valid and not removed_ops,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.delete("/api/v2/rj_metabase/sdk-contracts/{record_id}")
    async def delete_contract(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_api_key_grants_f16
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

    @router.get("/api/v2/rj_metabase/sdk-contracts/{record_id}/stream")
    async def stream_contract(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_api_key_grants_f16
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
