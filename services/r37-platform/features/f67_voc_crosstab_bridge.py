"""Feature 67 (R37-F67) — R22 VoC Qual-to-Quant Cross-Tab Bridge (4-layer production implementation)."""

from __future__ import annotations

import time
import uuid
from collections import defaultdict
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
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

FEATURE_ID = "R37-F67"
EVENT_TYPE = "com.strataiq.r37.r22_voc_qual_to_quant_cross_tab_bridge.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/r22-voc-qual-to-quant-cross-tab-bridge"


class VocCrossTabCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    bridge_slug: str = Field(..., min_length=3, max_length=96)
    min_k_anonymity: int = Field(default=5, ge=5, le=1000)
    voc_source: Literal["R22", "intercom", "zendesk"] = "R22"
    quant_source: Literal["R20", "R26", "warehouse"] = "R20"
    join_key: Literal["account_domain", "account_id", "customer_org_id"] = (
        "account_domain"
    )
    stream: bool = False


class VocCrossTabUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "ARCHIVED"] | None = None
    min_k_anonymity: int | None = Field(default=None, ge=5, le=1000)


class VocFeedbackRow(BaseModel):
    account_key: str = Field(..., min_length=2, max_length=128)
    theme: str = Field(..., min_length=2, max_length=64)
    sentiment_score: float = Field(..., ge=-1.0, le=1.0)
    arr_usd: float = Field(..., ge=0.0)
    churn_risk: bool = False


class RunCrossTabRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    rows: list[VocFeedbackRow] = Field(..., min_length=1, max_length=5000)


