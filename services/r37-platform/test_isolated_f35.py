"""Isolated 1-PR verification suite for R37-F35 on prod/foundation-80pr."""

from __future__ import annotations

from pathlib import Path

import pytest
from app import create_app
from auth_guard import provision_api_key
from fastapi.testclient import TestClient

SIGNING_SECRET = "ci-rj-metabase-verification-signing-secret-min-32-bytes"


def test_r37_f35_isolated_contract_auth_schema_and_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RJ_METABASE_SIGNING_SECRET", SIGNING_SECRET)
    app = create_app(db_path=tmp_path / "isolated_f35.sqlite3")
    db = app.state.r37_db
    client = TestClient(app)

    # 1. Health & dynamic UI discovery
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.headers.get("cache-control") == "no-store"
    assert "R37-F35" in health.json()["features"]

    studio = client.get("/r37-studio")
    assert studio.status_code == 200
    assert "F35 Autonomous Agent" in studio.text

    manifests = client.get("/api/studio/features").json()["features"]
    assert any(m["tab_id"] == "f35" for m in manifests)

    # 2. Fail-closed auth (401 unauthenticated)
    assert client.get("/api/v2/rj_metabase/autonomous-agents").status_code == 401

    # 3. Authenticated primary + roadmap slug alias GET
    key_a, _ = provision_api_key(db, "tenant-a", "actor-a", ("admin", "analyst"))
    headers = {"X-API-Key": key_a}

    primary = client.get("/api/v2/rj_metabase/autonomous-agents", headers=headers)
    assert primary.status_code == 200
    assert primary.headers.get("cache-control") == "no-store"
    assert isinstance(primary.json().get("items"), list)

    alias = client.get(
        "/api/v2/rj_metabase/self-optimizing-autonomous-domain-agent-v2",
        headers=headers,
    )
    assert alias.status_code == 200
    assert alias.headers.get("cache-control") == "no-store"
    assert isinstance(alias.json().get("items"), list)

    # 4. Migration schema applied in live SQLite DB
    with db.connection() as conn:
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    assert any("_f35" in tbl for tbl in tables)
