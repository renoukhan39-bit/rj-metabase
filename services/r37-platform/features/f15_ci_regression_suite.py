"""Feature 15 (R37-F15) — Automated Contract, Load & Regression CI Suite (4-layer production implementation)."""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
    get_validated_signing_secret,
    sign_ed25519_hex,
    utc_now_iso,
    verify_ed25519_hex,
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

FEATURE_ID = "R37-F15"
EVENT_TYPE = "com.strataiq.r37.automated_contract_load_regression_ci_suite.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/automated-contract-load-regression-ci-suite"

_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")


class CiSnapshotCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    suite_name: str = Field(..., min_length=2, max_length=128)
    git_sha: str = Field(..., min_length=7, max_length=40)
    passed_tests: int = Field(..., ge=0)
    failed_tests: int = Field(default=0, ge=0)
    skipped_tests: int = Field(default=0, ge=0)
    p95_latency_ms: float = Field(..., ge=0.0, le=600000.0)
    max_p95_latency_ms: float = Field(default=500.0, gt=0.0)
    pipeline_duration_seconds: float = Field(..., ge=0.0, le=7200.0)
    max_pipeline_seconds: float = Field(default=480.0, gt=0.0)
    contract_checks_passed: bool = True
    hermetic_fixtures: list[str] = Field(default_factory=lambda: ["sqlite-ephemeral"])
    stream: bool = False

    @field_validator("git_sha")
    @classmethod
    def _check_sha(cls, v: str) -> str:
        low = v.strip().lower()
        if not _SHA_RE.match(low):
            raise ValueError(
                "git_sha must be a 7-40 character lowercase hex commit SHA"
            )
        return low


class CiSnapshotUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "ARCHIVED"] | None = None
    max_p95_latency_ms: float | None = Field(default=None, gt=0.0)


