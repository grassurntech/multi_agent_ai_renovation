"""Jinja2 setup and ``render``, the one way routes build an HTML response.

Autoescape is on for every template, whatever its name. ``render`` adds what ``base.html`` needs:
the signed-in user (if any), the CSRF token, the navigation for the user's roles, and the static
asset URL helper. Templates live in ``web/templates/<route module>/``.
"""

import hashlib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from starlette.responses import Response

from reno_agents.db.models import User
from reno_agents.web.security import csrf_token

WEB_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"


@dataclass(frozen=True)
class NavItem:
    label: str
    href: str
    roles: frozenset[str]  # shown to a user holding any of these


# The whole app's navigation. Fixed in wave 0 because base.html is shared; links point at the
# screens later tasks add (dashboard, upload, approvals, leasing, jobs, admin).
NAV: tuple[NavItem, ...] = (
    NavItem(
        "Dashboard",
        "/",
        frozenset({"field_inspector", "pm", "asset_manager", "qa_reviewer", "admin"}),
    ),
    NavItem("Upload", "/upload", frozenset({"field_inspector", "pm"})),
    NavItem("Approvals", "/approvals", frozenset({"pm", "asset_manager"})),
    NavItem("Leasing", "/leasing", frozenset({"leasing", "pm", "asset_manager", "admin"})),
    NavItem("Failed jobs", "/jobs?status=failed", frozenset({"admin"})),
    NavItem("Admin", "/admin/users", frozenset({"admin"})),
)


def nav_for(user: User | None) -> list[NavItem]:
    if user is None:
        return []
    roles = set(user.roles) if isinstance(user.roles, list) else set()
    return [item for item in NAV if item.roles & roles]


@lru_cache(maxsize=256)
def _asset_version(path: str) -> str:
    target = (STATIC_DIR / path).resolve()
    if not target.is_relative_to(STATIC_DIR) or not target.is_file():
        return "0"
    return hashlib.sha256(target.read_bytes()).hexdigest()[:12]


def static_url(path: str) -> str:
    """A root-relative URL for a static file, with a content hash to bust caches."""
    return f"/static/{path}?v={_asset_version(path)}"


def make_templates() -> Jinja2Templates:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.globals["static_url"] = static_url
    return Jinja2Templates(env=env)


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def render(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    *,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> Response:
    """Render ``name`` with the base context (user, CSRF token, nav) merged under ``context``."""
    user = getattr(request.state, "user", None)
    base: dict[str, Any] = {
        "user": user,
        "csrf_token": csrf_token(request),
        "nav": nav_for(user),
        "current_path": request.url.path,
    }
    base.update(context or {})
    templates: Jinja2Templates = request.app.state.templates
    return templates.TemplateResponse(request, name, base, status_code=status_code, headers=headers)
