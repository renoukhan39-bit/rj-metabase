"""Feature 54 (R37-F54) — Cross-DB Natural-Language Data Lineage (4-layer production implementation)."""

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

FEATURE_ID = "R37-F54"
EVENT_TYPE = "com.strataiq.r37.cross_db_natural_language_data_lineage.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/cross-db-natural-language-data-lineage"


def _kahn_topological_sort(
    node_ids: list[str], edges: list[dict[str, Any]]
) -> list[str] | None:
    indegree: dict[str, int] = {n: 0 for n in node_ids}
    adj: dict[str, list[str]] = {n: [] for n in node_ids}
    for edge in edges:
        src = edge["source"]
        dst = edge["target"]
        if src not in indegree or dst not in indegree:
            return None
        adj[src].append(dst)
        indegree[dst] += 1
    queue: deque[str] = deque(sorted(n for n, deg in indegree.items() if deg == 0))
    order: list[str] = []
    while queue:
        cur = queue.popleft()
        order.append(cur)
        for nxt in sorted(adj[cur]):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    if len(order) != len(node_ids):
        return None
    return order


class LineageNode(BaseModel):
    node_id: str = Field(..., min_length=2, max_length=96)
    kind: Literal["table", "model", "dashboard", "metric"] = "table"


class LineageEdge(BaseModel):
    source: str = Field(..., min_length=2, max_length=96)
    target: str = Field(..., min_length=2, max_length=96)
    columns: list[str] = Field(default_factory=list, max_length=64)


class DataLineageCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    lineage_slug: str = Field(..., min_length=3, max_length=96)
    nodes: list[LineageNode] = Field(..., min_length=2, max_length=128)
    edges: list[LineageEdge] = Field(..., min_length=1, max_length=256)
    stream: bool = False


class DataLineageUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "ARCHIVED"] | None = None


class BlastRadiusRequest(BaseModel):
    source_node: str = Field(..., min_length=2, max_length=96)
    column_name: str | None = Field(default=None, min_length=1, max_length=96)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "lineage_slug": row["lineage_slug"],
        "node_count": int(row["node_count"]),
        "edge_count": int(row["edge_count"]),
        "topological_order": payload.get("topological_order", []),
        "metadata_only": True,
        "lineage_sha256": row["lineage_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f54_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F54 Cross-DB Natural-Language Data Lineage"])

    async def _create_lineage(request: Request, body: DataLineageCreateRequest) -> Any:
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

        nodes = [n.model_dump() for n in body.nodes]
        edges = [e.model_dump() for e in body.edges]
        node_ids = sorted({n["node_id"] for n in nodes})
        topo = _kahn_topological_sort(node_ids, edges)
        if topo is None:
            return no_store_json(
                422,
                {
                    "error": "LINEAGE_CYCLE_OR_INVALID_NODE",
                    "feature_id": FEATURE_ID,
                },
            )

        payload = {
            "lineage_slug": body.lineage_slug,
            "nodes": nodes,
            "edges": edges,
            "topological_order": topo,
            "metadata_only": True,
        }
        payload_json = canonical_json(payload)
        lineage_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_data_lineage_f54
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

            rec_id = f"f54-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_data_lineage_f54 (
                    id, tenant_id, idempotency_key, status,
                    lineage_slug, node_count, edge_count, lineage_sha256,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.lineage_slug,
                    len(node_ids),
                    len(edges),
                    lineage_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_data_lineage_f54 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            len(edges),
            "lineage.index_dag",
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
                    "lineage.indexed",
                    {
                        "node_count": len(node_ids),
                        "edge_count": len(edges),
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
                "metadata_only": True,
                "record": _row_to_record(row),
                "events": events,
            },
        )

    async def _list_lineages(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_data_lineage_f54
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

    @router.post("/api/v2/rj_metabase/data-lineage")
    async def create_lineage(request: Request, body: DataLineageCreateRequest) -> Any:
        return await _create_lineage(request, body)

    @router.post("/api/v2/rj_metabase/cross-db-natural-language-data-lineage")
    async def create_lineage_alias(
        request: Request, body: DataLineageCreateRequest
    ) -> Any:
        return await _create_lineage(request, body)

    @router.get("/api/v2/rj_metabase/data-lineage")
    async def list_lineages(request: Request) -> Any:
        return await _list_lineages(request)

    @router.get("/api/v2/rj_metabase/cross-db-natural-language-data-lineage")
    async def list_lineages_alias(request: Request) -> Any:
        return await _list_lineages(request)

    @router.get("/api/v2/rj_metabase/data-lineage/{record_id}")
    async def get_lineage(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_data_lineage_f54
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

    @router.patch("/api/v2/rj_metabase/data-lineage/{record_id}")
    async def update_lineage(
        record_id: str, request: Request, body: DataLineageUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_data_lineage_f54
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
                UPDATE rj_metabase_data_lineage_f54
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
                "SELECT * FROM rj_metabase_data_lineage_f54 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/data-lineage/{record_id}/blast-radius")
    async def blast_radius(
        record_id: str, request: Request, body: BlastRadiusRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_data_lineage_f54
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        payload = json.loads(row["payload_json"])
        node_kinds = {n["node_id"]: n["kind"] for n in payload.get("nodes", [])}
        edges = payload.get("edges", [])
        visited: set[str] = set()
        queue: deque[tuple[str, int]] = deque([(body.source_node, 0)])
        max_depth = 0
        while queue:
            cur, depth = queue.popleft()
            for edge in edges:
                if edge["source"] != cur:
                    continue
                if (
                    body.column_name
                    and edge.get("columns")
                    and body.column_name not in edge["columns"]
                ):
                    continue
                dst = edge["target"]
                if dst not in visited:
                    visited.add(dst)
                    max_depth = max(max_depth, depth + 1)
                    queue.append((dst, depth + 1))
        impacted = sorted(visited)
        dashboards = [n for n in impacted if node_kinds.get(n) == "dashboard"]
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "source_node": body.source_node,
                "column_name": body.column_name,
                "impacted_nodes": impacted,
                "impacted_dashboards": dashboards,
                "depth": max_depth,
                "metadata_only": True,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.delete("/api/v2/rj_metabase/data-lineage/{record_id}")
    async def delete_lineage(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_data_lineage_f54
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

    @router.get("/api/v2/rj_metabase/data-lineage/{record_id}/stream")
    async def stream_lineage(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_data_lineage_f54
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