def _evaluate_gate(
    passed: int,
    failed: int,
    skipped: int,
    p95_latency_ms: float,
    max_p95_latency_ms: float,
    pipeline_duration_seconds: float,
    max_pipeline_seconds: float,
    contract_checks_passed: bool,
) -> tuple[str, float, list[str]]:
    total = passed + failed + skipped
    pass_rate = round((passed / total) * 100.0, 2) if total > 0 else 0.0
    violations: list[str] = []
    if total == 0:
        violations.append("zero_tests_executed")
    if failed > 0:
        violations.append(f"failed_tests={failed}")
    if skipped > 0:
        violations.append(f"skipped_tests={skipped}")
    if not contract_checks_passed:
        violations.append("contract_checks_failed")
    if p95_latency_ms > max_p95_latency_ms:
        violations.append(f"p95_latency_breach:{p95_latency_ms}>{max_p95_latency_ms}")
    if pipeline_duration_seconds > max_pipeline_seconds:
        violations.append(
            f"pipeline_sla_breach:{pipeline_duration_seconds}>{max_pipeline_seconds}"
        )
    verdict = "PASS" if not violations else "FAIL"
    return verdict, pass_rate, violations


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "suite_name": row["suite_name"],
        "git_sha": row["git_sha"],
        "gate_verdict": row["gate_verdict"],
        "pass_rate_pct": float(row["pass_rate_pct"]),
        "p95_latency_ms": float(row["p95_latency_ms"]),
        "signed_report_ed25519": row["signed_report_ed25519"],
        "passed_tests": payload.get("passed_tests", 0),
        "failed_tests": payload.get("failed_tests", 0),
        "skipped_tests": payload.get("skipped_tests", 0),
        "max_p95_latency_ms": payload.get("max_p95_latency_ms", 500.0),
        "pipeline_duration_seconds": payload.get("pipeline_duration_seconds", 0.0),
        "max_pipeline_seconds": payload.get("max_pipeline_seconds", 480.0),
        "contract_checks_passed": payload.get("contract_checks_passed", True),
        "violations": payload.get("violations", []),
        "hermetic_fixtures": payload.get("hermetic_fixtures", []),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f15_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F15 Automated CI Quality Suite"])

    async def _create_snapshot(request: Request, body: CiSnapshotCreateRequest) -> Any:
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

        verdict, pass_rate, violations = _evaluate_gate(
            passed=body.passed_tests,
            failed=body.failed_tests,
            skipped=body.skipped_tests,
            p95_latency_ms=body.p95_latency_ms,
            max_p95_latency_ms=body.max_p95_latency_ms,
            pipeline_duration_seconds=body.pipeline_duration_seconds,
            max_pipeline_seconds=body.max_pipeline_seconds,
            contract_checks_passed=body.contract_checks_passed,
        )
        payload = {
            "suite_name": body.suite_name,
            "git_sha": body.git_sha,
            "passed_tests": body.passed_tests,
            "failed_tests": body.failed_tests,
            "skipped_tests": body.skipped_tests,
            "p95_latency_ms": body.p95_latency_ms,
            "max_p95_latency_ms": body.max_p95_latency_ms,
            "pipeline_duration_seconds": body.pipeline_duration_seconds,
            "max_pipeline_seconds": body.max_pipeline_seconds,
            "contract_checks_passed": body.contract_checks_passed,
            "gate_verdict": verdict,
            "pass_rate_pct": pass_rate,
            "violations": violations,
            "hermetic_fixtures": body.hermetic_fixtures,
        }
        payload_json = canonical_json(payload)
        secret = get_validated_signing_secret()
        sig_ed25519 = sign_ed25519_hex(secret, "r37-f15-ci-report", payload_json)

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_ci_quality_snapshots_f15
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

            rec_id = f"f15-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_ci_quality_snapshots_f15 (
                    id, tenant_id, idempotency_key, status,
                    suite_name, git_sha, gate_verdict, pass_rate_pct,
                    p95_latency_ms, signed_report_ed25519, payload_json,
                    audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.suite_name,
                    body.git_sha,
                    verdict,
                    pass_rate,
                    body.p95_latency_ms,
                    sig_ed25519,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_ci_quality_snapshots_f15 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "ci_suite.snapshot",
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
                    "ci.hermetic_evaluated",
                    {"suite_name": body.suite_name, "gate_verdict": verdict},
                ),
                (
                    "ci.report_signed_ed25519",
                    {"git_sha": body.git_sha, "pass_rate_pct": pass_rate},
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

    async def _list_snapshots(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_ci_quality_snapshots_f15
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

    @router.post("/api/v2/rj_metabase/ci-suite")
    async def create_snapshot(request: Request, body: CiSnapshotCreateRequest) -> Any:
        return await _create_snapshot(request, body)

    @router.post("/api/v2/rj_metabase/automated-contract-load-regression-ci-suite")
    async def create_snapshot_alias(
        request: Request, body: CiSnapshotCreateRequest
    ) -> Any:
        return await _create_snapshot(request, body)

    @router.get("/api/v2/rj_metabase/ci-suite")
    async def list_snapshots(request: Request) -> Any:
        return await _list_snapshots(request)

    @router.get("/api/v2/rj_metabase/automated-contract-load-regression-ci-suite")
    async def list_snapshots_alias(request: Request) -> Any:
        return await _list_snapshots(request)

    @router.get("/api/v2/rj_metabase/ci-suite/{record_id}")
    async def get_snapshot(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_ci_quality_snapshots_f15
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

    @router.patch("/api/v2/rj_metabase/ci-suite/{record_id}")
    async def update_snapshot(
        record_id: str, request: Request, body: CiSnapshotUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_ci_quality_snapshots_f15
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
            if body.max_p95_latency_ms is not None:
                payload["max_p95_latency_ms"] = body.max_p95_latency_ms
            verdict, pass_rate, violations = _evaluate_gate(
                passed=int(payload["passed_tests"]),
                failed=int(payload["failed_tests"]),
                skipped=int(payload["skipped_tests"]),
                p95_latency_ms=float(payload["p95_latency_ms"]),
                max_p95_latency_ms=float(payload["max_p95_latency_ms"]),
                pipeline_duration_seconds=float(payload["pipeline_duration_seconds"]),
                max_pipeline_seconds=float(payload["max_pipeline_seconds"]),
                contract_checks_passed=bool(payload["contract_checks_passed"]),
            )
            payload["gate_verdict"] = verdict
            payload["pass_rate_pct"] = pass_rate
            payload["violations"] = violations
            new_status = body.status or row["status"]
            new_version = int(row["version"]) + 1
            payload_json = canonical_json(payload)
            secret = get_validated_signing_secret()
            sig_ed25519 = sign_ed25519_hex(secret, "r37-f15-ci-report", payload_json)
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
                UPDATE rj_metabase_ci_quality_snapshots_f15
                SET status = ?, gate_verdict = ?, pass_rate_pct = ?,
                    signed_report_ed25519 = ?, payload_json = ?,
                    audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    verdict,
                    pass_rate,
                    sig_ed25519,
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_ci_quality_snapshots_f15 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/ci-suite/{record_id}/verify-gate")
    async def verify_gate(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_ci_quality_snapshots_f15
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        secret = get_validated_signing_secret()
        sig_valid = verify_ed25519_hex(
            secret,
            "r37-f15-ci-report",
            row["payload_json"],
            row["signed_report_ed25519"],
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "signature_valid": sig_valid,
                "gate_verdict": row["gate_verdict"],
                "release_allowed": sig_valid and row["gate_verdict"] == "PASS",
                "latency_ms": measure_ms(t0),
            },
        )

    @router.delete("/api/v2/rj_metabase/ci-suite/{record_id}")
    async def delete_snapshot(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_ci_quality_snapshots_f15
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

    @router.get("/api/v2/rj_metabase/ci-suite/{record_id}/stream")
    async def stream_snapshot(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_ci_quality_snapshots_f15
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
