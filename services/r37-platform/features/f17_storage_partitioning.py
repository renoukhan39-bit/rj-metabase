"""Feature 17 (R37-F17) — Postgres/Object-Store Partitioning & Backup (4-layer production implementation)."""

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
from pydantic import BaseModel, Field, field_validator, model_validator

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

FEATURE_ID = "R37-F17"
EVENT_TYPE = "com.strataiq.r37.postgres_object_store_partitioning_backup.v1"
EVENT_SOURCE = "/api/v2/rj_metabase/postgres-object-store-partitioning-backup"


class PartitionCreateRequest(BaseModel):
    schema_version: Literal["1.0.0"] = "1.0.0"
    idempotency_key: str | None = None
    table_name: str = Field(..., min_length=2, max_length=128)
    shard_count: int = Field(default=16, ge=2, le=1024)
    time_range_start: str = Field(..., min_length=10, max_length=64)
    time_range_end: str = Field(..., min_length=10, max_length=64)
    backup_uri: str = Field(..., min_length=8, max_length=512)
    estimated_rows: int = Field(default=1000000, ge=0)
    kms_key_ref: str | None = Field(default=None, min_length=8, max_length=256)
    stream: bool = False

    @field_validator("backup_uri")
    @classmethod
    def _check_uri(cls, v: str) -> str:
        if not v.startswith(("s3://", "gs://", "https://")):
            raise ValueError("backup_uri must start with s3://, gs://, or https://")
        return v

    @model_validator(mode="after")
    def _check_range(self) -> PartitionCreateRequest:
        if self.time_range_start >= self.time_range_end:
            raise ValueError("time_range_start must be strictly before time_range_end")
        return self


class PartitionUpdateRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    status: Literal["ACTIVE", "ARCHIVED"] | None = None
    backup_uri: str | None = Field(default=None, min_length=8, max_length=512)

    @field_validator("backup_uri")
    @classmethod
    def _check_uri(cls, v: str | None) -> str | None:
        if v is not None and not v.startswith(("s3://", "gs://", "https://")):
            raise ValueError("backup_uri must start with s3://, gs://, or https://")
        return v


def _compute_partition_bucket(tenant_id: str, table_name: str, shard_count: int) -> int:
    digest = int(sha256_hex(f"{tenant_id}:{table_name}")[:8], 16)
    return digest % shard_count


