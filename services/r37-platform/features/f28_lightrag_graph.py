"""Feature 28 (R37-F28) — R42 LightRAG Multi-Hop Context Enrichment (4-layer production implementation)."""

from __future__ import annotations

import json
import time
import uuid
from collections import deque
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

FEATURE_ID = "R37-F28"
EVENT_TYPE = "com.strataiq.r37.r42_lightrag_multi_hop_context_enrichment.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/r42-lightrag-multi-hop-context-enrichment"


class GraphEdgeInput(BaseModel):
    source: str = Field(..., min_length=1, max_length=128)
    relation: str = Field(..., min_length=1, max_length=64)
    target: str = Field(..., min_length=1, max_length=128)


class LightRagCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    graph_namespace: str = Field(..., min_length=2, max_length=128)
    edges: list[GraphEdgeInput] = Field(..., min_length=1, max_length=500)
    stream: bool = False


class LightRagUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "ARCHIVED"] | None = None


class MultiHopQueryRequest(BaseModel):
    seed_entity: str = Field(..., min_length=1, max_length=128)
    max_hops: int = Field(default=2, ge=1, le=3)


def _bfs_hops(
    edges: list[dict[str, str]], seed: str, max_hops: int
) -> list[dict[str, Any]]:
    adj: dict[str, list[tuple[str, str]]] = {}
    for e in edges:
        adj.setdefault(e["source"], []).append((e["target"], e["relation"]))
    visited = {seed}
    queue: deque[tuple[str, int]] = deque([(seed, 0)])
    results: list[dict[str, Any]] = []
    while queue:
        node, depth = queue.popleft()
        if depth >= max_hops:
            continue
        for nxt, rel in adj.get(node, []):
            results.append(
                {"hop": depth + 1, "source": node, "relation": rel, "target": nxt}
            )
            if nxt not in visited:
                visited.add(nxt)
                queue.append((nxt, depth + 1))
    return results


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "graph_namespace": row["graph_namespace"],
        "entity_count": int(row["entity_count"]),
        "edge_count": int(row["edge_count"]),
        "graph_sha256": row["graph_sha256"],
        "edges": payload.get("edges", []),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f28_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F28 LightRAG Multi-Hop Graph"])

    async def _create_graph(request: Request, body: LightRagCreateRequest) -> Any:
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

        edge_dicts = [e.model_dump() for e in body.edges]
        entities = set()
        for e in edge_dicts:
            entities.add(e["source"])
            entities.add(e["target"])
        payload = {"graph_namespace": body.graph_namespace, "edges": edge_dicts}
        payload_json = canonical_json(payload)
        graph_sha = sha256_hex(payload_json)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_graph_sync_entities_f28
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

            rec_id = f"f28-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_graph_sync_entities_f28 (
                    id, tenant_id, idempotency_key, status,
                    graph_namespace, entity_count, edge_count, graph_sha256,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.graph_namespace,
                    len(entities),
                    len(edge_dicts),
                    graph_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_graph_sync_entities_f28 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            len(edge_dicts),
            "lightrag.sync_graph",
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
                    "graph.indexed",
                    {"entities": len(entities), "edges": len(edge_dicts)},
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

    async def _list_graphs(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_graph_sync_entities_f28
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

    @router.post("/api/v2/rj_metabase/lightrag-graph")
    async def create_graph(request: Request, body: LightRagCreateRequest) -> Any:
        return await _create_graph(request, body)

    @router.post("/api/v2/rj_metabase/r42-lightrag-multi-hop-context-enrichment")
    async def create_graph_alias(request: Request, body: LightRagCreateRequest) -> Any:
        return await _create_graph(request, body)

    @router.get("/api/v2/rj_metabase/lightrag-graph")
    async def list_graphs(request: Request) -> Any:
        return await _list_graphs(request)

    @router.get("/api/v2/rj_metabase/r42-lightrag-multi-hop-context-enrichment")
    async def list_graphs_alias(request: Request) -> Any:
        return await _list_graphs(request)

    @router.get("/api/v2/rj_metabase/lightrag-graph/{record_id}")
    async def get_graph(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_graph_sync_entities_f28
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

    @router.patch("/api/v2/rj_metabase/lightrag-graph/{record_id}")
    async def update_graph(
        record_id: str, request: Request, body: LightRagUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_graph_sync_entities_f28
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
                UPDATE rj_metabase_graph_sync_entities_f28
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
                "SELECT * FROM rj_metabase_graph_sync_entities_f28 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/lightrag-graph/{record_id}/query-hops")
    async def query_hops(
        record_id: str, request: Request, body: MultiHopQueryRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_graph_sync_entities_f28
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        edges = json.loads(row["payload_json"]).get("edges", [])
        hops = _bfs_hops(edges, body.seed_entity, body.max_hops)
        elapsed = measure_ms(t0)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "seed_entity": body.seed_entity,
                "hops": hops,
                "sla_met": elapsed < 200.0,
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/lightrag-graph/{record_id}")
    async def delete_graph(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_graph_sync_entities_f28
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

    @router.get("/api/v2/rj_metabase/lightrag-graph/{record_id}/stream")
    async def stream_graph(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_graph_sync_entities_f28
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