def _row_to_record(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "bridge_slug": row["bridge_slug"],
        "min_k_anonymity": int(row["min_k_anonymity"]),
        "voc_source": row["voc_source"],
        "quant_source": row["quant_source"],
        "join_key": row["join_key"],
        "crosstabs_run": int(row["crosstabs_run"]),
        "bridge_sha256": row["bridge_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f67_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F67 R22 VoC Qual-to-Quant Cross-Tab Bridge"])

    async def _create_bridge(request: Request, body: VocCrossTabCreateRequest) -> Any:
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

        payload = {
            "bridge_slug": body.bridge_slug,
            "min_k_anonymity": body.min_k_anonymity,
            "voc_source": body.voc_source,
            "quant_source": body.quant_source,
            "join_key": body.join_key,
        }
        payload_json = canonical_json(payload)
        bridge_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_voc_crosstab_f67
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

            rec_id = f"f67-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_voc_crosstab_f67 (
                    id, tenant_id, idempotency_key, status,
                    bridge_slug, min_k_anonymity, voc_source,
                    quant_source, join_key, crosstabs_run,
                    bridge_sha256, payload_json, audit_checksum,
                    schema_version, version, deleted_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.bridge_slug,
                    body.min_k_anonymity,
                    body.voc_source,
                    body.quant_source,
                    body.join_key,
                    bridge_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_voc_crosstab_f67 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "voc_crosstab.create",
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
                    "voc_crosstab.created",
                    {
                        "voc_source": body.voc_source,
                        "quant_source": body.quant_source,
                        "min_k_anonymity": body.min_k_anonymity,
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

    async def _list_bridges(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_voc_crosstab_f67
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

    @router.post("/api/v2/rj_metabase/voc-crosstabs")
    async def create_bridge(request: Request, body: VocCrossTabCreateRequest) -> Any:
        return await _create_bridge(request, body)

    @router.post("/api/v2/rj_metabase/r22-voc-qual-to-quant-cross-tab-bridge")
    async def create_bridge_alias(
        request: Request, body: VocCrossTabCreateRequest
    ) -> Any:
        return await _create_bridge(request, body)

    @router.get("/api/v2/rj_metabase/voc-crosstabs")
    async def list_bridges(request: Request) -> Any:
        return await _list_bridges(request)

    @router.get("/api/v2/rj_metabase/r22-voc-qual-to-quant-cross-tab-bridge")
    async def list_bridges_alias(request: Request) -> Any:
        return await _list_bridges(request)

    @router.get("/api/v2/rj_metabase/voc-crosstabs/{bridge_id}")
    async def get_bridge(bridge_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_voc_crosstab_f67
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (bridge_id, principal.tenant_id),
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

    @router.patch("/api/v2/rj_metabase/voc-crosstabs/{bridge_id}")
    async def update_bridge(
        bridge_id: str, request: Request, body: VocCrossTabUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_voc_crosstab_f67
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (bridge_id, principal.tenant_id),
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
            new_min_k = (
                body.min_k_anonymity
                if body.min_k_anonymity is not None
                else int(row["min_k_anonymity"])
            )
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
                UPDATE rj_metabase_voc_crosstab_f67
                SET status = ?, min_k_anonymity = ?, audit_checksum = ?,
                    version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_min_k,
                    checksum,
                    new_version,
                    now,
                    bridge_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_voc_crosstab_f67 WHERE id = ?",
                (bridge_id,),
            ).fetchone()
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(updated),
            },
        )

    @router.post("/api/v2/rj_metabase/voc-crosstabs/{bridge_id}/cross-tab")
    async def run_cross_tab(
        bridge_id: str, request: Request, body: RunCrossTabRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_voc_crosstab_f67
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (bridge_id, principal.tenant_id),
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

            min_k = int(row["min_k_anonymity"])
            buckets: dict[str, dict[str, Any]] = defaultdict(
                lambda: {
                    "accounts": set(),
                    "feedback_count": 0,
                    "total_arr_usd": 0.0,
                    "churn_risk_arr_usd": 0.0,
                    "sentiment_sum": 0.0,
                }
            )
            for item in body.rows:
                theme_key = item.theme.strip()
                acct_key = item.account_key.strip().lower()
                bucket = buckets[theme_key]
                bucket["accounts"].add(acct_key)
                bucket["feedback_count"] += 1
                bucket["total_arr_usd"] += item.arr_usd
                if item.churn_risk:
                    bucket["churn_risk_arr_usd"] += item.arr_usd
                bucket["sentiment_sum"] += item.sentiment_score

            published_cells: list[dict[str, Any]] = []
            suppressed_themes_count = 0
            for theme_name, bucket in buckets.items():
                distinct_accounts = len(bucket["accounts"])
                if distinct_accounts < min_k:
                    suppressed_themes_count += 1
                    continue
                feedback_count = int(bucket["feedback_count"])
                published_cells.append(
                    {
                        "theme": theme_name,
                        "distinct_accounts": distinct_accounts,
                        "feedback_count": feedback_count,
                        "total_arr_usd": round(float(bucket["total_arr_usd"]), 2),
                        "churn_risk_arr_usd": round(
                            float(bucket["churn_risk_arr_usd"]), 2
                        ),
                        "avg_sentiment": round(
                            float(bucket["sentiment_sum"]) / feedback_count, 4
                        ),
                    }
                )
            published_cells.sort(key=lambda c: (-c["total_arr_usd"], c["theme"]))

            new_crosstabs_run = int(row["crosstabs_run"]) + 1
            new_version = int(row["version"]) + 1
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                row["audit_checksum"],
                principal.tenant_id,
                row["idempotency_key"],
                row["status"],
                row["payload_json"],
                new_version,
            )
            conn.execute(
                """
                UPDATE rj_metabase_voc_crosstab_f67
                SET crosstabs_run = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_crosstabs_run,
                    checksum,
                    new_version,
                    now,
                    bridge_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_voc_crosstab_f67 WHERE id = ?",
                (bridge_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            bridge_id,
            1,
            "voc_crosstab.run",
            elapsed,
        )
        events = record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            bridge_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [
                (
                    "voc_crosstab.executed",
                    {
                        "min_k_anonymity": min_k,
                        "published_themes_count": len(published_cells),
                        "suppressed_themes_count": suppressed_themes_count,
                        "crosstabs_run": new_crosstabs_run,
                    },
                ),
            ],
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "min_k_anonymity": min_k,
                "total_rows_processed": len(body.rows),
                "published_cells": published_cells,
                "suppressed_themes_count": suppressed_themes_count,
                "record": _row_to_record(updated),
                "events": events,
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/voc-crosstabs/{bridge_id}")
    async def delete_bridge(bridge_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_voc_crosstab_f67
                SET status = 'DELETED', deleted_at = ?, updated_at = ?, version = version + 1
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (now, now, bridge_id, principal.tenant_id),
            )
            if cur.rowcount == 0:
                return no_store_json(
                    404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID}
                )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, bridge_id)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "deleted": True,
                "id": bridge_id,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.get("/api/v2/rj_metabase/voc-crosstabs/{bridge_id}/stream")
    async def stream_bridge(bridge_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_voc_crosstab_f67
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (bridge_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, bridge_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
