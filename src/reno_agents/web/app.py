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


def include_routes(app: FastAPI, package: str = ROUTES_PACKAGE) -> list[str]:
    """Import every module of ``package`` and include its ``router``. Returns the module names.

    Modules are included in name order. A module without ``router`` is skipped.
    """
    pkg = importlib.import_module(package)
    names = sorted(info.name for info in pkgutil.iter_modules(pkg.__path__, package + "."))
    included = []
    for name in names:
        module = importlib.import_module(name)
        router = getattr(module, "router", None)
        if not isinstance(router, APIRouter):
            continue
        exempt = getattr(module, "CSRF_EXEMPT", False) is True
        app.include_router(router, dependencies=[] if exempt else [Depends(csrf_protect)])
        included.append(name)
    return included


def create_app(settings: Settings, factory: sessionmaker[Session], store: MediaStore) -> FastAPI:
    """Build the app. ``factory`` and ``store`` are kept on ``app.state`` for the routes."""
    app = FastAPI(
        title="Reno Agents",
        docs_url=None,  # the API docs pages load assets from a CDN; this app serves none
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.factory = factory
    app.state.store = store
    app.state.templates = make_templates()

    # Added last = outermost: headers go on every response, including session-cookie ones.
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key.get_secret_value(),
        session_cookie=SESSION_COOKIE,
        max_age=settings.session_max_age_s,
        same_site="lax",
        https_only=settings.app_env == "prod",
    )
    app.add_middleware(SecurityHeadersMiddleware)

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
