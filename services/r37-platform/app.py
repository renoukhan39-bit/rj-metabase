"""FastAPI composition root for RJ Metabase R37 Platform (Zero-Collision 80-PR Foundation)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from auth_guard import AuthGuardError, R37AuthGuard
from db import R37Database, TenantResilienceController, utc_now_iso
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from features import R37FeatureContext, discover_feature_routers

UI_DIR = Path(__file__).resolve().parent / "ui"
UI_FEATURES_DIR = UI_DIR / "features"
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "r37_platform.sqlite3"


def _load_ui_manifests() -> list[dict[str, Any]]:
    if not UI_FEATURES_DIR.exists():
        return []
    manifests: list[dict[str, Any]] = []
    for path in sorted(UI_FEATURES_DIR.glob("f*.json")):
        manifests.append(json.loads(path.read_text(encoding="utf-8")))
    return manifests


def create_app(
    db_path: str | Path | None = None,
    *,
    failure_threshold: int = 5,
    open_window_seconds: float = 30.0,
    rate_capacity: int = 60,
    rate_refill_per_sec: float = 10.0,
) -> FastAPI:
    """Build the production-wired R37 Platform FastAPI application."""
    resolved_db_path = Path(
        db_path
        if db_path is not None
        else os.environ.get("R37_PLATFORM_DB_PATH", str(DEFAULT_DB_PATH))
    )
    db = R37Database(resolved_db_path)
    guard = R37AuthGuard(db)
    resilience = TenantResilienceController(
        failure_threshold=failure_threshold,
        open_window_seconds=open_window_seconds,
        rate_capacity=rate_capacity,
        rate_refill_per_sec=rate_refill_per_sec,
    )
    ctx = R37FeatureContext(db=db, guard=guard, resilience=resilience)
    discovered = discover_feature_routers()
    feature_ids = [fid for fid, _ in discovered]

    app = FastAPI(
        title="RJ Metabase R37 Platform API",
        version="1.0.0",
        description="Zero-collision modular R37 platform services.",
    )
    app.state.r37_db = db
    app.state.r37_guard = guard
    app.state.r37_resilience = resilience
    app.state.r37_ctx = ctx

    @app.exception_handler(AuthGuardError)
    async def _auth_error_handler(
        _request: Request, exc: AuthGuardError
    ) -> JSONResponse:
        return exc.to_response()

    @app.get("/api/health", tags=["Health"])
    def health() -> JSONResponse:
        return JSONResponse(
            status_code=200,
            content={
                "status": "ok",
                "service": "rj-metabase-r37-platform",
                "mode": "zero-collision-80pr",
                "features": feature_ids,
                "timestamp": utc_now_iso(),
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/studio/features", tags=["UI"])
    def studio_features() -> JSONResponse:
        return JSONResponse(
            status_code=200,
            content={"features": _load_ui_manifests()},
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/r37-studio", include_in_schema=False)
    def studio_index() -> HTMLResponse:
        template = (UI_DIR / "index.html").read_text(encoding="utf-8")
        manifests = _load_ui_manifests()
        buttons = "\n    ".join(
            f'<button class="tab" data-tab="{m["tab_id"]}" role="tab" aria-selected="false">{m["tab_label"]}</button>'
            for m in manifests
        )
        rendered = template.replace("<!-- FEATURE_TABS_SLOT -->", buttons)
        return HTMLResponse(content=rendered, headers={"Cache-Control": "no-store"})

    @app.get("/r37-studio/app.js", include_in_schema=False)
    def studio_js() -> FileResponse:
        return FileResponse(UI_DIR / "app.js", media_type="application/javascript")

    @app.get("/r37-studio/style.css", include_in_schema=False)
    def studio_css() -> FileResponse:
        return FileResponse(UI_DIR / "style.css", media_type="text/css")

    for _fid, builder in discovered:
        app.include_router(builder(ctx))

    return app


app = create_app()
