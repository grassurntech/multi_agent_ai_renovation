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
from urllib.parse import quote, urlencode

from fastapi import Request
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from starlette.responses import Response

from reno_agents.web.deps import UserView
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
    NavItem("Vendors", "/vendors", frozenset({"pm", "admin"})),
    NavItem("Leasing", "/leasing", frozenset({"leasing", "pm", "asset_manager", "admin"})),
    NavItem("Failed jobs", "/jobs?status=failed", frozenset({"admin"})),
    NavItem("Admin", "/admin/users", frozenset({"admin"})),
)


def nav_for(user: UserView | None) -> list[NavItem]:
    if user is None:
        return []
    return [item for item in NAV if item.roles & set(user.roles)]


@lru_cache(maxsize=256)
def _asset_version(path: str) -> str:
    target = (STATIC_DIR / path).resolve()
    if not target.is_relative_to(STATIC_DIR) or not target.is_file():
        return "0"
    return hashlib.sha256(target.read_bytes()).hexdigest()[:12]


def static_url(path: str) -> str:
    """A root-relative URL for a static file, with a content hash to bust caches."""
    return f"/static/{path}?v={_asset_version(path)}"


ALL_BOXES = "all"  # as ``ev``: draw every issue's box on the photo (no evidence id is this)


def evidence_url(unit_id: str, media_id: str, back: str, fragment: str = "", ev: str = "") -> str:
    """The in-app evidence page for one photo or video.

    ``back`` names where the page's Back button goes (``media.BACK_TARGETS``). ``fragment`` is ""
    or a video time as the views write it, ``#t=<seconds>``. ``ev`` is an evidence id whose box the
    page should draw, or ``ALL_BOXES``.
    """
    query = {"back": back}
    if fragment.startswith("#t="):
        query["t"] = fragment.removeprefix("#t=")
    if ev:
        query["ev"] = ev
    return (
        f"/units/{quote(unit_id, safe='')}/media/{quote(media_id, safe='')}/view?{urlencode(query)}"
    )


def make_templates() -> Jinja2Templates:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.globals["static_url"] = static_url
    env.globals["evidence_url"] = evidence_url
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
    user = getattr(request.state, "user", None)  # a UserView set by current_user, or None
    base: dict[str, Any] = {
        "user": user,
        "csrf_token": csrf_token(request),
        "nav": nav_for(user),
        "current_path": request.url.path,
    }
    base.update(context or {})
    templates: Jinja2Templates = request.app.state.templates
    return templates.TemplateResponse(request, name, base, status_code=status_code, headers=headers)