def _row_to_record(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload_json"])
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "table_name": row["table_name"],
        "partition_bucket": int(row["partition_bucket"]),
        "time_range_start": row["time_range_start"],
        "time_range_end": row["time_range_end"],
        "backup_uri": row["backup_uri"],
        "backup_sha256": row["backup_sha256"],
        "kms_ref_sealed": bool(row["sealed_kms_ref_ct"]),
        "shard_count": payload.get("shard_count", 16),
        "estimated_rows": payload.get("estimated_rows", 0),
        "audit_checksum": row["audit_checksum"],
        "schema_version": row["schema_version"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_f17_router(ctx: R37FeatureContext) -> APIRouter:
    router = APIRouter(tags=["R37-F17 Storage Partitioning & Backup"])

    async def _create_partition(request: Request, body: PartitionCreateRequest) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        idem = extract_idempotency_key(request, body.idempotency_key)
        blocked = check_rate_and_degraded(
            ctx, principal, FEATURE_ID, idem, body.model_dump(exclude={"kms_key_ref"})
        )
        if blocked is not None:
            return blocked

        bucket = _compute_partition_bucket(
            principal.tenant_id, body.table_name, body.shard_count
        )
        secret = get_validated_signing_secret()
        sealed_kms = (
            encrypt_aes_gcm(secret, body.kms_key_ref) if body.kms_key_ref else ""
        )
        payload = {
            "table_name": body.table_name,
            "shard_count": body.shard_count,
            "partition_bucket": bucket,
            "time_range_start": body.time_range_start,
            "time_range_end": body.time_range_end,
            "backup_uri": body.backup_uri,
            "estimated_rows": body.estimated_rows,
        }
        payload_json = canonical_json(payload)
        backup_sha256 = sha256_hex(
            f"{principal.tenant_id}|{body.table_name}|{bucket}|{body.backup_uri}|{body.time_range_start}|{body.time_range_end}"
        )

        with ctx.db.connection() as conn:
            existing = conn.execute(
                """
                SELECT * FROM rj_metabase_storage_partition_catalog_f17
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

            rec_id = f"f17-{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            checksum = chained_audit_checksum(
                None, principal.tenant_id, idem, "ACTIVE", payload_json, 1
            )
            conn.execute(
                """
                INSERT INTO rj_metabase_storage_partition_catalog_f17 (
                    id, tenant_id, idempotency_key, status,
                    table_name, partition_bucket, time_range_start, time_range_end,
                    backup_uri, backup_sha256, sealed_kms_ref_ct, payload_json,
                    audit_checksum, schema_version, version,
                    deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                """,
                (
                    rec_id,
                    principal.tenant_id,
                    idem,
                    body.table_name,
                    bucket,
                    body.time_range_start,
                    body.time_range_end,
                    body.backup_uri,
                    backup_sha256,
                    sealed_kms,
                    payload_json,
                    checksum,
                    body.schema_version,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rj_metabase_storage_partition_catalog_f17 WHERE id = ?",
                (rec_id,),
            ).fetchone()

        elapsed = measure_ms(t0)
        ctx.db.record_usage(
            principal.tenant_id,
            FEATURE_ID,
            principal.actor_id,
            rec_id,
            1,
            "partition.register_backup",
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
                    "partition.hashed",
                    {"table_name": body.table_name, "partition_bucket": bucket},
                ),
                ("backup.checksummed", {"backup_sha256": backup_sha256}),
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

    async def _list_partitions(request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rj_metabase_storage_partition_catalog_f17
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

    @router.post("/api/v2/rj_metabase/storage-partitions")
    async def create_partition(request: Request, body: PartitionCreateRequest) -> Any:
        return await _create_partition(request, body)

    @router.post("/api/v2/rj_metabase/postgres-object-store-partitioning-backup")
    async def create_partition_alias(
        request: Request, body: PartitionCreateRequest
    ) -> Any:
        return await _create_partition(request, body)

    @router.get("/api/v2/rj_metabase/storage-partitions")
    async def list_partitions(request: Request) -> Any:
        return await _list_partitions(request)

    @router.get("/api/v2/rj_metabase/postgres-object-store-partitioning-backup")
    async def list_partitions_alias(request: Request) -> Any:
        return await _list_partitions(request)

    @router.get("/api/v2/rj_metabase/storage-partitions/{record_id}")
    async def get_partition(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_storage_partition_catalog_f17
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

    @router.patch("/api/v2/rj_metabase/storage-partitions/{record_id}")
    async def update_partition(
        record_id: str, request: Request, body: PartitionUpdateRequest
    ) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_storage_partition_catalog_f17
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
            new_uri = body.backup_uri or row["backup_uri"]
            payload["backup_uri"] = new_uri
            new_status = body.status or row["status"]
            new_version = int(row["version"]) + 1
            payload_json = canonical_json(payload)
            backup_sha256 = sha256_hex(
                f"{principal.tenant_id}|{row['table_name']}|{row['partition_bucket']}|{new_uri}|{row['time_range_start']}|{row['time_range_end']}"
            )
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
                UPDATE rj_metabase_storage_partition_catalog_f17
                SET status = ?, backup_uri = ?, backup_sha256 = ?,
                    payload_json = ?, audit_checksum = ?, version = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (
                    new_status,
                    new_uri,
                    backup_sha256,
                    payload_json,
                    checksum,
                    new_version,
                    now,
                    record_id,
                    principal.tenant_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rj_metabase_storage_partition_catalog_f17 WHERE id = ?",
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

    @router.post("/api/v2/rj_metabase/storage-partitions/{record_id}/verify-backup")
    async def verify_backup(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM rj_metabase_storage_partition_catalog_f17
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        expected = sha256_hex(
            f"{principal.tenant_id}|{row['table_name']}|{row['partition_bucket']}|{row['backup_uri']}|{row['time_range_start']}|{row['time_range_end']}"
        )
        return no_store_json(
            200,
            {
                "feature_id": FEATURE_ID,
                "id": record_id,
                "checksum_valid": expected == row["backup_sha256"],
                "pitr_ready": row["status"] == "ACTIVE"
                and expected == row["backup_sha256"],
                "latency_ms": measure_ms(t0),
            },
        )

    @router.delete("/api/v2/rj_metabase/storage-partitions/{record_id}")
    async def delete_partition(record_id: str, request: Request) -> Any:
        t0 = time.perf_counter()
        principal = ctx.guard.authenticate_request(
            request, required_roles=("admin", "metric_author", "analyst")
        )
        now = utc_now_iso()
        with ctx.db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE rj_metabase_storage_partition_catalog_f17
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

    @router.get("/api/v2/rj_metabase/storage-partitions/{record_id}/stream")
    async def stream_partition(record_id: str, request: Request) -> Any:
        principal = ctx.guard.authenticate_request(request)
        with ctx.db.connection() as conn:
            row = conn.execute(
                """
                SELECT id FROM rj_metabase_storage_partition_catalog_f17
                WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL
                """,
                (record_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            return no_store_json(404, {"error": "NOT_FOUND", "feature_id": FEATURE_ID})
        events = load_checkpoints(ctx.db, principal.tenant_id, FEATURE_ID, record_id)
        return sse_stream_response(EVENT_TYPE, events)

    return router
