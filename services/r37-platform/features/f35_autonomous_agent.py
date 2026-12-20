"""Feature 35 (R37-F35) — Self-Optimizing Autonomous Domain Agent v2 (4-layer production implementation)."""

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
from pydantic import BaseModel, Field, model_validator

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

FEATURE_ID = "R37-F35"
EVENT_TYPE = "com.strataiq.r37.self_optimizing_autonomous_domain_agent_v2.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/self-optimizing-autonomous-domain-agent-v2"


class PlanStepInput(BaseModel):
    step_id: str = Field(..., min_length=1, max_length=64)
    action: str = Field(..., min_length=2, max_length=128)
    depends_on: list[str] = Field(default_factory=list, max_length=20)


def _kahn_toposort(steps: list[PlanStepInput]) -> list[str]:
    node_ids = [s.step_id for s in steps]
    if len(set(node_ids)) != len(node_ids):
        raise ValueError("duplicate step_id in plan_dag")
    node_set = set(node_ids)
    in_degree: dict[str, int] = {nid: 0 for nid in node_ids}
    adj: dict[str, list[str]] = {nid: [] for nid in node_ids}
    for s in steps:
        for dep in s.depends_on:
            if dep not in node_set:
                raise ValueError(f"unknown dependency step_id: {dep}")
            adj[dep].append(s.step_id)
            in_degree[s.step_id] += 1
    queue: deque[str] = deque(sorted(n for n, d in in_degree.items() if d == 0))
    order: list[str] = []
    while queue:
        cur = queue.popleft()
        order.append(cur)
        for nxt in sorted(adj[cur]):
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)
    if len(order) != len(node_ids):
        raise ValueError("plan_dag contains a cycle")
    return order


class AutonomousAgentCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    goal_prompt: str = Field(..., min_length=4, max_length=1000)
    max_steps: int = Field(default=5, ge=1, le=20)
    token_budget: int = Field(default=8000, ge=100, le=200000)
    plan_dag: list[PlanStepInput] = Field(..., min_length=1, max_length=20)
    stream: bool = False

    @model_validator(mode="after")
    def _validate_dag(self) -> AutonomousAgentCreateRequest:
        if len(self.plan_dag) > self.max_steps:
            raise ValueError("plan_dag step count exceeds max_steps bound")
        _kahn_toposort(self.plan_dag)
        return self


class AutonomousAgentUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "COMPLETED", "HALTED"] | None = None


class ExecuteStepRequest(BaseModel):
    expected_version: int = Field(..., ge=1)


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "goal_prompt": row["goal_prompt"],
        "max_steps": int(row["max_steps"]),
        "completed_steps": int(row["completed_steps"]),
        "token_budget": int(row["token_budget"]),
        "execution_order": payload.get("execution_order", []),
        "plan_sha256": row["plan_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f35_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F35 Autonomous Domain Agent v2"])

    async def _create_agent_run(
        request: Request, body: AutonomousAgentCreateRequest
    ) -> Any:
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

        exec_order = _kahn_toposort(body.plan_dag)
        payload = {
            "goal_prompt": body.goal_prompt,
            "max_steps": body.max_steps,
            "token_budget": body.token_budget,
            "plan_dag": [s.model_dump() for s in body.plan_dag],
            "execution_order": exec_order,
        }
        payload_json = canonical_json(payload)
        plan_sha = sha256_hex(payload_json)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_autonomous_agent_runs_f35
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

            rec_id = f"f35-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_autonomous_agent_runs_f35 (
                    id, tenant_id, idempotency_key, status,
                    goal_prompt, max_steps, completed_steps, token_budget,
                    plan_sha256, payload_json, audit_checksum,
                    schema_version, version, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, 0, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.goal_prompt,
                    body.max_steps,
                    body.token_budget,
                    plan_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_autonomous_agent_runs_f35 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            len(exec_order),
            "agent.plan_spinup",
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
                    "dag.validated",
                    {"steps": len(exec_order), "spinup_sla_met": elapsed < 1500.0},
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

    async def _list_agent_runs(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_autonomous_agent_runs_f35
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

    @router.post("/api/v2/rj_metabase/autonomous-agents")
    async def create_agent_run(
        request: Request, body: AutonomousAgentCreateRequest
    ) -> Any:
        return await _create_agent_run(request, body)

    @router.post("/api/v2/rj_metabase/self-optimizing-autonomous-domain-agent-v2")
    async def create_agent_run_alias(
        request: Request, body: AutonomousAgentCreateRequest
    ) -> Any:
        return await _create_agent_run(request, body)

    @router.get("/api/v2/rj_metabase/autonomous-agents")
    async def list_agent_runs(request: Request) -> Any:
        return await _list_agent_runs(request)

    @router.get("/api/v2/rj_metabase/self-optimizing-autonomous-domain-agent-v2")
    async def list_agent_runs_alias(request: Request) -> Any:
        return await _list_agent_runs(request)

    @router.get("/api/v2/rj_metabase/autonomous-agents/{record_id}")
    async def get_agent_run(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_autonomous_agent_runs_f35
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

    @router.patch("/api/v2/rj_metabase/autonomous-agents/{record_id}")
    async def update_agent_run(
        record_id: str, request: Request, body: AutonomousAgentUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_autonomous_agent_runs_f35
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
                UPDATE rj_metabase_autonomous_agent_runs_f35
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
                "SELECT * FROM rj_metabase_autonomous_agent_runs_f35 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/autonomous-agents/{record_id}/execute-step")
    async def execute_step(
        record_id: str, request: Request, body: ExecuteStepRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_autonomous_agent_runs_f35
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
            order = payload.get("execution_order", [])
            done = int(row["completed_steps"])
            if done >= len(order):
                return no_store_json(
                    409, {"error": "PLAN_ALREADY_COMPLETED", "feature_id": FEATURE_ID}
                )
            executed_step = order[done]
            new_done = done + 1
            new_status = "COMPLETED" if new_done >= len(order) else row["status"]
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
                UPDATE rj_metabase_autonomous_agent_runs_f35
                SET status = ?, completed_steps = ?, audit_checksum = ?,
                    version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_done,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_autonomous_agent_runs_f35 WHERE id = ?",
                (record_id,),
            ).fetchone()
        elapsed = measure_ms(t0)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "executed_step": executed_step,
                "spinup_sla_met": elapsed < 1500.0,
                "latency_ms": elapsed,
                "record": _row_to_record(updated),
            },
        )

    @router.delete("/api/v2/rj_metabase/autonomous-agents/{record_id}")
    async def delete_agent_run(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_autonomous_agent_runs_f35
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

    @router.get("/api/v2/rj_metabase/autonomous-agents/{record_id}/stream")
    async def stream_agent_run(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_autonomous_agent_runs_f35
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
