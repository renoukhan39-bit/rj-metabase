"""Feature 01 (R37-F01) — Governed Semantic Metric Layer (4-layer production implementation)."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
    utc_now_iso,
    validate_dag_acyclic,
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

FEATURE_ID = "R37-F01"
EVENT_TYPE = "com.strataiq.r37.governed_semantic_metric_layer.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/governed-semantic-metric-layer"


class DagEdge(BaseModel):
    source: str = Field(..., min_length=1, max_length=64)
    target: str = Field(..., min_length=1, max_length=64)


class MetricCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    metric_key: str = Field(..., min_length=2, max_length=128)
    name: str = Field(..., min_length=2, max_length=160)
    source_table: str = Field(..., min_length=2, max_length=128)
    aggregation: Literal[
        "sum", "count", "count_distinct", "avg", "min", "max", "ratio", "expression"
    ] = "sum"
    ast: dict[str, Any] = Field(
        default_factory=lambda: {"op": "sum", "field": "amount"}
    )
    nodes: list[str] = Field(default_factory=list)
    edges: list[DagEdge] = Field(default_factory=list)
    stream: bool = False


class MetricUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    name: str | None = Field(default=None, min_length=2, max_length=160)
    aggregation: (
        Literal[
            "sum",
            "count",
            "count_distinct",
            "avg",
            "min",
            "max",
            "ratio",
            "expression",
        ]
        | None
    ) = None
    ast: dict[str, Any] | None = None
    nodes: list[str] | None = None
    edges: list[DagEdge] | None = None
    status: Literal["ACTIVE", "ARCHIVED"] | None = None


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "metric_key": row["metric_key"],
        "name": payload.get("name", row["metric_key"]),
        "status": row["status"],
        "payload": payload,
        "dag_nodes": json.loads(row["dag_nodes_json"]),
        "dag_edges": json.loads(row["dag_edges_json"]),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f01_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F01 Governed Semantic Metric Layer"])

    def _create(body: MetricCreateRequest, request: Request):
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        idem_key = extract_idempotency_key(request, body.idempotency_key)
        edges_pairs = [(e.source, e.target) for e in body.edges]
        try:
            dag_order = validate_dag_acyclic(body.nodes, edges_pairs)
        except ValueError as exc:
            return no_store_json(
                400,
                {
                    "error": "DAG_CYCLE_DETECTED",
                    "message": str(exc),
                },
            )

        payload_obj = {
            "metric_key": body.metric_key,
            "name": body.name,
            "source_table": body.source_table,
            "aggregation": body.aggregation,
            "ast": body.ast,
            "dag_order": dag_order,
        }
        payload_json = canonical_json(payload_obj)

        blocked = check_rate_and_degraded(
            ctx, principal, FEATURE_ID, idem_key, payload_obj
        )
        if blocked is not None:
            return blocked

        with ctx.db.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM rj_metabase_core_f01_state_f01 WHERE tenant_id = ? AND idempotency_key = ?",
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

            rec_id = f"r37f01-{uuid.uuid4().hex[:16]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem_key, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_core_f01_state_f01
                    (id, tenant_id, idempotency_key, metric_key, status, payload_json, dag_nodes_json, dag_edges_json, audit_checksum, schema_version, version, deleted_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem_key,
                    body.metric_key,
                    payload_json,
                    canonical_json(body.nodes),
                    canonical_json([e.model_dump() for e in body.edges]),
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            created_row = conn.execute(
                "SELECT * FROM rj_metabase_core_f01_state_f01 WHERE id = ?",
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
                ("submitted", {"metric_key": body.metric_key}),
                ("dag_validated", {"dag_order": dag_order}),
                ("published", {"status": "ACTIVE"}),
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
                "SELECT * FROM rj_metabase_core_f01_state_f01 WHERE tenant_id = ? AND deleted_at IS NULL ORDER BY created_at DESC",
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
                "SELECT * FROM rj_metabase_core_f01_state_f01 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
        if not row:
            return no_store_json(404, {"error": "METRIC_NOT_FOUND", "id": record_id})
        return no_store_json(200, _row_to_record(row))

    def _update(record_id: str, body: MetricUpdateRequest, request: Request):
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM rj_metabase_core_f01_state_f01 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
            if not row:
                return no_store_json(
                    404, {"error": "METRIC_NOT_FOUND", "id": record_id}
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
            nodes = (
                body.nodes
                if body.nodes is not None
                else json.loads(row["dag_nodes_json"])
            )
            edges_raw = (
                [e.model_dump() for e in body.edges]
                if body.edges is not None
                else json.loads(row["dag_edges_json"])
            )
            try:
                dag_order = validate_dag_acyclic(
                    nodes, [(e["source"], e["target"]) for e in edges_raw]
                )
            except ValueError as exc:
                return no_store_json(
                    400, {"error": "DAG_CYCLE_DETECTED", "message": str(exc)}
                )
            if body.name is not None:
                payload["name"] = body.name
            if body.aggregation is not None:
                payload["aggregation"] = body.aggregation
            if body.ast is not None:
                payload["ast"] = body.ast
            payload["dag_order"] = dag_order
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
                UPDATE rj_metabase_core_f01_state_f01
                SET status = ?, payload_json = ?, dag_nodes_json = ?, dag_edges_json = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    payload_json,
                    canonical_json(nodes),
                    canonical_json(edges_raw),
                    new_checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_core_f01_state_f01 WHERE id = ?",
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
                UPDATE rj_metabase_core_f01_state_f01
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (now, now, record_id, principal.tenant_id),
            )
            if cur.rowcount == 0:
                return no_store_json(
                    404, {"error": "METRIC_NOT_FOUND", "id": record_id}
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
                "SELECT id FROM rj_metabase_core_f01_state_f01 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
        if not row:
            return no_store_json(404, {"error": "METRIC_NOT_FOUND", "id": record_id})
        return sse_stream_response(
            EVENT_TYPE,
            load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id),
        )

    for prefix in (
        "/api/v2/rj_metabase/metrics",
        "/api/v2/rj_metabase/governed-semantic-metric-layer",
    ):
        router.add_api_route(prefix, _create, methods=["POST"])
        router.add_api_route(prefix, _list, methods=["GET"])
        router.add_api_route(f"{prefix}/stream/{{record_id}}", _stream, methods=["GET"])
        router.add_api_route(f"{prefix}/{{record_id}}", _get, methods=["GET"])
        router.add_api_route(f"{prefix}/{{record_id}}", _update, methods=["PATCH"])
        router.add_api_route(f"{prefix}/{{record_id}}", _delete, methods=["DELETE"])

    return router
