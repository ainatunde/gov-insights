"""FastAPI application entrypoint for Gov Insights."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse

from app.api.routes import router as api_router
from app.auth.service import AdminLoginRequired
from app.config import get_settings
from app.database import init_db
from app.scheduler import start_scheduler, stop_scheduler
from app.web.csrf import AdminCsrfMiddleware
from app.web.routes import router as web_router


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    if get_settings().enable_scheduler:
        start_scheduler()
    try:
        yield
    finally:
        stop_scheduler()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        description="Curated, source-attributed intelligence on Nigerian politicians, judges, and officials.",
        version="0.1.0",
        lifespan=lifespan,
    )

    @app.exception_handler(AdminLoginRequired)
    async def _redirect_admin_login(_request: Request, _exc: AdminLoginRequired):
        return RedirectResponse("/admin/login", status_code=303)

    app.add_middleware(AdminCsrfMiddleware)
    app.include_router(api_router)
    app.include_router(web_router)
    return app


app = create_app()
