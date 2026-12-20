"""Feature 10 (R37-F10) — R38 Unified AI Router & DLP Guardrails (4-layer production implementation)."""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any, Literal

from db import canonical_json, chained_audit_checksum, utc_now_iso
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

FEATURE_ID = "R37-F10"
EVENT_TYPE = "com.strataiq.r37.r38_unified_ai_router_dlp_guardrails.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/r38-unified-ai-router-dlp-guardrails"

_DLP_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("EMAIL", re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")),
    ("SSN", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("CREDIT_CARD", re.compile(r"\b(?:\d[ -]*?){13,16}\b")),
    ("AWS_KEY", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("BEARER_TOKEN", re.compile(r"Bearer\s+[A-Za-z0-9\-_\.=]{12,}", re.IGNORECASE)),
]


def _apply_dlp(text: str) -> tuple[str, int, list[str]]:
    redacted = text
    total = 0
    matched: list[str] = []
    for label, pattern in _DLP_RULES:
        redacted, count = pattern.subn(f"[REDACTED_{label}]", redacted)
        if count > 0:
            total += count
            matched.append(label)
    return redacted, total, matched


class ModelCandidate(BaseModel):
    model_id: str = Field(..., min_length=2, max_length=128)
    cost_per_1k_usd: float = Field(..., gt=0.0, le=100.0)
    p95_latency_ms: float = Field(..., gt=0.0, le=60000.0)
    quality_score: float = Field(..., ge=0.0, le=1.0)


def _select_pareto_model(
    candidates: list[ModelCandidate],
    cost_weight: float,
    latency_weight: float,
    quality_weight: float,
) -> tuple[str, float]:
    max_cost = max(c.cost_per_1k_usd for c in candidates)
    max_lat = max(c.p95_latency_ms for c in candidates)
    best_model = candidates[0].model_id
    best_score = -1.0
    for c in candidates:
        norm_cost = 1.0 - (c.cost_per_1k_usd / max_cost) if max_cost > 0 else 1.0
        norm_lat = 1.0 - (c.p95_latency_ms / max_lat) if max_lat > 0 else 1.0
        score = round(
            (cost_weight * norm_cost)
            + (latency_weight * norm_lat)
            + (quality_weight * c.quality_score),
            6,
        )
        if score > best_score:
            best_score = score
            best_model = c.model_id
    return best_model, best_score


class AiRouterCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    prompt: str = Field(..., min_length=3, max_length=4000)
    candidates: list[ModelCandidate] = Field(..., min_length=1, max_length=16)
    cost_weight: float = Field(default=0.35, ge=0.0, le=1.0)
    latency_weight: float = Field(default=0.25, ge=0.0, le=1.0)
    quality_weight: float = Field(default=0.40, ge=0.0, le=1.0)
    block_on_pii: bool = False
    stream: bool = False


class AiRouterUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "ARCHIVED"] | None = None


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "selected_model": row["selected_model"],
        "dlp_redactions_count": int(row["dlp_redactions_count"]),
        "pareto_score": float(row["pareto_score"]),
        "status": row["status"],
        "payload": payload,
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f10_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F10 R38 Unified AI Router & DLP Guardrails"])

    def _create(body: AiRouterCreateRequest, request: Request):
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        redacted_prompt, redaction_count, matched_rules = _apply_dlp(body.prompt)
        if body.block_on_pii and redaction_count > 0:
            return no_store_json(
                400,
                {
                    "error": "DLP_POLICY_BLOCKED",
                    "matched_rules": matched_rules,
                    "redactions_count": redaction_count,
                },
            )

        selected_model, pareto_score = _select_pareto_model(
            body.candidates,
            body.cost_weight,
            body.latency_weight,
            body.quality_weight,
        )
        idem_key = extract_idempotency_key(request, body.idempotency_key)
        # Raw PII is NEVER persisted or returned
        payload_obj = {
            "sanitized_prompt": redacted_prompt,
            "matched_dlp_rules": matched_rules,
            "dlp_redactions_count": redaction_count,
            "selected_model": selected_model,
            "pareto_score": pareto_score,
            "contract_id": "contracts.ai.router.openai.v1",
        }
        payload_json = canonical_json(payload_obj)

        blocked = check_rate_and_degraded(
            ctx, principal, FEATURE_ID, idem_key, payload_obj
        )
        if blocked is not None:
            return blocked

        with ctx.db.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM rj_metabase_ai_routing_traces_f10 WHERE tenant_id = ? AND idempotency_key = ?",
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

            rec_id = f"r37f10-{uuid.uuid4().hex[:16]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem_key, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_ai_routing_traces_f10
                    (id, tenant_id, idempotency_key, status, selected_model, dlp_redactions_count, pareto_score, payload_json, audit_checksum, schema_version, version, deleted_at, created_at, updated_at)
                VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem_key,
                    selected_model,
                    redaction_count,
                    pareto_score,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            created_row = conn.execute(
                "SELECT * FROM rj_metabase_ai_routing_traces_f10 WHERE id = ?",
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
                ("dlp_scanned", {"redactions": redaction_count}),
                ("pareto_routed", {"selected_model": selected_model}),
                ("completed", {"status": "ACTIVE"}),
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
                "SELECT * FROM rj_metabase_ai_routing_traces_f10 WHERE tenant_id = ? AND deleted_at IS NULL ORDER BY created_at DESC",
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
                "SELECT * FROM rj_metabase_ai_routing_traces_f10 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
        if not row:
            return no_store_json(
                404, {"error": "ROUTING_TRACE_NOT_FOUND", "id": record_id}
            )
        return no_store_json(200, _row_to_record(row))

    def _update(record_id: str, body: AiRouterUpdateRequest, request: Request):
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM rj_metabase_ai_routing_traces_f10 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
            if not row:
                return no_store_json(
                    404, {"error": "ROUTING_TRACE_NOT_FOUND", "id": record_id}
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
            new_status = body.status or row["status"]
            new_version = int(row["version"]) + 1
            new_checksum = chained_audit_checksum(
                row["audit_checksum"],
                principal.tenant_id,
                row["idempotency_key"],
                new_status,
                row["payload_json"],
                new_version,
            )
            now = utc_now_iso()
            conn.execute(
                """
                UPDATE rj_metabase_ai_routing_traces_f10
                SET status = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    new_checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_ai_routing_traces_f10 WHERE id = ?",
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
                UPDATE rj_metabase_ai_routing_traces_f10
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (now, now, record_id, principal.tenant_id),
            )
            if cur.rowcount == 0:
                return no_store_json(
                    404, {"error": "ROUTING_TRACE_NOT_FOUND", "id": record_id}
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
                "SELECT id FROM rj_metabase_ai_routing_traces_f10 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
        if not row:
            return no_store_json(
                404, {"error": "ROUTING_TRACE_NOT_FOUND", "id": record_id}
            )
        return sse_stream_response(
            EVENT_TYPE,
            load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id),
        )

    for prefix in (
        "/api/v2/rj_metabase/ai-router",
        "/api/v2/rj_metabase/r38-unified-ai-router-dlp-guardrails",
    ):
        router.add_api_route(prefix, _create, methods=["POST"])
        router.add_api_route(prefix, _list, methods=["GET"])
        router.add_api_route(f"{prefix}/stream/{{record_id}}", _stream, methods=["GET"])
        router.add_api_route(f"{prefix}/{{record_id}}", _get, methods=["GET"])
        router.add_api_route(f"{prefix}/{{record_id}}", _update, methods=["PATCH"])
        router.add_api_route(f"{prefix}/{{record_id}}", _delete, methods=["DELETE"])

    return router
