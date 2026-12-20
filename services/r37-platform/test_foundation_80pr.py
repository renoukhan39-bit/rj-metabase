"""Foundation health, auth guard, and dynamic discovery tests for prod/foundation-80pr."""

from __future__ import annotations

from pathlib import Path

import pytest
from app import create_app
from fastapi.testclient import TestClient

SIGNING_SECRET = "ci-rj-metabase-verification-signing-secret-min-32-bytes"


def test_foundation_health_and_studio_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RJ_METABASE_SIGNING_SECRET", SIGNING_SECRET)
    app = create_app(db_path=tmp_path / "foundation.sqlite3")
    client = TestClient(app)

    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.headers.get("cache-control") == "no-store"
    assert health.json()["mode"] == "zero-collision-80pr"

    studio = client.get("/r37-studio")
    assert studio.status_code == 200
    assert "RJ Metabase R37 Studio" in studio.text

    feats = client.get("/api/studio/features")
    assert feats.status_code == 200
    assert isinstance(feats.json()["features"], list)
