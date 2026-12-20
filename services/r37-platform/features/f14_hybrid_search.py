"""Feature 14 (R37-F14) — R24 Hybrid Lexical-Vector Search Adapter (4-layer production implementation)."""

from __future__ import annotations

import json
import math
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

FEATURE_ID = "R37-F14"
EVENT_TYPE = "com.strataiq.r37.r24_hybrid_lexical_vector_search_adapter.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/r24-hybrid-lexical-vector-search-adapter"

_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def _quantize_int8(vec: list[float]) -> list[int]:
    """Symmetric scalar int8 quantization for ANN vector storage."""
    if not vec:
        return []
    max_abs = max(abs(v) for v in vec) or 1.0
    return [max(-127, min(127, round((v / max_abs) * 127.0))) for v in vec]


def _cosine_similarity(a: list[float | int], b: list[float | int]) -> float:
    dot = sum(float(x) * float(y) for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(float(x) * float(x) for x in a))
    nb = math.sqrt(sum(float(y) * float(y) for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _hybrid_rrf_search(
    documents: list[dict[str, Any]],
    query_text: str,
    query_vector: list[float],
    rrf_k: int,
    top_k: int,
) -> list[dict[str, Any]]:
    """Compute BM25 lexical ranking + quantized int8 ANN cosine ranking fused via Reciprocal Rank Fusion."""
    n_docs = len(documents)
    if n_docs == 0:
        return []

    query_terms = _tokenize(query_text)
    doc_tokens = [
        _tokenize(f"{d.get('title', '')} {d.get('content', '')}") for d in documents
    ]
    avgdl = sum(len(toks) for toks in doc_tokens) / float(n_docs) if n_docs else 1.0
    if avgdl == 0.0:
        avgdl = 1.0

    # Document frequency per query term
    df: dict[str, int] = {}
    for term in set(query_terms):
        df[term] = sum(1 for toks in doc_tokens if term in toks)

    k1 = 1.5
    b = 0.75
    bm25_scores: dict[str, float] = {}
    for doc, toks in zip(documents, doc_tokens, strict=True):
        dl = len(toks)
        tf_map: dict[str, int] = {}
        for t in toks:
            tf_map[t] = tf_map.get(t, 0) + 1
        score = 0.0
        for term in query_terms:
            tf = tf_map.get(term, 0)
            if tf == 0:
                continue
            idf = math.log(1.0 + (n_docs - df[term] + 0.5) / (df[term] + 0.5))
            denom = tf + k1 * (1.0 - b + b * (dl / avgdl))
            score += idf * ((tf * (k1 + 1.0)) / denom)
        bm25_scores[doc["doc_id"]] = round(score, 6)

    q_vec_q8 = _quantize_int8(query_vector)
    vec_scores: dict[str, float] = {}
    for doc in documents:
        d_q8 = doc.get("vector_q8") or _quantize_int8(doc["embedding"])
        vec_scores[doc["doc_id"]] = round(_cosine_similarity(q_vec_q8, d_q8), 6)

    bm25_ranked = sorted(
        documents, key=lambda d: (-bm25_scores[d["doc_id"]], d["doc_id"])
    )
    vec_ranked = sorted(
        documents, key=lambda d: (-vec_scores[d["doc_id"]], d["doc_id"])
    )

    bm25_rank = {d["doc_id"]: idx + 1 for idx, d in enumerate(bm25_ranked)}
    vec_rank = {d["doc_id"]: idx + 1 for idx, d in enumerate(vec_ranked)}

    fused: list[dict[str, Any]] = []
    for doc in documents:
        did = doc["doc_id"]
        rrf = (1.0 / (rrf_k + bm25_rank[did])) + (1.0 / (rrf_k + vec_rank[did]))
        fused.append(
            {
                "doc_id": did,
                "title": doc.get("title", ""),
                "bm25_score": bm25_scores[did],
                "bm25_rank": bm25_rank[did],
                "vector_score": vec_scores[did],
                "vector_rank": vec_rank[did],
                "rrf_score": round(rrf, 6),
            }
        )
    fused.sort(key=lambda item: (-item["rrf_score"], item["doc_id"]))
    return fused[:top_k]


class SearchDocumentInput(BaseModel):
    doc_id: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=200)
    content: str = Field(..., min_length=1, max_length=8000)
    embedding: list[float] = Field(..., min_length=2, max_length=1536)


class HybridIndexCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    index_name: str = Field(..., min_length=2, max_length=128)
    rrf_k: int = Field(default=60, ge=1, le=500)
    documents: list[SearchDocumentInput] = Field(..., min_length=1, max_length=500)
    stream: bool = False


class HybridIndexUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    rrf_k: int | None = Field(default=None, ge=1, le=500)
    status: Literal["ACTIVE", "PAUSED"] | None = None


class HybridSearchQueryRequest(BaseModel):
    query_text: str = Field(..., min_length=1, max_length=512)
    query_vector: list[float] = Field(..., min_length=2, max_length=1536)
    top_k: int = Field(default=5, ge=1, le=50)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "index_name": row["index_name"],
        "doc_count": int(row["doc_count"]),
        "rrf_k": int(row["rrf_k"]),
        "vector_dims": int(row["vector_dims"]),
        "checkpoint_sha256": row["checkpoint_sha256"],
        "doc_ids": [d["doc_id"] for d in payload.get("documents", [])],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f14_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F14 Hybrid Lexical-Vector Search"])

    async def _create_index(request: Request, body: HybridIndexCreateRequest) -> Any:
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

        dims = len(body.documents[0].embedding)
        for doc in body.documents:
            if len(doc.embedding) != dims:
                return no_store_json(
                    422,
                    {
                        "error": "VECTOR_DIMENSION_MISMATCH",
                        "expected_dims": dims,
                        "doc_id": doc.doc_id,
                        "actual_dims": len(doc.embedding),
                    },
                )

        indexed_docs = [
            {
                "doc_id": d.doc_id,
                "title": d.title,
                "content": d.content,
                "embedding": d.embedding,
                "vector_q8": _quantize_int8(d.embedding),
            }
            for d in body.documents
        ]
        checkpoint_sha256 = sha256_hex(
            canonical_json(
                {
                    "index_name": body.index_name,
                    "rrf_k": body.rrf_k,
                    "documents": indexed_docs,
                }
            )
        )
        payload = {
            "index_name": body.index_name,
            "rrf_k": body.rrf_k,
            "vector_dims": dims,
            "documents": indexed_docs,
        }
        payload_json = canonical_json(payload)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_search_sync_checkpoints_f14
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

            rec_id = f"f14-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_search_sync_checkpoints_f14 (
                    id, tenant_id, idempotency_key, status,
                    index_name, doc_count, rrf_k, vector_dims, checkpoint_sha256,
                    payload_json, audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.index_name,
                    len(indexed_docs),
                    body.rrf_k,
                    dims,
                    checkpoint_sha256,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_search_sync_checkpoints_f14 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            len(indexed_docs),
            "hybrid_search.sync",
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
                ("bm25.indexed", {"doc_count": len(indexed_docs)}),
                (
                    "ann_q8.quantized",
                    {"vector_dims": dims, "checkpoint_sha256": checkpoint_sha256},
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

    async def _list_indexes(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_search_sync_checkpoints_f14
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

    @router.post("/api/v2/rj_metabase/hybrid-search")
    async def create_index(request: Request, body: HybridIndexCreateRequest) -> Any:
        return await _create_index(request, body)

    @router.post("/api/v2/rj_metabase/r24-hybrid-lexical-vector-search-adapter")
    async def create_index_alias(
        request: Request, body: HybridIndexCreateRequest
    ) -> Any:
        return await _create_index(request, body)

    @router.get("/api/v2/rj_metabase/hybrid-search")
    async def list_indexes(request: Request) -> Any:
        return await _list_indexes(request)

    @router.get("/api/v2/rj_metabase/r24-hybrid-lexical-vector-search-adapter")
    async def list_indexes_alias(request: Request) -> Any:
        return await _list_indexes(request)

    @router.get("/api/v2/rj_metabase/hybrid-search/{record_id}")
    async def get_index(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_search_sync_checkpoints_f14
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

    @router.patch("/api/v2/rj_metabase/hybrid-search/{record_id}")
    async def update_index(
        record_id: str, request: Request, body: HybridIndexUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_search_sync_checkpoints_f14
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
            new_rrf_k = body.rrf_k if body.rrf_k is not None else int(row["rrf_k"])
            payload["rrf_k"] = new_rrf_k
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
                UPDATE rj_metabase_search_sync_checkpoints_f14
                SET status = ?, rrf_k = ?, payload_json = ?,
                    audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_rrf_k,
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_search_sync_checkpoints_f14 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/hybrid-search/{record_id}/query")
    async def query_index(
        record_id: str, request: Request, body: HybridSearchQueryRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_search_sync_checkpoints_f14
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        expected_dims = int(row["vector_dims"])
        if len(body.query_vector) != expected_dims:
            return no_store_json(
                422,
                {
                    "error": "QUERY_VECTOR_DIMENSION_MISMATCH",
                    "expected_dims": expected_dims,
                    "actual_dims": len(body.query_vector),
                },
            )
        payload = json.loads(row["payload_json"])
        hits = _hybrid_rrf_search(
            documents=payload.get("documents", []),
            query_text=body.query_text,
            query_vector=body.query_vector,
            rrf_k=int(row["rrf_k"]),
            top_k=body.top_k,
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "index_name": row["index_name"],
                "rrf_k": int(row["rrf_k"]),
                "hits": hits,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.delete("/api/v2/rj_metabase/hybrid-search/{record_id}")
    async def delete_index(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_search_sync_checkpoints_f14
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

    @router.get("/api/v2/rj_metabase/hybrid-search/{record_id}/stream")
    async def stream_index(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_search_sync_checkpoints_f14
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
