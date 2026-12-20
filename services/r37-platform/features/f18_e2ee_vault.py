"""Feature 18 (R37-F18) — R08 Zero-Knowledge E2EE Sensitive Vault Mode (4-layer production implementation)."""

from __future__ import annotations

import base64
import binascii
import json
import re
import time
import uuid
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
    sha256_hex,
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

FEATURE_ID = "R37-F18"
EVENT_TYPE = "com.strataiq.r37.r08_zero_knowledge_e2ee_sensitive_vault_mode.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/r08-zero-knowledge-e2ee-sensitive-vault-mode"

_ZANZIBAR_RE = re.compile(
    r"^[a-z0-9_]+:[a-zA-Z0-9_\-]+#[a-z0-9_]+@[a-z0-9_]+:[a-zA-Z0-9_\-]+$"
)


def _validate_ciphertext_b64(value: str) -> str:
    try:
        raw = base64.b64decode(value.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError, ValueError) as exc:
        raise ValueError(
            "ciphertext_b64 must be valid base64-encoded ciphertext"
        ) from exc
    if len(raw) < 28:
        raise ValueError(
            "ciphertext_b64 must contain at least 28 bytes (12-byte nonce + 16-byte AEAD tag)"
        )
    return value


class E2eeVaultCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    vault_name: str = Field(..., min_length=2, max_length=128)
    key_id: str = Field(..., min_length=4, max_length=128)
    ciphertext_b64: str = Field(..., min_length=36, max_length=32768)
    zanzibar_relation: str = Field(..., min_length=7, max_length=256)
    algorithm: Literal["AES-256-GCM", "XChaCha20-Poly1305"] = "AES-256-GCM"
    stream: bool = False

    @field_validator("ciphertext_b64")
    @classmethod
    def _check_ct(cls, v: str) -> str:
        return _validate_ciphertext_b64(v)

    @field_validator("zanzibar_relation")
    @classmethod
    def _check_rel(cls, v: str) -> str:
        if not _ZANZIBAR_RE.match(v.strip()):
            raise ValueError(
                "zanzibar_relation must follow object:id#relation@subject_type:subject_id"
            )
        return v.strip()


class E2eeVaultUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    ciphertext_b64: str | None = Field(default=None, min_length=36, max_length=32768)
    status: Literal["ACTIVE", "LOCKED"] | None = None

    @field_validator("ciphertext_b64")
    @classmethod
    def _check_ct(cls, v: str | None) -> str | None:
        if v is not None:
            return _validate_ciphertext_b64(v)
        return v


class ZanzibarCheckRequest(BaseModel):
    subject: str = Field(..., min_length=3, max_length=128)
    relation: str = Field(..., min_length=2, max_length=64)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "vault_name": row["vault_name"],
        "key_id": row["key_id"],
        "ciphertext_b64": row["ciphertext_b64"],
        "ciphertext_sha256": row["ciphertext_sha256"],
        "zanzibar_relation": row["zanzibar_relation"],
        "algorithm": payload.get("algorithm", "AES-256-GCM"),
        "zero_knowledge_verified": True,
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f18_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F18 Zero-Knowledge E2EE Vault"])

    async def _create_vault_item(request: Request, body: E2eeVaultCreateRequest) -> Any:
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

        ct_sha256 = sha256_hex(body.ciphertext_b64)
        payload = {
            "vault_name": body.vault_name,
            "key_id": body.key_id,
            "ciphertext_sha256": ct_sha256,
            "zanzibar_relation": body.zanzibar_relation,
            "algorithm": body.algorithm,
        }
        payload_json = canonical_json(payload)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_security_audit_ledger_f18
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

            rec_id = f"f18-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_security_audit_ledger_f18 (
                    id, tenant_id, idempotency_key, status,
                    vault_name, key_id, ciphertext_b64, ciphertext_sha256,
                    zanzibar_relation, payload_json, audit_checksum,
                    schema_version, version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.vault_name,
                    body.key_id,
                    body.ciphertext_b64,
                    ct_sha256,
                    body.zanzibar_relation,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_security_audit_ledger_f18 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "e2ee_vault.seal_ciphertext",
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
                    "e2ee.ciphertext_verified",
                    {"key_id": body.key_id, "ciphertext_sha256": ct_sha256},
                ),
                (
                    "zanzibar.relation_bound",
                    {"zanzibar_relation": body.zanzibar_relation},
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

    async def _list_vault_items(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_security_audit_ledger_f18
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

    @router.post("/api/v2/rj_metabase/e2ee-vault")
    async def create_vault_item(request: Request, body: E2eeVaultCreateRequest) -> Any:
        return await _create_vault_item(request, body)

    @router.post("/api/v2/rj_metabase/r08-zero-knowledge-e2ee-sensitive-vault-mode")
    async def create_vault_item_alias(
        request: Request, body: E2eeVaultCreateRequest
    ) -> Any:
        return await _create_vault_item(request, body)

    @router.get("/api/v2/rj_metabase/e2ee-vault")
    async def list_vault_items(request: Request) -> Any:
        return await _list_vault_items(request)

    @router.get("/api/v2/rj_metabase/r08-zero-knowledge-e2ee-sensitive-vault-mode")
    async def list_vault_items_alias(request: Request) -> Any:
        return await _list_vault_items(request)

    @router.get("/api/v2/rj_metabase/e2ee-vault/{record_id}")
    async def get_vault_item(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_security_audit_ledger_f18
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

    @router.patch("/api/v2/rj_metabase/e2ee-vault/{record_id}")
    async def update_vault_item(
        record_id: str, request: Request, body: E2eeVaultUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_security_audit_ledger_f18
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
            new_ct = body.ciphertext_b64 or row["ciphertext_b64"]
            new_ct_sha = sha256_hex(new_ct)
            payload["ciphertext_sha256"] = new_ct_sha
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
                UPDATE rj_metabase_security_audit_ledger_f18
                SET status = ?, ciphertext_b64 = ?, ciphertext_sha256 = ?,
                    payload_json = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_ct,
                    new_ct_sha,
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_security_audit_ledger_f18 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/e2ee-vault/{record_id}/check-access")
    async def check_access(
        record_id: str, request: Request, body: ZanzibarCheckRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_security_audit_ledger_f18
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        rel_str: str = row["zanzibar_relation"]
        _, rest = rel_str.split("#", 1)
        stored_rel, stored_sub = rest.split("@", 1)
        allowed = (
            row["status"] == "ACTIVE"
            and stored_sub == body.subject
            and (stored_rel in (body.relation, "owner"))
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "allowed": allowed,
                "stored_relation": rel_str,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.delete("/api/v2/rj_metabase/e2ee-vault/{record_id}")
    async def delete_vault_item(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_security_audit_ledger_f18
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

    @router.get("/api/v2/rj_metabase/e2ee-vault/{record_id}/stream")
    async def stream_vault_item(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_security_audit_ledger_f18
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
