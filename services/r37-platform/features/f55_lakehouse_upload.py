"""Feature 55 (R37-F55) — Self-Serve CSV/Parquet Lakehouse Upload."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Literal

from db import (
    canonical_json,
    chained_audit_checksum,
    encrypt_aes_gcm,
    get_validated_signing_secret,
    sha256_hex,
    utc_now_iso,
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

FEATURE_ID = "R37-F55"
EVENT_TYPE = "com.strataiq.r37.self_serve_csv_parquet_lakehouse_upload.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/self-serve-csv-parquet-lakehouse-upload"


class LakehouseUploadCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    dataset_name: str = Field(..., min_length=3, max_length=96)
    file_format: Literal["csv", "parquet"] = "parquet"
    row_count: int = Field(..., ge=1, le=10_000_000)
    size_bytes: int = Field(..., ge=1, le=536_870_912)
    ttl_hours: int = Field(default=168, ge=1, le=720)
    storage_uri: str = Field(..., min_length=8, max_length=256)
    sample_headers: list[str] = Field(..., min_length=1, max_length=64)
    r2_secret_key: str | None = Field(default=None, min_length=12, max_length=256)
    stream: bool = False

    @field_validator("storage_uri")
    @classmethod
    def validate_storage_uri(cls, value: str) -> str:
        if not value.startswith(("r2://", "s3://", "https://")):
            raise ValueError("storage_uri must start with r2://, s3://, or https://")
        return value


class LakehouseUploadUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "EXPIRED", "ARCHIVED"] | None = None


class InferSchemaRequest(BaseModel):
    sample_rows: list[dict[str, Any]] = Field(..., min_length=1, max_length=100)


def _infer_column_type(values: list[Any]) -> str:
    non_null = [v for v in values if v is not None]
    if not non_null:
        return "VARCHAR"
    if all(isinstance(v, bool) for v in non_null):
        return "BOOL"
    if all(isinstance(v, int) and not isinstance(v, bool) for v in non_null):
        return "INT64"
    if all(isinstance(v, float) for v in non_null):
        return "FLOAT64"
    return "VARCHAR"


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "dataset_name": row["dataset_name"],
        "file_format": row["file_format"],
        "row_count": int(row["row_count"]),
        "size_bytes": int(row["size_bytes"]),
        "ttl_hours": int(row["ttl_hours"]),
        "storage_uri": row["storage_uri"],
        "sample_headers": payload.get("sample_headers", []),
        "r2_secret_sealed": bool(row["sealed_r2_secret_ct"]),
        "upload_sha256": row["upload_sha256"],
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f55_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F55 Self-Serve CSV/Parquet Lakehouse Upload"])

    async def _create_upload(
        request: Request, body: LakehouseUploadCreateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        idem = extract_idempotency_key(request, body.idempotency_key)
        blocked = check_rate_and_degraded(
            ctx,
            principal,
            FEATURE_ID,
            idem,
            body.model_dump(exclude={"r2_secret_key"}),
        )
        if blocked is not None:
            return blocked

        sealed_ct: str | None = None
        if body.r2_secret_key is not None:
            sealed_ct = encrypt_aes_gcm(
                get_validated_signing_secret(), body.r2_secret_key
            )

        payload = {
            "dataset_name": body.dataset_name,
            "file_format": body.file_format,
            "row_count": body.row_count,
            "size_bytes": body.size_bytes,
            "ttl_hours": body.ttl_hours,
            "storage_uri": body.storage_uri,
            "sample_headers": body.sample_headers,
            "r2_secret_sealed": sealed_ct is not None,
        }
        payload_json = canonical_json(payload)
        upload_sha256 = sha256_hex(f"{principal.tenant_id}:{payload_json}")

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_lakehouse_uploads_f55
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

            rec_id = f"f55-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_lakehouse_uploads_f55 (
                    id, tenant_id, idempotency_key, status, dataset_name,
                    file_format, row_count, size_bytes, ttl_hours, storage_uri,
                    sealed_r2_secret_ct, upload_sha256, payload_json,
                    audit_checksum, schema_version, version, deleted_at,
                    created_at, updated_at
                ) VALUES (
                    ?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?
                )
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.dataset_name,
                    body.file_format,
                    body.row_count,
                    body.size_bytes,
                    body.ttl_hours,
                    body.storage_uri,
                    sealed_ct,
                    upload_sha256,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_lakehouse_uploads_f55 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            body.row_count,
            "lakehouse.upload_register",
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
                    "upload.registered",
                    {
                        "file_format": body.file_format,
                        "row_count": body.row_count,
                        "size_bytes": body.size_bytes,
                        "r2_secret_sealed": sealed_ct is not None,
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

    async def _list_uploads(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_lakehouse_uploads_f55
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

    @router.post("/api/v2/rj_metabase/lakehouse-uploads")
    async def create_upload(
        request: Request, body: LakehouseUploadCreateRequest
    ) -> Any:
        return await _create_upload(request, body)

    @router.post("/api/v2/rj_metabase/self-serve-csv-parquet-lakehouse-upload")
    async def create_upload_alias(
        request: Request, body: LakehouseUploadCreateRequest
    ) -> Any:
        return await _create_upload(request, body)

    @router.get("/api/v2/rj_metabase/lakehouse-uploads")
    async def list_uploads(request: Request) -> Any:
        return await _list_uploads(request)

    @router.get("/api/v2/rj_metabase/self-serve-csv-parquet-lakehouse-upload")
    async def list_uploads_alias(request: Request) -> Any:
        return await _list_uploads(request)

    @router.get("/api/v2/rj_metabase/lakehouse-uploads/{record_id}")
    async def get_upload(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_lakehouse_uploads_f55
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

    @router.patch("/api/v2/rj_metabase/lakehouse-uploads/{record_id}")
    async def update_upload(
        record_id: str, request: Request, body: LakehouseUploadUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_lakehouse_uploads_f55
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
                UPDATE rj_metabase_lakehouse_uploads_f55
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
                "SELECT * FROM rj_metabase_lakehouse_uploads_f55 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/lakehouse-uploads/{record_id}/infer-schema")
    async def infer_schema(
        record_id: str, request: Request, body: InferSchemaRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_lakehouse_uploads_f55
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})

        columns: dict[str, list[Any]] = {}
        for sample in body.sample_rows:
            for col, val in sample.items():
                columns.setdefault(col, []).append(val)
        inferred = {
            col: _infer_column_type(vals) for col, vals in sorted(columns.items())
        }
        elapsed = measure_ms(t0)
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "inferred_schema": inferred,
                "ingest_sla_met": elapsed < 5000.0,
                "latency_ms": elapsed,
            },
        )

    @router.delete("/api/v2/rj_metabase/lakehouse-uploads/{record_id}")
    async def delete_upload(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_lakehouse_uploads_f55
                SET status = 'DELETED', deleted_at = ?, updated_at = ?,
                    version = version + 1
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

    @router.get("/api/v2/rj_metabase/lakehouse-uploads/{record_id}/stream")
    async def stream_upload(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_lakehouse_uploads_f55
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
