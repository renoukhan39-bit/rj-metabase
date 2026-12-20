"""Shared production repository base, SSE streaming, resilience & response helpers for R37 features."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterator
from typing import Any

from auth_guard import AuthenticatedPrincipal, R37AuthGuard
from db import (
    R37Database,
    TenantResilienceController,
    build_cloudevent,
    canonical_json,
    chained_audit_checksum,
    sha256_hex,
    utc_now_iso,
)
from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse


class R37FeatureContext:
    """Dependency-injected runtime context for all R37 feature routers."""

    def __init__(
        self,
        db: R37Database,
        guard: R37AuthGuard,
        resilience: TenantResilienceController,
    ) -> None:
        self.db = db
        self.guard = guard
        self.resilience = resilience


def no_store_json(status_code: int, content: dict[str, Any]) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=content,
        headers={"Cache-Control": "no-store"},
    )


def check_rate_and_degraded(
    ctx: R37FeatureContext,
    principal: AuthenticatedPrincipal,
    feature_id: str,
    idempotency_key: str,
    payload: dict[str, Any],
) -> JSONResponse | None:
    if not ctx.resilience.allow_request(principal.tenant_id):
        return no_store_json(
            429,
            {
                "error": "RATE_LIMIT_EXCEEDED",
                "feature_id": feature_id,
                "tenant_id": principal.tenant_id,
                "retryable": True,
            },
        )
    if ctx.resilience.is_degraded(principal.tenant_id):
        fallback_payload_json = canonical_json(
            {
                "degraded_fallback_used": True,
                "feature_id": feature_id,
                "input": payload,
            }
        )
        checksum = chained_audit_checksum(
            None,
            principal.tenant_id,
            idempotency_key,
            "DEGRADED",
            fallback_payload_json,
            1,
        )
        fallback_record = {
            "id": f"{feature_id.lower()}-degraded-{sha256_hex(principal.tenant_id + idempotency_key)[:12]}",
            "tenant_id": principal.tenant_id,
            "idempotency_key": idempotency_key,
            "status": "DEGRADED",
            "version": 1,
            "audit_checksum": checksum,
            "degraded_fallback_used": True,
        }
        return no_store_json(
            503,
            {
                "code": "OWN15_PROVIDER_UNAVAILABLE",
                "protocol": "SES-2",
                "retryable": True,
                "degraded": True,
                "degraded_fallback_used": True,
                "correlation_id": f"corr-{uuid.uuid4().hex[:12]}",
                "fallback_record": fallback_record,
            },
        )
    return None


def record_checkpoints(
    db: R37Database,
    tenant_id: str,
    feature_id: str,
    record_id: str,
    event_type: str,
    source: str,
    stages: list[tuple[str, dict[str, Any]]],
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    now = utc_now_iso()
    with db.connection() as conn:
        for stage, data in stages:
            ce = build_cloudevent(
                event_type,
                source,
                tenant_id,
                record_id,
                {"checkpoint": stage, **data},
            )
            conn.execute(
                """
                INSERT INTO r37_feature_checkpoints
                    (id, tenant_id, feature_id, record_id, checkpoint, event_type, cloudevent_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ce["id"],
                    tenant_id,
                    feature_id,
                    record_id,
                    stage,
                    event_type,
                    canonical_json(ce),
                    now,
                ),
            )
            events.append(ce)
    return events


def load_checkpoints(
    db: R37Database,
    tenant_id: str,
    feature_id: str,
    record_id: str,
) -> list[dict[str, Any]]:
    with db.connection() as conn:
        rows = conn.execute(
            """
            SELECT cloudevent_json FROM r37_feature_checkpoints
            WHERE tenant_id = ? AND feature_id = ? AND record_id = ?
            ORDER BY created_at ASC, id ASC
            """,
            (tenant_id, feature_id, record_id),
        ).fetchall()
    return [json.loads(r["cloudevent_json"]) for r in rows]


def delete_checkpoints(
    db: R37Database, tenant_id: str, feature_id: str, record_id: str
) -> None:
    """Cascade-delete checkpoints on soft-delete so deleted records never resurrect via stream endpoints."""
    with db.connection() as conn:
        conn.execute(
            "DELETE FROM r37_feature_checkpoints WHERE tenant_id = ? AND feature_id = ? AND record_id = ?",
            (tenant_id, feature_id, record_id),
        )


def sse_stream_response(
    event_type: str, events: list[dict[str, Any]]
) -> StreamingResponse:
    def _gen() -> Iterator[str]:
        for ev in events:
            yield f"id: {ev['id']}\nevent: {event_type}\ndata: {canonical_json(ev)}\n\n"

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


def wants_sse(request: Request, explicit_stream: bool = False) -> bool:
    if explicit_stream:
        return True
    accept = request.headers.get("accept", "")
    return "text/event-stream" in accept.lower()


def extract_idempotency_key(request: Request, body_key: str | None) -> str:
    hdr = request.headers.get("idempotency-key", "").strip()
    key = hdr or (body_key or "").strip()
    if not key:
        key = f"auto-{uuid.uuid4().hex[:16]}"
    return key


def measure_ms(start_perf: float) -> float:
    return round((time.perf_counter() - start_perf) * 1000.0, 3)
