"""Feature 33 (R37-F33) — Full i18n, RTL & Regional Compliance Pack (4-layer production implementation)."""

from __future__ import annotations

import gzip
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

FEATURE_ID = "R37-F33"
EVENT_TYPE = "com.strataiq.r37.full_i18n_rtl_regional_compliance_pack.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/full-i18n-rtl-regional-compliance-pack"

_BCP47_RE = re.compile(r"^[a-z]{2,3}(-[A-Z]{2})?$")
_RTL_LANGS = frozenset({"ar", "he", "fa", "ur"})


class I18nPackCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    locale_bcp47: str = Field(..., min_length=2, max_length=16)
    compliance_regime: Literal["gdpr", "dpdp_in", "ccpa", "lgpd"] = "gdpr"
    messages: dict[str, str] = Field(..., min_length=1)
    stream: bool = False

    @field_validator("locale_bcp47")
    @classmethod
    def _check_locale(cls, v: str) -> str:
        val = v.strip()
        if not _BCP47_RE.match(val):
            raise ValueError(
                "locale_bcp47 must match BCP-47 (e.g. ar-SA, hi-IN, en-US)"
            )
        return val


class I18nPackUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "ARCHIVED"] | None = None


def _direction_for_locale(locale: str) -> str:
    lang = locale.split("-")[0].lower()
    return "rtl" if lang in _RTL_LANGS else "ltr"


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "locale_bcp47": row["locale_bcp47"],
        "text_direction": row["text_direction"],
        "compliance_regime": row["compliance_regime"],
        "message_count": int(row["message_count"]),
        "gzip_bytes": int(row["gzip_bytes"]),
        "size_sla_met": int(row["gzip_bytes"]) < 15360,
        "bundle_sha256": row["bundle_sha256"],
        "messages": payload.get("messages", {}),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f33_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F33 i18n, RTL & Regional Compliance"])

    async def _create_pack(request: Request, body: I18nPackCreateRequest) -> Any:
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

        direction = _direction_for_locale(body.locale_bcp47)
        payload = {
            "locale_bcp47": body.locale_bcp47,
            "text_direction": direction,
            "compliance_regime": body.compliance_regime,
            "messages": body.messages,
        }
        payload_json = canonical_json(payload)
        gzip_bytes = len(gzip.compress(payload_json.encode("utf-8"), mtime=0))
        bundle_sha = sha256_hex(payload_json)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_i18n_override_bundles_f33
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

            rec_id = f"f33-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_i18n_override_bundles_f33 (
                    id, tenant_id, idempotency_key, status,
                    locale_bcp47, text_direction, compliance_regime,
                    message_count, gzip_bytes, bundle_sha256,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.locale_bcp47,
                    direction,
                    body.compliance_regime,
                    len(body.messages),
                    gzip_bytes,
                    bundle_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_i18n_override_bundles_f33 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            len(body.messages),
            "i18n.compile_pack",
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
                    "icu.compiled",
                    {
                        "direction": direction,
                        "gzip_bytes": gzip_bytes,
                        "size_sla_met": gzip_bytes < 15360,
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

    async def _list_packs(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_i18n_override_bundles_f33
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

    @router.post("/api/v2/rj_metabase/i18n-packs")
    async def create_pack(request: Request, body: I18nPackCreateRequest) -> Any:
        return await _create_pack(request, body)

    @router.post("/api/v2/rj_metabase/full-i18n-rtl-regional-compliance-pack")
    async def create_pack_alias(request: Request, body: I18nPackCreateRequest) -> Any:
        return await _create_pack(request, body)

    @router.get("/api/v2/rj_metabase/i18n-packs")
    async def list_packs(request: Request) -> Any:
        return await _list_packs(request)

    @router.get("/api/v2/rj_metabase/full-i18n-rtl-regional-compliance-pack")
    async def list_packs_alias(request: Request) -> Any:
        return await _list_packs(request)

    @router.get("/api/v2/rj_metabase/i18n-packs/{record_id}")
    async def get_pack(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_i18n_override_bundles_f33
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

    @router.patch("/api/v2/rj_metabase/i18n-packs/{record_id}")
    async def update_pack(
        record_id: str, request: Request, body: I18nPackUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_i18n_override_bundles_f33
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
                UPDATE rj_metabase_i18n_override_bundles_f33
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
                "SELECT * FROM rj_metabase_i18n_override_bundles_f33 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/i18n-packs/{record_id}/compile-bundle")
    async def compile_bundle(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_i18n_override_bundles_f33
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
                "id": record_id,
                "locale_bcp47": row["locale_bcp47"],
                "text_direction": row["text_direction"],
                "gzip_bytes": int(row["gzip_bytes"]),
                "size_sla_met": int(row["gzip_bytes"]) < 15360,
                "bundle_sha256": row["bundle_sha256"],
                "latency_ms": measure_ms(t0),
            },
        )

    @router.delete("/api/v2/rj_metabase/i18n-packs/{record_id}")
    async def delete_pack(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_i18n_override_bundles_f33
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

    @router.get("/api/v2/rj_metabase/i18n-packs/{record_id}/stream")
    async def stream_pack(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_i18n_override_bundles_f33
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
