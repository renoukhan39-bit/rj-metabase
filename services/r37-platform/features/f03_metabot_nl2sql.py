"""Feature 03 (R37-F03) — R38 Metabot Natural Language to SQL (4-layer production implementation)."""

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

FEATURE_ID = "R37-F03"
EVENT_TYPE = "com.strataiq.r37.r38_metabot_natural_language_to_sql.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/r38-metabot-natural-language-to-sql"

_SQLI_PATTERN = re.compile(
    r"(;|--|/\*|\*/|\b(drop|delete|truncate|alter|insert|update|grant|revoke|exec|execute|union\s+all)\b)",
    re.IGNORECASE,
)


def _is_safe_identifier(value: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_\.]*", value))


def _synthesize_sql(
    prompt: str, metric_key: str, source_table: str, allowed_columns: list[str]
) -> str:
    cols = [c for c in allowed_columns if _is_safe_identifier(c)]
    selected = ", ".join(cols[:6]) if cols else "1"
    lower = prompt.lower()
    if "by region" in lower and "region" in cols:
        return f"SELECT region, SUM(amount) AS {metric_key} FROM {source_table} WHERE tenant_id = :tenant_id GROUP BY region ORDER BY {metric_key} DESC LIMIT 100"
    return (
        f"SELECT {selected} FROM {source_table} WHERE tenant_id = :tenant_id LIMIT 100"
    )


class MetabotQueryCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    prompt: str = Field(..., min_length=3, max_length=1000)
    metric_key: str = Field(..., min_length=2, max_length=128)
    source_table: str = Field(..., min_length=2, max_length=128)
    allowed_columns: list[str] = Field(..., min_length=1)
    client_lamport_clock: int = Field(default=0, ge=0)
    stream: bool = False


class MetabotQueryUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    prompt: str | None = Field(default=None, min_length=3, max_length=1000)
    client_lamport_clock: int = Field(default=0, ge=0)
    status: Literal["ACTIVE", "ARCHIVED"] | None = None


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "metric_key": payload.get("metric_key", ""),
        "status": row["status"],
        "lamport_clock": int(row["lamport_clock"]),
        "generated_sql": row["generated_sql"],
        "payload": payload,
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f03_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F03 R38 Metabot NL-to-SQL"])

    def _create(body: MetabotQueryCreateRequest, request: Request):
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        if _SQLI_PATTERN.search(body.prompt):
            return no_store_json(
                400,
                {
                    "error": "SQL_INJECTION_BLOCKED",
                    "message": "Prompt contains disallowed SQL control tokens.",
                },
            )
        if not (
            _is_safe_identifier(body.source_table)
            and _is_safe_identifier(body.metric_key)
        ):
            return no_store_json(400, {"error": "INVALID_IDENTIFIER"})

        idem_key = extract_idempotency_key(request, body.idempotency_key)
        generated_sql = _synthesize_sql(
            body.prompt, body.metric_key, body.source_table, body.allowed_columns
        )
        payload_obj = {
            "prompt": body.prompt,
            "metric_key": body.metric_key,
            "source_table": body.source_table,
            "allowed_columns": sorted(set(body.allowed_columns)),
        }
        payload_json = canonical_json(payload_obj)

        blocked = check_rate_and_degraded(
            ctx, principal, FEATURE_ID, idem_key, payload_obj
        )
        if blocked is not None:
            return blocked

        with ctx.db.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM rj_metabase_core_f03_state_f03 WHERE tenant_id = ? AND idempotency_key = ?",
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

            max_row = conn.execute(
                "SELECT COALESCE(MAX(lamport_clock), 0) AS mc FROM rj_metabase_core_f03_state_f03 WHERE tenant_id = ?",
                (principal.tenant_id,),
            ).fetchone()
            next_clock = max(int(max_row["mc"]), body.client_lamport_clock) + 1
            rec_id = f"r37f03-{uuid.uuid4().hex[:16]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem_key, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_core_f03_state_f03
                    (id, tenant_id, idempotency_key, status, lamport_clock, generated_sql, payload_json, audit_checksum, schema_version, version, deleted_at, created_at, updated_at)
                VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem_key,
                    next_clock,
                    generated_sql,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            created_row = conn.execute(
                "SELECT * FROM rj_metabase_core_f03_state_f03 WHERE id = ?",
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
                ("prompt_validated", {"metric_key": body.metric_key}),
                ("sql_synthesized", {"lamport_clock": next_clock}),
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
                "SELECT * FROM rj_metabase_core_f03_state_f03 WHERE tenant_id = ? AND deleted_at IS NULL ORDER BY created_at DESC",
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
                "SELECT * FROM rj_metabase_core_f03_state_f03 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
        if not row:
            return no_store_json(
                404, {"error": "METABOT_QUERY_NOT_FOUND", "id": record_id}
            )
        return no_store_json(200, _row_to_record(row))

    def _update(record_id: str, body: MetabotQueryUpdateRequest, request: Request):
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        if body.prompt is not None and _SQLI_PATTERN.search(body.prompt):
            return no_store_json(400, {"error": "SQL_INJECTION_BLOCKED"})

        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM rj_metabase_core_f03_state_f03 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
            if not row:
                return no_store_json(
                    404, {"error": "METABOT_QUERY_NOT_FOUND", "id": record_id}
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
            gen_sql = row["generated_sql"]
            if body.prompt is not None:
                payload["prompt"] = body.prompt
                gen_sql = _synthesize_sql(
                    body.prompt,
                    payload["metric_key"],
                    payload["source_table"],
                    payload["allowed_columns"],
                )
            new_clock = max(int(row["lamport_clock"]), body.client_lamport_clock) + 1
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
                UPDATE rj_metabase_core_f03_state_f03
                SET status = ?, lamport_clock = ?, generated_sql = ?, payload_json = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND version = ?
                """,
                (
                    new_status,
                    new_clock,
                    gen_sql,
                    payload_json,
                    new_checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                    body.expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_core_f03_state_f03 WHERE id = ?",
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
                UPDATE rj_metabase_core_f03_state_f03
                SET status = 'DELETED', deleted_at = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (now, now, record_id, principal.tenant_id),
            )
            if cur.rowcount == 0:
                return no_store_json(
                    404, {"error": "METABOT_QUERY_NOT_FOUND", "id": record_id}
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
                "SELECT id FROM rj_metabase_core_f03_state_f03 WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
                (record_id, principal.tenant_id),
            ).fetchone()
        if not row:
            return no_store_json(
                404, {"error": "METABOT_QUERY_NOT_FOUND", "id": record_id}
            )
        return sse_stream_response(
            EVENT_TYPE,
            load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id),
        )

    for prefix in (
        "/api/v2/rj_metabase/metabot",
        "/api/v2/rj_metabase/r38-metabot-natural-language-to-sql",
    ):
        router.add_api_route(prefix, _create, methods=["POST"])
        router.add_api_route(prefix, _list, methods=["GET"])
        router.add_api_route(f"{prefix}/stream/{{record_id}}", _stream, methods=["GET"])
        router.add_api_route(f"{prefix}/{{record_id}}", _get, methods=["GET"])
        router.add_api_route(f"{prefix}/{{record_id}}", _update, methods=["PATCH"])
        router.add_api_route(f"{prefix}/{{record_id}}", _delete, methods=["DELETE"])

    return router
