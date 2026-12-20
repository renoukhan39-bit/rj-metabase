"""Persistent database layer, real cryptography, resilience & CloudEvents utilities for R37 Platform."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(data: str | bytes) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def chained_audit_checksum(
    prior_checksum: str | None,
    tenant_id: str,
    idempotency_key: str,
    status: str,
    payload_json: str,
    version: int,
) -> str:
    material = "|".join(
        [
            prior_checksum or "GENESIS",
            tenant_id,
            idempotency_key,
            status,
            payload_json,
            str(version),
        ]
    )
    return sha256_hex(material)


def get_validated_signing_secret() -> bytes:
    """Load and validate RJ_METABASE_SIGNING_SECRET from environment. Never uses a hardcoded fallback."""
    secret = os.environ.get("RJ_METABASE_SIGNING_SECRET", "").strip()
    if len(secret) < 32:
        raise RuntimeError(
            "RJ_METABASE_SIGNING_SECRET must be set in environment and at least 32 characters long"
        )
    return secret.encode("utf-8")


def hmac_sha256_hex(secret: bytes, message: str | bytes) -> str:
    raw = message.encode("utf-8") if isinstance(message, str) else message
    return hmac.new(secret, raw, hashlib.sha256).hexdigest()


def verify_hmac_sha256(secret: bytes, message: str | bytes, signature_hex: str) -> bool:
    expected = hmac_sha256_hex(secret, message)
    return hmac.compare_digest(expected, signature_hex)


def derive_aes256_key(secret: bytes, context: str = "r37-platform-v1") -> bytes:
    return hashlib.sha256(secret + b"|" + context.encode("utf-8")).digest()


def encrypt_aes_gcm(secret: bytes, plaintext: str, aad: str = "") -> str:
    key = derive_aes256_key(secret)
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(
        nonce, plaintext.encode("utf-8"), aad.encode("utf-8") or None
    )
    return base64.urlsafe_b64encode(nonce + ct).decode("ascii")


def decrypt_aes_gcm(secret: bytes, token: str, aad: str = "") -> str:
    key = derive_aes256_key(secret)
    raw = base64.urlsafe_b64decode(token.encode("ascii"))
    if len(raw) < 28:
        raise ValueError("Invalid ciphertext payload")
    nonce, ct = raw[:12], raw[12:]
    pt = AESGCM(key).decrypt(nonce, ct, aad.encode("utf-8") or None)
    return pt.decode("utf-8")


def ed25519_keypair_from_secret(
    secret: bytes, purpose: str
) -> tuple[Ed25519PrivateKey, Ed25519PublicKey]:
    seed = hashlib.sha256(secret + b"|ed25519|" + purpose.encode("utf-8")).digest()
    priv = Ed25519PrivateKey.from_private_bytes(seed)
    return priv, priv.public_key()


def sign_ed25519_hex(secret: bytes, purpose: str, payload: str | bytes) -> str:
    priv, _ = ed25519_keypair_from_secret(secret, purpose)
    raw = payload.encode("utf-8") if isinstance(payload, str) else payload
    return priv.sign(raw).hex()


def verify_ed25519_hex(
    secret: bytes, purpose: str, payload: str | bytes, sig_hex: str
) -> bool:
    _, pub = ed25519_keypair_from_secret(secret, purpose)
    raw = payload.encode("utf-8") if isinstance(payload, str) else payload
    try:
        pub.verify(bytes.fromhex(sig_hex), raw)
        return True
    except (InvalidSignature, ValueError):
        return False


def validate_dag_acyclic(
    nodes: list[str],
    edges: list[tuple[str, str]],
    max_nodes: int = 64,
    max_edges: int = 256,
    max_fanout: int = 16,
) -> list[str]:
    """Kahn's topological sort with bounded complexity. Raises ValueError on cycle or limit breach."""
    node_set = set(nodes)
    for src, dst in edges:
        node_set.add(src)
        node_set.add(dst)
    if len(node_set) > max_nodes:
        raise ValueError(f"DAG node count {len(node_set)} exceeds limit {max_nodes}")
    if len(edges) > max_edges:
        raise ValueError(f"DAG edge count {len(edges)} exceeds limit {max_edges}")

    adj: dict[str, list[str]] = {n: [] for n in node_set}
    indeg: dict[str, int] = {n: 0 for n in node_set}
    for src, dst in edges:
        if src == dst:
            raise ValueError(f"Self-loop cycle detected at node '{src}'")
        adj[src].append(dst)
        if len(adj[src]) > max_fanout:
            raise ValueError(f"DAG node '{src}' fan-out exceeds limit {max_fanout}")
        indeg[dst] += 1

    queue = deque(sorted(n for n, d in indeg.items() if d == 0))
    order: list[str] = []
    while queue:
        cur = queue.popleft()
        order.append(cur)
        for nxt in sorted(adj[cur]):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                queue.append(nxt)

    if len(order) != len(node_set):
        raise ValueError("Cyclic dependency detected in DAG")
    return order


def build_cloudevent(
    event_type: str,
    source: str,
    tenant_id: str,
    resource_id: str,
    data: dict[str, Any],
) -> dict[str, Any]:
    return {
        "specversion": "1.0",
        "id": f"evt-{uuid.uuid4().hex[:16]}",
        "type": event_type,
        "source": source,
        "subject": resource_id,
        "tenantid": tenant_id,
        "time": utc_now_iso(),
        "datacontenttype": "application/json",
        "data": data,
    }


