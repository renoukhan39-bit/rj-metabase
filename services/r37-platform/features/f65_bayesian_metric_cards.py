"""Feature 65 (R37-F65) — R16 Experiment Bayesian Metric Cards (4-layer production implementation)."""

from __future__ import annotations

import math
import statistics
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

FEATURE_ID = "R37-F65"
EVENT_TYPE = "com.strataiq.r37.r16_experiment_bayesian_metric_cards.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/r16-experiment-bayesian-metric-cards"


class BayesianCardCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    experiment_slug: str = Field(..., min_length=3, max_length=96)
    metric_name: str = Field(..., min_length=2, max_length=96)
    prior_alpha: float = Field(default=1.0, ge=0.01, le=10000.0)
    prior_beta: float = Field(default=1.0, ge=0.01, le=10000.0)
    credible_level: float = Field(default=0.95, ge=0.5, le=0.999)
    min_sample_size: int = Field(default=200, ge=10, le=10_000_000)
    stream: bool = False


class BayesianCardUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "PAUSED", "ARCHIVED"] | None = None
    min_sample_size: int | None = Field(default=None, ge=10, le=10_000_000)


class EvaluateExperimentRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    control_visitors: int = Field(..., ge=1)
    control_conversions: int = Field(..., ge=0)
    variant_visitors: int = Field(..., ge=1)
    variant_conversions: int = Field(..., ge=0)
    look_number: int = Field(default=1, ge=1, le=50)


