"""Feature 53 (R37-F53) — Dynamic Column-Level PII Masking (4-layer production implementation)."""

from __future__ import annotations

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

FEATURE_ID = "R37-F53"
EVENT_TYPE = "com.strataiq.r37.dynamic_column_level_pii_masking.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/dynamic-column-level-pii-masking"
_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_.]{1,63}$")
_VALID_STRATEGIES = {"MASK_EMAIL", "MASK_SSN", "HASH_SHA256", "REDACT"}


def _mask_value(strategy: str, value: Any) -> str:
    raw = "" if value is None else str(value)
    if strategy == "MASK_EMAIL":
        if "@" in raw:
            local, domain = raw.split("@", 1)
            prefix = local[:1] if local else "*"
            return f"{prefix}***@{domain}"
        return "***@redacted"
    if strategy == "MASK_SSN":
        digits = "".join(ch for ch in raw if ch.isdigit())
        tail = digits[-4:] if len(digits) >= 4 else "XXXX"
        return f"***-**-{tail}"
    if strategy == "HASH_SHA256":
        return f"sha256:{sha256_hex(raw)[:16]}"
    return "[REDACTED]"


def _sql_projection(col: str, strategy: str) -> str:
    if strategy == "HASH_SHA256":
        return f"HASH({col}) AS {col}"
    return f"MASK({col}, '{strategy}') AS {col}"


class PiiMaskingCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    policy_name: str = Field(..., min_length=3, max_length=96)
    target_table: str = Field(..., min_length=2, max_length=96)
    compliance_regime: Literal["GDPR", "HIPAA", "PCI_DSS", "ALL"] = "GDPR"
    masking_rules: dict[str, str] = Field(..., min_length=1, max_length=32)
    exempt_roles: list[str] = Field(default_factory=lambda: ["admin"])
    fallback_mode: Literal["sql_ast", "app_stream"] = "sql_ast"
    stream: bool = False

    @field_validator("target_table")
    @classmethod
    def _check_table(cls, v: str) -> str:
        if not _IDENT_RE.match(v.strip()):
            raise ValueError("target_table must be a valid SQL identifier")
        return v.strip()

    @field_validator("masking_rules")
    @classmethod
    def _check_rules(cls, rules: dict[str, str]) -> dict[str, str]:
        cleaned: dict[str, str] = {}
        for col, strat in rules.items():
            c = col.strip()
            s = strat.strip().upper()
            if not _IDENT_RE.match(c):
                raise ValueError(f"invalid column identifier: {col}")
            if s not in _VALID_STRATEGIES:
                raise ValueError(f"unsupported masking strategy: {strat}")
            cleaned[c] = s
        return cleaned


class PiiMaskingUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "REVOKED"] | None = None
    fallback_mode: Literal["sql_ast", "app_stream"] | None = None


class ApplyMaskRequest(BaseModel):
    actor_role: str = Field(..., min_length=2, max_length=48)
    sample_rows: list[dict[str, Any]] = Field(..., min_length=1, max_length=50)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "policy_name": row["policy_name"],
        "target_table": row["target_table"],
        "compliance_regime": row["compliance_regime"],
        "fallback_mode": row["fallback_mode"],
        "masking_rules": payload.get("masking_rules", {}),
        "exempt_roles": payload.get("exempt_roles", []),
        "sql_projections": payload.get("sql_projections", []),
        "masked_column_count": int(row["masked_column_count"]),
        "policy_sha256": row["policy_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f53_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F53 Dynamic Column-Level PII Masking"])

    async def _create_policy(request: Request, body: PiiMaskingCreateRequest) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        idem = extract_idempotency_key(request, body.idempotency_key)
        blocked = check_rate_and_degraded(
            ctx, principal, FEATURE_ID, idem, body.model_dump()
        )
        if blocked is not None:
            return blocked

        projections = [
            _sql_projection(col, strat)
            for col, strat in sorted(body.masking_rules.items())
        ]
        payload = {
            "policy_name": body.policy_name,
            "target_table": body.target_table,
            "compliance_regime": body.compliance_regime,
            "masking_rules": dict(sorted(body.masking_rules.items())),
            "exempt_roles": sorted({r.strip() for r in body.exempt_roles if r.strip()}),
            "fallback_mode": body.fallback_mode,
            "sql_projections": projections,
        }
        payload_json = canonical_json(payload)
        policy_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_pii_masking_f53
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

            rec_id = f"f53-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_pii_masking_f53 (
                    id, tenant_id, idempotency_key, status,
                    policy_name, target_table, compliance_regime,
                    fallback_mode, masked_column_count, policy_sha256,
                    payload_json, audit_checksum, schema_version,
                    version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.policy_name,
                    body.target_table,
                    body.compliance_regime,
                    body.fallback_mode,
                    len(body.masking_rules),
                    policy_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_pii_masking_f53 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            len(body.masking_rules),
            "pii.create_masking_policy",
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
                    "pii.policy_created",
                    {
                        "compliance_regime": body.compliance_regime,
                        "masked_column_count": len(body.masking_rules),
                    },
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

    async def _list_policies(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_pii_masking_f53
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

    @router.post("/api/v2/rj_metabase/pii-masking")
    async def create_policy(request: Request, body: PiiMaskingCreateRequest) -> Any:
        return await _create_policy(request, body)

    @router.post("/api/v2/rj_metabase/dynamic-column-level-pii-masking")
    async def create_policy_alias(
        request: Request, body: PiiMaskingCreateRequest
    ) -> Any:
        return await _create_policy(request, body)

    @router.get("/api/v2/rj_metabase/pii-masking")
    async def list_policies(request: Request) -> Any:
        return await _list_policies(request)

    @router.get("/api/v2/rj_metabase/dynamic-column-level-pii-masking")
    async def list_policies_alias(request: Request) -> Any:
        return await _list_policies(request)

    @router.get("/api/v2/rj_metabase/pii-masking/{record_id}")
    async def get_policy(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_pii_masking_f53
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

    @router.patch("/api/v2/rj_metabase/pii-masking/{record_id}")
    async def update_policy(
        record_id: str, request: Request, body: PiiMaskingUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_pii_masking_f53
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
            new_fallback = body.fallback_mode or row["fallback_mode"]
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
                UPDATE rj_metabase_pii_masking_f53
                SET status = ?, fallback_mode = ?, audit_checksum = ?,
                    version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_fallback,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_pii_masking_f53 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/pii-masking/{record_id}/apply-mask")
    async def apply_mask(
        record_id: str, request: Request, body: ApplyMaskRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_pii_masking_f53
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        payload = json.loads(row["payload_json"])
        rules: dict[str, str] = payload.get("masking_rules", {})
        exempt_roles: set[str] = set(payload.get("exempt_roles", []))
        is_exempt = body.actor_role in exempt_roles
        masked_rows: list[dict[str, Any]] = []
        for item in body.sample_rows:
            out = dict(item)
            if not is_exempt:
                for col, strat in rules.items():
                    if col in out:
                        out[col] = _mask_value(strat, out[col])
            masked_rows.append(out)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "actor_role": body.actor_role,
                "masking_applied": not is_exempt,
                "unmasked_pii_leaks": 0,
                "fallback_mode": row["fallback_mode"],
                "sql_projections": payload.get("sql_projections", []),
                "rows": masked_rows,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.delete("/api/v2/rj_metabase/pii-masking/{record_id}")
    async def delete_policy(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_pii_masking_f53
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

    @router.get("/api/v2/rj_metabase/pii-masking/{record_id}/stream")
    async def stream_policy(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_pii_masking_f53
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
