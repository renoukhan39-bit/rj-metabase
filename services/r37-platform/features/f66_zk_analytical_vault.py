"""Feature 66 (R37-F66) — E2EE Zero-Knowledge Analytical Vault (4-layer production implementation)."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
    encrypt_aes_gcm,
    get_validated_signing_secret,
    sha256_hex,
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

FEATURE_ID = "R37-F66"
EVENT_TYPE = "com.strataiq.r37.e2ee_zero_knowledge_analytical_vault.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/e2ee-zero-knowledge-analytical-vault"


class ZkVaultCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    vault_slug: str = Field(..., min_length=3, max_length=96)
    wasm_memory_cap_mb: int = Field(default=2048, ge=128, le=2048)
    cipher_suite: Literal["AES-256-GCM-OPE", "XCHACHA20-BLIND-INDEX"] = (
        "AES-256-GCM-OPE"
    )
    client_key_fingerprint_sha256: str = Field(
        ..., min_length=64, max_length=64, pattern=r"^[0-9a-fA-F]{64}$"
    )
    wrapped_vault_key: str | None = Field(default=None, min_length=16, max_length=512)
    stream: bool = False


class ZkVaultUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "SEALED", "ARCHIVED"] | None = None
    wasm_memory_cap_mb: int | None = Field(default=None, ge=128, le=2048)


class BlindIndexEntry(BaseModel):
    record_ref: str = Field(..., min_length=2, max_length=96)
    blind_index_token: str = Field(
        ..., min_length=32, max_length=128, pattern=r"^[0-9a-fA-F]+$"
    )
    ciphertext_b64: str = Field(..., min_length=16, max_length=4096)
    ope_order_bucket: int = Field(..., ge=0, le=1_000_000)


class ZkVaultQueryRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    entries: list[BlindIndexEntry] = Field(default_factory=list, max_length=200)
    query_blind_token: str | None = Field(
        default=None, min_length=32, max_length=128, pattern=r"^[0-9a-fA-F]+$"
    )
    estimated_wasm_mb: int = Field(default=256, ge=1, le=8192)
    plaintext_payload: str | None = None


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "vault_slug": row["vault_slug"],
        "wasm_memory_cap_mb": int(row["wasm_memory_cap_mb"]),
        "cipher_suite": row["cipher_suite"],
        "client_key_fingerprint_sha256": payload.get(
            "client_key_fingerprint_sha256", ""
        ),
        "indexed_records_count": int(row["indexed_records_count"]),
        "vault_key_sealed": bool(row["sealed_vault_key_ct"]),
        "zero_plaintext_enforced": True,
        "vault_sha256": row["vault_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _vault_blind_hmac(secret: bytes, tenant_id: str, token: str) -> str:
    return hmac.new(
        secret,
        f"{tenant_id}:zk:{token}".encode(),
        hashlib.sha256,
    ).hexdigest()


def build_f66_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F66 E2EE Zero-Knowledge Analytical Vault"])

    async def _create_vault(request: Request, body: ZkVaultCreateRequest) -> Any:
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
            body.model_dump(exclude={"wrapped_vault_key"}),
        )
        if blocked is not None:
            return blocked

        payload = {
            "vault_slug": body.vault_slug,
            "wasm_memory_cap_mb": body.wasm_memory_cap_mb,
            "cipher_suite": body.cipher_suite,
            "client_key_fingerprint_sha256": body.client_key_fingerprint_sha256.lower(),
            "blind_index": [],
        }
        payload_json = canonical_json(payload)
        secret = get_validated_signing_secret()
        sealed_key = (
            encrypt_aes_gcm(secret, body.wrapped_vault_key)
            if body.wrapped_vault_key
            else ""
        )
        vault_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_zk_vault_f66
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

            rec_id = f"f66-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_zk_vault_f66 (
                    id, tenant_id, idempotency_key, status,
                    vault_slug, wasm_memory_cap_mb, cipher_suite,
                    indexed_records_count, sealed_vault_key_ct, vault_sha256,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, 0, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.vault_slug,
                    body.wasm_memory_cap_mb,
                    body.cipher_suite,
                    sealed_key,
                    vault_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_zk_vault_f66 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "zk_vault.create",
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
                    "zk_vault.created",
                    {
                        "cipher_suite": body.cipher_suite,
                        "wasm_memory_cap_mb": body.wasm_memory_cap_mb,
                    },
                )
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

    async def _list_vaults(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_zk_vault_f66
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

    @router.post("/api/v2/rj_metabase/zk-vaults")
    async def create_vault(request: Request, body: ZkVaultCreateRequest) -> Any:
        return await _create_vault(request, body)

    @router.post("/api/v2/rj_metabase/e2ee-zero-knowledge-analytical-vault")
    async def create_vault_alias(request: Request, body: ZkVaultCreateRequest) -> Any:
        return await _create_vault(request, body)

    @router.get("/api/v2/rj_metabase/zk-vaults")
    async def list_vaults(request: Request) -> Any:
        return await _list_vaults(request)

    @router.get("/api/v2/rj_metabase/e2ee-zero-knowledge-analytical-vault")
    async def list_vaults_alias(request: Request) -> Any:
        return await _list_vaults(request)

    @router.get("/api/v2/rj_metabase/zk-vaults/{vault_id}")
    async def get_vault(request: Request, vault_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_zk_vault_f66
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (vault_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": vault_id}
            )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(row),
            },
        )

    @router.patch("/api/v2/rj_metabase/zk-vaults/{vault_id}")
    async def update_vault(
        request: Request, vault_id: str, body: ZkVaultUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_zk_vault_f66
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (vault_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": vault_id},
                )
            if int(row["version"]) != body.expected_version:
                return no_store_json(
                    409,
                    {
                        "error": "VERSION_CONFLICT",
                        "feature_id": FEATURE_ID,
                        "expected_version": body.expected_version,
                        "actual_version": int(row["version"]),
                    },
                )
            new_status = body.status or row["status"]
            new_cap = (
                body.wasm_memory_cap_mb
                if body.wasm_memory_cap_mb is not None
                else int(row["wasm_memory_cap_mb"])
            )
            new_version = int(row["version"]) + 1
            now = utc_now_iso()
            new_checksum = chained_audit_checksum(
                row["audit_checksum"],
                principal.tenant_id,
                row["idempotency_key"],
                new_status,
                row["payload_json"],
                new_version,
            )
            conn.execute(
                """
                UPDATE rj_metabase_zk_vault_f66
                SET status = ?, wasm_memory_cap_mb = ?, audit_checksum = ?,
                    version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    new_cap,
                    new_checksum,
                    new_version,
                    now,
                    vault_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_zk_vault_f66 WHERE id = ?",
                (vault_id,),
            ).fetchone()

        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(updated),
            },
        )

    @router.post("/api/v2/rj_metabase/zk-vaults/{vault_id}/query-blind-index")
    async def query_blind_index(
        request: Request, vault_id: str, body: ZkVaultQueryRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        if body.plaintext_payload is not None:
            return no_store_json(
                403,
                {
                    "error": "PLAINTEXT_REJECTED_ZERO_KNOWLEDGE_POLICY",
                    "feature_id": FEATURE_ID,
                    "detail": "Plaintext rows or DB credentials are forbidden in E2EE ZK vaults.",
                },
            )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_zk_vault_f66
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (vault_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": vault_id},
                )
            if int(row["version"]) != body.expected_version:
                return no_store_json(
                    409,
                    {
                        "error": "VERSION_CONFLICT",
                        "feature_id": FEATURE_ID,
                        "expected_version": body.expected_version,
                        "actual_version": int(row["version"]),
                    },
                )
            cap_mb = int(row["wasm_memory_cap_mb"])
            if body.estimated_wasm_mb > cap_mb:
                return no_store_json(
                    400,
                    {
                        "error": "WASM_MEMORY_CAP_EXCEEDED",
                        "feature_id": FEATURE_ID,
                        "estimated_wasm_mb": body.estimated_wasm_mb,
                        "wasm_memory_cap_mb": cap_mb,
                    },
                )

            payload = json.loads(row["payload_json"])
            stored_entries: list[dict[str, Any]] = list(payload.get("blind_index", []))
            secret = get_validated_signing_secret()
            for entry in body.entries:
                stored_entries.append(
                    {
                        "record_ref": entry.record_ref,
                        "blind_index_hmac": _vault_blind_hmac(
                            secret,
                            principal.tenant_id,
                            entry.blind_index_token.lower(),
                        ),
                        "ciphertext_b64": entry.ciphertext_b64,
                        "ope_order_bucket": entry.ope_order_bucket,
                    }
                )
            payload["blind_index"] = stored_entries
            new_payload_json = canonical_json(payload)
            new_count = len(stored_entries)
            new_version = int(row["version"]) + 1
            now = utc_now_iso()
            new_checksum = chained_audit_checksum(
                row["audit_checksum"],
                principal.tenant_id,
                row["idempotency_key"],
                row["status"],
                new_payload_json,
                new_version,
            )
            conn.execute(
                """
                UPDATE rj_metabase_zk_vault_f66
                SET indexed_records_count = ?, payload_json = ?,
                    audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_count,
                    new_payload_json,
                    new_checksum,
                    new_version,
                    now,
                    vault_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_zk_vault_f66 WHERE id = ?",
                (vault_id,),
            ).fetchone()

        matched: list[dict[str, Any]] = []
        if body.query_blind_token:
            target_hmac = _vault_blind_hmac(
                secret, principal.tenant_id, body.query_blind_token.lower()
            )
            for item in stored_entries:
                if hmac.compare_digest(item["blind_index_hmac"], target_hmac):
                    matched.append(
                        {
                            "record_ref": item["record_ref"],
                            "ciphertext_b64": item["ciphertext_b64"],
                            "ope_order_bucket": item["ope_order_bucket"],
                        }
                    )
            matched.sort(key=lambda x: x["ope_order_bucket"])

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            vault_id,
            max(1, len(body.entries)),
            "zk_vault.query_blind_index",
            elapsed,
        )
        record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            vault_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [
                (
                    "zk_vault.blind_query_completed",
                    {
                        "indexed_records_count": new_count,
                        "matched_count": len(matched),
                    },
                )
            ],
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": elapsed,
                "zero_plaintext_verified": True,
                "matched_count": len(matched),
                "matched_ciphertexts": matched,
                "record": _row_to_record(updated),
            },
        )

    @router.delete("/api/v2/rj_metabase/zk-vaults/{vault_id}")
    async def delete_vault(request: Request, vault_id: str) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_zk_vault_f66
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (vault_id, principal.tenant_id),
            ).fetchone()
            if row is None:
                return no_store_json(
                    404,
                    {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": vault_id},
                )
            conn.execute(
                """
                UPDATE rj_metabase_zk_vault_f66
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (now, now, vault_id, principal.tenant_id),
            )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, vault_id)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "deleted": True,
                "id": vault_id,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.get("/api/v2/rj_metabase/zk-vaults/{vault_id}/stream")
    async def stream_vault(request: Request, vault_id: str) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_zk_vault_f66
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (vault_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(
                404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID, "id": vault_id}
            )
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, vault_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
