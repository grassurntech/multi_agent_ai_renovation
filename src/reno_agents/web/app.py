"""The web app: ``create_app`` wires settings, the DB, the media store, middleware and routes.

Route modules live in ``reno_agents.web.routes``. Each defines ``router`` (an ``APIRouter``) and
is found by ``include_routes``, so a new screen never edits this file. Every router gets the CSRF
check for state-changing methods unless its module sets ``CSRF_EXEMPT = True``.

A request never calls a model: routes call quick Phase 2 services directly, and anything that
needs a model is enqueued as a job for ``reno-worker``.
"""

import importlib
import logging
import os
import pkgutil

from fastapi import Depends, FastAPI
from fastapi.routing import APIRouter
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session, sessionmaker
from starlette.middleware.sessions import SessionMiddleware
from starlette.types import ASGIApp

from reno_agents.config import Settings, get_settings
from reno_agents.db.base import make_engine, make_session_factory
from reno_agents.media.factory import make_store
from reno_agents.media.store import MediaStore
from reno_agents.web.errors import install_error_handlers
from reno_agents.web.security import SecurityHeadersMiddleware, csrf_protect
from reno_agents.web.templating import STATIC_DIR, make_templates

log = logging.getLogger(__name__)

ROUTES_PACKAGE = "reno_agents.web.routes"
SESSION_COOKIE = "reno_session"
# Request bodies are capped at 1 MiB unless a router sets its own ``max_body_size`` (an upload
# route sets the media limit). Over the cap is 413, refused while reading.
DEFAULT_MAX_BODY_BYTES = 1024 * 1024


class RenoApp(FastAPI):
    """FastAPI with the security headers wrapped around the **whole** middleware stack.

    FastAPI places its 500 handler and request-body limit (413) outside every user middleware,
    so a header middleware added with ``add_middleware`` would miss those responses.
    """

    def build_middleware_stack(self) -> ASGIApp:
        return SecurityHeadersMiddleware(super().build_middleware_stack())


def include_routes(app: FastAPI, package: str = ROUTES_PACKAGE) -> list[str]:
    """Import every module of ``package`` and include its ``router``. Returns the module names.

    Modules are included in name order. A module without ``router`` is skipped. The module
    names that set ``CSRF_EXEMPT = True`` are kept in ``app.state.csrf_exempt_modules``.
    """
    pkg = importlib.import_module(package)
    names = sorted(info.name for info in pkgutil.iter_modules(pkg.__path__, package + "."))
    included = []
    exempt_modules: list[str] = list(getattr(app.state, "csrf_exempt_modules", []))
    for name in names:
        module = importlib.import_module(name)
        router = getattr(module, "router", None)
        if not isinstance(router, APIRouter):
            continue
        exempt = getattr(module, "CSRF_EXEMPT", False) is True
        if exempt:
            exempt_modules.append(name)
        app.include_router(router, dependencies=[] if exempt else [Depends(csrf_protect)])
        included.append(name)
    app.state.csrf_exempt_modules = exempt_modules
    return included


def create_app(settings: Settings, factory: sessionmaker[Session], store: MediaStore) -> FastAPI:
    """Build the app. ``factory`` and ``store`` are kept on ``app.state`` for the routes."""
    app = RenoApp(
        title="Reno Agents",
        docs_url=None,  # the API docs pages load assets from a CDN; this app serves none
        redoc_url=None,
        openapi_url=None,
        max_body_size=DEFAULT_MAX_BODY_BYTES,
    )
    app.state.settings = settings
    app.state.factory = factory
    app.state.store = store
    app.state.templates = make_templates()

    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key.get_secret_value(),
        session_cookie=SESSION_COOKIE,
        max_age=settings.session_max_age_s,
        same_site="lax",
        https_only=settings.app_env == "prod",
    )

    install_error_handlers(app)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    include_routes(app)
    return app


def main() -> None:
    """Entry point for ``reno-web``: serve on ``0.0.0.0:$PORT`` (default 8000)."""
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = get_settings()
    engine = make_engine(settings.effective_database_url)
    app = create_app(settings, make_session_factory(engine), make_store(settings))
    port = int(os.environ.get("PORT", "8000"))
    try:
        uvicorn.run(app, host="0.0.0.0", port=port, proxy_headers=True)  # noqa: S104
    finally:
        engine.dispose()
