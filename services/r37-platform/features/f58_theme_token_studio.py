"""Feature 58 (R37-F58) — White-Label Theme & Design-Token Studio (4-layer production implementation)."""

from __future__ import annotations

import json
import re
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

FEATURE_ID = "R37-F58"
EVENT_TYPE = "com.strataiq.r37.white_label_theme_design_token_studio.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/white-label-theme-design-token-studio"
_TOKEN_KEY_RE = re.compile(r"^--r37-[a-z0-9-]{2,48}$")
_UNSAFE_CSS_RE = re.compile(
    r"(javascript:|url\s*\(|<script|expression\s*\(|@import)", re.IGNORECASE
)


class ThemeStudioCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    theme_slug: str = Field(..., min_length=3, max_length=96)
    isolation_mode: Literal["shadow_dom", "iframe"] = "shadow_dom"
    allowed_origins: list[str] = Field(..., min_length=1, max_length=16)
    css_tokens: dict[str, str] = Field(..., min_length=1, max_length=64)
    brand_asset_hmac_secret: str | None = Field(
        default=None, min_length=12, max_length=256
    )
    stream: bool = False

    @field_validator("allowed_origins")
    @classmethod
    def _check_origins(cls, origins: list[str]) -> list[str]:
        cleaned = sorted({o.strip() for o in origins if o.strip()})
        if not cleaned:
            raise ValueError("allowed_origins must not be empty")
        for o in cleaned:
            if not o.startswith("https://"):
                raise ValueError("all allowed_origins must use https://")
        return cleaned

    @field_validator("css_tokens")
    @classmethod
    def _check_tokens(cls, tokens: dict[str, str]) -> dict[str, str]:
        cleaned: dict[str, str] = {}
        for k, v in tokens.items():
            key = k.strip()
            val = v.strip()
            if not _TOKEN_KEY_RE.match(key):
                raise ValueError(f"invalid CSS design token key: {k}")
            if not val or len(val) > 96 or _UNSAFE_CSS_RE.search(val):
                raise ValueError(f"unsafe CSS design token value for {k}")
            cleaned[key] = val
        return cleaned


class ThemeStudioUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "DRAFT", "ARCHIVED"] | None = None
    isolation_mode: Literal["shadow_dom", "iframe"] | None = None


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "theme_slug": row["theme_slug"],
        "isolation_mode": row["isolation_mode"],
        "allowed_origins": payload.get("allowed_origins", []),
        "css_tokens": payload.get("css_tokens", {}),
        "token_count": int(row["token_count"]),
        "brand_secret_sealed": bool(row["sealed_brand_secret_ct"]),
        "theme_sha256": row["theme_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f58_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F58 White-Label Theme & Design-Token Studio"])

    async def _create_theme(request: Request, body: ThemeStudioCreateRequest) -> Any:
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
            body.model_dump(exclude={"brand_asset_hmac_secret"}),
        )
        if blocked is not None:
            return blocked

        payload = {
            "theme_slug": body.theme_slug,
            "isolation_mode": body.isolation_mode,
            "allowed_origins": body.allowed_origins,
            "css_tokens": dict(sorted(body.css_tokens.items())),
        }
        payload_json = canonical_json(payload)
        secret = get_validated_signing_secret()
        sealed_sec = (
            encrypt_aes_gcm(secret, body.brand_asset_hmac_secret)
            if body.brand_asset_hmac_secret
            else ""
        )
        theme_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_theme_studios_f58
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

            rec_id = f"f58-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_theme_studios_f58 (
                    id, tenant_id, idempotency_key, status,
                    theme_slug, isolation_mode, token_count,
                    sealed_brand_secret_ct, theme_sha256, payload_json,
                    audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.theme_slug,
                    body.isolation_mode,
                    len(body.css_tokens),
                    sealed_sec,
                    theme_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_theme_studios_f58 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            len(body.css_tokens),
            "theme.publish_tokens",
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
                    "theme.published",
                    {
                        "theme_slug": body.theme_slug,
                        "isolation_mode": body.isolation_mode,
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

    async def _list_themes(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_theme_studios_f58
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

    @router.post("/api/v2/rj_metabase/theme-studios")
    async def create_theme(request: Request, body: ThemeStudioCreateRequest) -> Any:
        return await _create_theme(request, body)

    @router.post("/api/v2/rj_metabase/white-label-theme-design-token-studio")
    async def create_theme_alias(
        request: Request, body: ThemeStudioCreateRequest
    ) -> Any:
        return await _create_theme(request, body)

    @router.get("/api/v2/rj_metabase/theme-studios")
    async def list_themes(request: Request) -> Any:
        return await _list_themes(request)

    @router.get("/api/v2/rj_metabase/white-label-theme-design-token-studio")
    async def list_themes_alias(request: Request) -> Any:
        return await _list_themes(request)

    @router.get("/api/v2/rj_metabase/theme-studios/{record_id}")
    async def get_theme(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_theme_studios_f58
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

    @router.patch("/api/v2/rj_metabase/theme-studios/{record_id}")
    async def update_theme(
        record_id: str, request: Request, body: ThemeStudioUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_theme_studios_f58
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
            new_mode = body.isolation_mode or row["isolation_mode"]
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
                UPDATE rj_metabase_theme_studios_f58
                SET status = ?, isolation_mode = ?, audit_checksum = ?,
                    version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_mode,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_theme_studios_f58 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/theme-studios/{record_id}/compile-css")
    async def compile_css(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_theme_studios_f58
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        payload = json.loads(row["payload_json"])
        selector = ":host" if row["isolation_mode"] == "shadow_dom" else ":root"
        decls = "\n".join(
            f"  {k}: {v};" for k, v in sorted(payload.get("css_tokens", {}).items())
        )
        stylesheet = f"{selector} {{\n{decls}\n}}"
        origins = " ".join(payload.get("allowed_origins", []))
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "isolation_mode": row["isolation_mode"],
                "origin_locked": True,
                "csp_frame_ancestors": f"frame-ancestors {origins}",
                "stylesheet": stylesheet,
                "theme_sha256": row["theme_sha256"],
                "latency_ms": measure_ms(t0),
            },
        )

    @router.delete("/api/v2/rj_metabase/theme-studios/{record_id}")
    async def delete_theme(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_theme_studios_f58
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

    @router.get("/api/v2/rj_metabase/theme-studios/{record_id}/stream")
    async def stream_theme(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_theme_studios_f58
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