def _row_to_record(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "experiment_slug": row["experiment_slug"],
        "metric_name": row["metric_name"],
        "prior_alpha": float(row["prior_alpha"]),
        "prior_beta": float(row["prior_beta"]),
        "credible_level": float(row["credible_level"]),
        "min_sample_size": int(row["min_sample_size"]),
        "evaluations_count": int(row["evaluations_count"]),
        "card_sha256": row["card_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _compute_bayesian_metrics(
    prior_alpha: float,
    prior_beta: float,
    credible_level: float,
    min_sample_size: int,
    control_visitors: int,
    control_conversions: int,
    variant_visitors: int,
    variant_conversions: int,
    look_number: int,
) -> dict[str, Any]:
    a_c = prior_alpha + control_conversions
    b_c = prior_beta + (control_visitors - control_conversions)
    a_v = prior_alpha + variant_conversions
    b_v = prior_beta + (variant_visitors - variant_conversions)

    sum_c = a_c + b_c
    sum_v = a_v + b_v
    mean_c = a_c / sum_c
    mean_v = a_v / sum_v
    var_c = (a_c * b_c) / ((sum_c**2) * (sum_c + 1.0))
    var_v = (a_v * b_v) / ((sum_v**2) * (sum_v + 1.0))

    diff = mean_v - mean_c
    se = math.sqrt(max(var_c + var_v, 1e-12))
    prob_variant_beats_control = 0.5 * (1.0 + math.erf(diff / (se * math.sqrt(2.0))))
    relative_lift = diff / max(mean_c, 1e-9)

    z = (
        1.95996
        if math.isclose(credible_level, 0.95)
        else statistics.NormalDist().inv_cdf(0.5 + credible_level / 2.0)
    )
    credible_interval = [round(diff - z * se, 6), round(diff + z * se, 6)]

    total_samples = control_visitors + variant_visitors
    if total_samples < min_sample_size or (
        look_number > 1 and prob_variant_beats_control < 0.99
    ):
        peeking_warning = True
        sequential_boundary_badge = "PEEKING_GUARD_ACTIVE"
    elif (
        prob_variant_beats_control >= credible_level
        and total_samples >= min_sample_size
    ):
        peeking_warning = False
        sequential_boundary_badge = "BOUNDARY_CROSSED"
    else:
        peeking_warning = False
        sequential_boundary_badge = "INCONCLUSIVE"

    return {
        "posterior_control": {
            "alpha": round(a_c, 4),
            "beta": round(b_c, 4),
            "mean": round(mean_c, 6),
            "variance": round(var_c, 8),
        },
        "posterior_variant": {
            "alpha": round(a_v, 4),
            "beta": round(b_v, 4),
            "mean": round(mean_v, 6),
            "variance": round(var_v, 8),
        },
        "prob_variant_beats_control": round(prob_variant_beats_control, 6),
        "difference": round(diff, 6),
        "standard_error": round(se, 6),
        "relative_lift": round(relative_lift, 6),
        "credible_level": credible_level,
        "credible_interval": credible_interval,
        "total_samples": total_samples,
        "look_number": look_number,
        "peeking_warning": peeking_warning,
        "sequential_boundary_badge": sequential_boundary_badge,
    }


def build_f65_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F65 R16 Experiment Bayesian Metric Cards"])

    async def _create_card(request: Request, body: BayesianCardCreateRequest) -> Any:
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
            "experiment_slug": body.experiment_slug,
            "metric_name": body.metric_name,
            "prior_alpha": body.prior_alpha,
            "prior_beta": body.prior_beta,
            "credible_level": body.credible_level,
            "min_sample_size": body.min_sample_size,
        }
        payload_json = canonical_json(payload)
        card_sha = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_bayesian_cards_f65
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

            card_id = f"f65-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_bayesian_cards_f65 (
                    id, tenant_id, idempotency_key, status,
                    experiment_slug, metric_name, prior_alpha,
                    prior_beta, credible_level, min_sample_size,
                    evaluations_count, card_sha256, payload_json,
                    audit_checksum, schema_version, version, deleted_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    card_id,
                    principal.tenant_id,
                    idem,
                    body.experiment_slug,
                    body.metric_name,
                    body.prior_alpha,
                    body.prior_beta,
                    body.credible_level,
                    body.min_sample_size,
                    card_sha,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_bayesian_cards_f65 WHERE id = ?",
                (card_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            card_id,
            1,
            "bayesian_card.create",
            elapsed,
        )
        events = record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            card_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [
                (
                    "bayesian_card.created",
                    {
                        "experiment_slug": body.experiment_slug,
                        "metric_name": body.metric_name,
                        "credible_level": body.credible_level,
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

    async def _list_cards(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_bayesian_cards_f65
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

    @router.post("/api/v2/rj_metabase/bayesian-cards")
    async def create_card(request: Request, body: BayesianCardCreateRequest) -> Any:
        return await _create_card(request, body)

    @router.post("/api/v2/rj_metabase/r16-experiment-bayesian-metric-cards")
    async def create_card_alias(
        request: Request, body: BayesianCardCreateRequest
    ) -> Any:
        return await _create_card(request, body)

    @router.get("/api/v2/rj_metabase/bayesian-cards")
    async def list_cards(request: Request) -> Any:
        return await _list_cards(request)

    @router.get("/api/v2/rj_metabase/r16-experiment-bayesian-metric-cards")
    async def list_cards_alias(request: Request) -> Any:
        return await _list_cards(request)

    @router.get("/api/v2/rj_metabase/bayesian-cards/{card_id}")
    async def get_card(card_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_bayesian_cards_f65
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (card_id, principal.tenant_id),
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

    @router.patch("/api/v2/rj_metabase/bayesian-cards/{card_id}")
    async def update_card(
        card_id: str, request: Request, body: BayesianCardUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_bayesian_cards_f65
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (card_id, principal.tenant_id),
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
            new_min_sample_size = (
                body.min_sample_size
                if body.min_sample_size is not None
                else int(row["min_sample_size"])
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
                UPDATE rj_metabase_bayesian_cards_f65
                SET status = ?, min_sample_size = ?, audit_checksum = ?,
                    version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_min_sample_size,
                    checksum,
                    new_version,
                    now,
                    card_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_bayesian_cards_f65 WHERE id = ?",
                (card_id,),
            ).fetchone()
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": measure_ms(t0),
                "record": _row_to_record(updated),
            },
        )

    @router.post("/api/v2/rj_metabase/bayesian-cards/{card_id}/evaluate-experiment")
    async def evaluate_experiment(
        card_id: str, request: Request, body: EvaluateExperimentRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        if body.control_conversions > body.control_visitors:
            return no_store_json(
                422,
                {
                    "error": "INVALID_CONVERSIONS",
                    "feature_id": FEATURE_ID,
                    "detail": "control_conversions cannot exceed control_visitors",
                },
            )
        if body.variant_conversions > body.variant_visitors:
            return no_store_json(
                422,
                {
                    "error": "INVALID_CONVERSIONS",
                    "feature_id": FEATURE_ID,
                    "detail": "variant_conversions cannot exceed variant_visitors",
                },
            )

        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_bayesian_cards_f65
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (card_id, principal.tenant_id),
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

            evaluation = _compute_bayesian_metrics(
                prior_alpha=float(row["prior_alpha"]),
                prior_beta=float(row["prior_beta"]),
                credible_level=float(row["credible_level"]),
                min_sample_size=int(row["min_sample_size"]),
                control_visitors=body.control_visitors,
                control_conversions=body.control_conversions,
                variant_visitors=body.variant_visitors,
                variant_conversions=body.variant_conversions,
                look_number=body.look_number,
            )

            new_evaluations_count = int(row["evaluations_count"]) + 1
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
                UPDATE rj_metabase_bayesian_cards_f65
                SET evaluations_count = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_evaluations_count,
                    checksum,
                    new_version,
                    now,
                    card_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_bayesian_cards_f65 WHERE id = ?",
                (card_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            card_id,
            1,
            "bayesian_card.evaluate_experiment",
            elapsed,
        )
        events = record_checkpoints(
            ctx.db,
            principal.tenant_id,
            FEATURE_ID,
            card_id,
            EVENT_TYPE,
            EVENT_SOURCE,
            [
                (
                    "bayesian_card.experiment_evaluated",
                    {
                        "look_number": body.look_number,
                        "prob_variant_beats_control": evaluation[
                            "prob_variant_beats_control"
                        ],
                        "sequential_boundary_badge": evaluation[
                            "sequential_boundary_badge"
                        ],
                    },
                ),
            ],
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "latency_ms": elapsed,
                "evaluation": evaluation,
                "record": _row_to_record(updated),
                "events": events,
            },
        )

    @router.delete("/api/v2/rj_metabase/bayesian-cards/{card_id}")
    async def delete_card(card_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_bayesian_cards_f65
                SET status = 'DELETED', deleted_at = ?, updated_at = ?, version = version + 1
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (now, now, card_id, principal.tenant_id),
            )
            if cur.rowcount == 0:
                return no_store_json(
                    404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID}
                )
        delete_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, card_id)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "deleted": True,
                "id": card_id,
                "latency_ms": measure_ms(t0),
            },
        )

    @router.get("/api/v2/rj_metabase/bayesian-cards/{card_id}/stream")
    async def stream_card(card_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_bayesian_cards_f65
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (card_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, card_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