class TenantResilienceController:
    """Per-tenant degraded-mode set, sliding-window circuit breaker (5 fails / 30s), and token-bucket rate limiter."""

    def __init__(
        self,
        failure_threshold: int = 5,
        open_window_seconds: float = 30.0,
        rate_capacity: int = 60,
        rate_refill_per_sec: float = 10.0,
    ) -> None:
        self._lock = threading.Lock()
        self.failure_threshold = failure_threshold
        self.open_window_seconds = open_window_seconds
        self.rate_capacity = rate_capacity
        self.rate_refill_per_sec = rate_refill_per_sec
        self.degraded_tenants: set[str] = set()
        self._failures: dict[str, list[float]] = {}
        self._opened_until: dict[str, float] = {}
        self._buckets: dict[str, tuple[float, float]] = {}

    def set_degraded(self, tenant_id: str, enabled: bool) -> None:
        with self._lock:
            if enabled:
                self.degraded_tenants.add(tenant_id)
            else:
                self.degraded_tenants.discard(tenant_id)

    def is_degraded(self, tenant_id: str) -> bool:
        now = time.monotonic()
        with self._lock:
            if tenant_id in self.degraded_tenants:
                return True
            opened_until = self._opened_until.get(tenant_id, 0.0)
            return now < opened_until

    def record_failure(self, tenant_id: str) -> bool:
        now = time.monotonic()
        with self._lock:
            recent = [
                t
                for t in self._failures.get(tenant_id, [])
                if now - t <= self.open_window_seconds
            ]
            recent.append(now)
            self._failures[tenant_id] = recent
            if len(recent) >= self.failure_threshold:
                self._opened_until[tenant_id] = now + self.open_window_seconds
                return True
            return False

    def record_success(self, tenant_id: str) -> None:
        with self._lock:
            self._failures.pop(tenant_id, None)
            self._opened_until.pop(tenant_id, None)

    def allow_request(self, tenant_id: str, cost: float = 1.0) -> bool:
        now = time.monotonic()
        with self._lock:
            tokens, last = self._buckets.get(
                tenant_id, (float(self.rate_capacity), now)
            )
            elapsed = max(0.0, now - last)
            tokens = min(
                float(self.rate_capacity), tokens + elapsed * self.rate_refill_per_sec
            )
            if tokens < cost:
                self._buckets[tenant_id] = (tokens, now)
                return False
            self._buckets[tenant_id] = (tokens - cost, now)
            return True


class R37Database:
    """Real persistent SQLite/PostgreSQL-DDL database handle (zero in-memory Map runtime adapters)."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.apply_migrations()

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(
                str(self.db_path), timeout=30.0, check_same_thread=False
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA journal_mode = WAL;")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def apply_migrations(self) -> list[str]:
        applied: list[str] = []
        if not MIGRATIONS_DIR.exists():
            return applied
        sql_files = sorted(MIGRATIONS_DIR.glob("*.sql"))
        with self.connection() as conn:
            for sql_file in sql_files:
                conn.executescript(sql_file.read_text(encoding="utf-8"))
                applied.append(sql_file.name)
        return applied

    def record_usage(
        self,
        tenant_id: str,
        feature_id: str,
        actor_id: str,
        resource_id: str,
        units: int,
        operation: str,
        latency_ms: float,
    ) -> dict[str, Any]:
        """Append-only immutable usage ledger entry. DELETE endpoints NEVER decrement or refund this table."""
        entry_id = f"ldg-{uuid.uuid4().hex[:16]}"
        now = utc_now_iso()
        checksum = sha256_hex(
            f"{entry_id}|{tenant_id}|{feature_id}|{actor_id}|{resource_id}|{units}|{operation}|{now}"
        )
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO r37_usage_ledger
                    (id, tenant_id, feature_id, actor_id, resource_id, units, operation, latency_ms, audit_checksum, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry_id,
                    tenant_id,
                    feature_id,
                    actor_id,
                    resource_id,
                    units,
                    operation,
                    round(latency_ms, 3),
                    checksum,
                    now,
                ),
            )
        return {
            "id": entry_id,
            "tenant_id": tenant_id,
            "feature_id": feature_id,
            "units": units,
            "operation": operation,
            "latency_ms": round(latency_ms, 3),
            "audit_checksum": checksum,
            "created_at": now,
        }

    def total_usage_units(self, tenant_id: str, feature_id: str | None = None) -> int:
        with self.connection() as conn:
            if feature_id:
                row = conn.execute(
                    "SELECT COALESCE(SUM(units), 0) AS total FROM r37_usage_ledger WHERE tenant_id = ? AND feature_id = ?",
                    (tenant_id, feature_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COALESCE(SUM(units), 0) AS total FROM r37_usage_ledger WHERE tenant_id = ?",
                    (tenant_id,),
                ).fetchone()
            return int(row["total"]) if row else 0

    def record_audit_event(
        self,
        tenant_id: str,
        feature_id: str,
        event_type: str,
        resource_id: str,
        actor_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        ev_id = f"aud-{uuid.uuid4().hex[:16]}"
        now = utc_now_iso()
        payload_json = canonical_json(payload)
        checksum = sha256_hex(
            f"{ev_id}|{tenant_id}|{feature_id}|{event_type}|{resource_id}|{payload_json}|{now}"
        )
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO r37_audit_events
                    (id, tenant_id, feature_id, event_type, resource_id, actor_id, payload_json, audit_checksum, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev_id,
                    tenant_id,
                    feature_id,
                    event_type,
                    resource_id,
                    actor_id,
                    payload_json,
                    checksum,
                    now,
                ),
            )
        return {
            "id": ev_id,
            "event_type": event_type,
            "resource_id": resource_id,
            "audit_checksum": checksum,
            "created_at": now,
        }
