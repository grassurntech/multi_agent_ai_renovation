"""Admin screens: users, the read-only settings view, reference CSV uploads, and the outbox.

Every route needs the ``admin`` role (``require_roles``). The user and reference services check
the actor again; ``create_user``, ``set_password`` and ``reference_history`` take no actor, so
the role check here is the only one for them.

Nothing here shows a password hash, a secret, an email body or the raw text of an uploaded file.
Row errors, subjects and error text are escaped by Jinja2 autoescape like everything else.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import PurePath
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile
from starlette.responses import RedirectResponse, Response

from reno_agents.config import DEFAULT_SECRET_KEY, Settings
from reno_agents.db.base import utcnow
from reno_agents.db.models import Outbox, User
from reno_agents.domain.lifecycle import GuardFailed
from reno_agents.inventory.schema import RowError
from reno_agents.notify.outbox import requeue_failed
from reno_agents.passwords import MAX_CHARS, check_password_rule
from reno_agents.services import users as user_service
from reno_agents.services.reference_admin import (
    KINDS,
    MAX_UPLOAD_BYTES,
    Kind,
    activate_upload,
    reference_history,
    upload_reference,
)
from reno_agents.web.deps import DB, require_roles
from reno_agents.web.templating import render

# The reference upload takes a CSV up to MAX_UPLOAD_BYTES; the rest of the body is the multipart
# framing. A file between the limit and this cap gets a clear message; anything bigger is a 413.
UPLOAD_BODY_BYTES = MAX_UPLOAD_BYTES + 512 * 1024
MAX_SHOWN_ERRORS = 500
OUTBOX_LIMIT = 200

router = APIRouter(prefix="/admin")
# Only the upload routes take big bodies; every other admin route keeps the 1 MiB default.
_uploads = APIRouter(max_body_size=UPLOAD_BODY_BYTES)

AdminUser = Depends(require_roles("admin"))

NOTICES = {
    "created": "User created.",
    "roles": "Roles saved.",
    "deactivated": "User deactivated and signed out everywhere.",
    "reactivated": "User reactivated. They can sign in again.",
    "password": "Password changed. The user was signed out everywhere.",
    "uploaded-inventory": "Inventory file uploaded and now in use.",
    "uploaded-labor": "Labor-rates file uploaded and now in use.",
    "activated": "Upload activated. It is in use now.",
    "retried": "Message queued to send again.",
    "retried-all": "Failed messages queued to send again.",
}

ROLE_LABELS = {
    "field_inspector": "Field inspector",
    "pm": "Project manager",
    "asset_manager": "Asset manager",
    "qa_reviewer": "QA reviewer",
    "leasing": "Leasing",
    "admin": "Admin",
}
KIND_LABELS = {"inventory": "Inventory", "labor": "Labor rates"}
OUTBOX_STATUSES = ("failed", "pending", "sent")


def _roles(raw: list[str]) -> list[str]:
    roles = [r for r in raw if r]
    if not roles:
        raise ValueError("choose at least one role")
    return roles


def _done(path: str, notice: str) -> Response:
    return RedirectResponse(f"{path}?notice={notice}", status_code=303)


def _page(request: Request, template: str, section: str, context: dict[str, Any]) -> Response:
    notice = request.query_params.get("notice", "")
    base = {"section": section, "notice": NOTICES.get(notice)}
    return render(request, template, {**base, **context})


# --- Users -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class UserRow:
    id: str
    email: str
    display_name: str
    roles: tuple[str, ...]
    active: bool
    locked: bool


def _user_rows(s: Session) -> list[UserRow]:
    now = utcnow()
    rows = s.scalars(select(User).order_by(func.lower(User.email)))
    return [
        UserRow(
            id=u.id,
            email=u.email,
            display_name=u.display_name,
            roles=tuple(u.roles) if isinstance(u.roles, list) else (),
            active=u.active,
            locked=u.locked_until is not None and u.locked_until > now,
        )
        for u in rows
    ]


@router.get("/users")
def users_page(request: Request, _: User = AdminUser, s: Session = DB) -> Response:
    context = {"users": _user_rows(s), "role_labels": ROLE_LABELS, "min_password": 12}
    return _page(request, "admin/users.html", "users", context)


@router.post("/users")
def create_user(
    email: str = Form(max_length=user_service.EMAIL_MAX + 20),
    display_name: str = Form(max_length=user_service.NAME_MAX + 20),
    roles: list[str] = Form(default=[]),
    password: str = Form(default="", max_length=MAX_CHARS * 4),
    _: User = AdminUser,
    s: Session = DB,
) -> Response:
    check_password_rule(password)  # create_user accepts no password at all; the form needs one
    user_service.create_user(
        s, email=email, display_name=display_name, roles=_roles(roles), password=password
    )
    return _done("/admin/users", "created")


@router.post("/users/{user_id}/roles")
def set_roles(
    user_id: str,
    roles: list[str] = Form(default=[]),
    actor: User = AdminUser,
    s: Session = DB,
) -> Response:
    user_service.set_roles(s, user_id, _roles(roles), actor_id=actor.id)
    return _done("/admin/users", "roles")


@router.post("/users/{user_id}/deactivate")
def deactivate(user_id: str, actor: User = AdminUser, s: Session = DB) -> Response:
    user_service.deactivate(s, user_id, actor_id=actor.id)
    return _done("/admin/users", "deactivated")


@router.post("/users/{user_id}/reactivate")
def reactivate(user_id: str, actor: User = AdminUser, s: Session = DB) -> Response:
    user_service.reactivate(s, user_id, actor_id=actor.id)
    return _done("/admin/users", "reactivated")


@router.post("/users/{user_id}/password")
def set_password(
    user_id: str,
    password: str = Form(max_length=MAX_CHARS * 4),
    _: User = AdminUser,
    s: Session = DB,
) -> Response:
    user_service.set_password(s, user_id, password)
    return _done("/admin/users", "password")


# --- Settings (read-only) ----------------------------------------------------------------------


@dataclass(frozen=True)
class Setting:
    name: str  # the environment variable
    value: str
    masked: bool = False


def _plain(value: object) -> str:
    if isinstance(value, (set, frozenset)):
        return ", ".join(sorted(str(v) for v in value)) or "none"
    if value is None:
        return "not set"
    return str(value)


def _marker(value: object) -> str:
    """Secrets and the SMTP user: only whether they are set, never any of the text."""
    return "set (hidden)" if value is not None else "not set"


def _database(settings: Settings) -> str:
    url = make_url(settings.database_url)
    if url.get_backend_name() == "sqlite":
        name = PurePath(url.database).name if url.database else "in memory"
        return f"sqlite: {name}"  # the file name only, not where it lives
    return f"{url.get_backend_name()} (host and credentials hidden)"


def _public_url(value: str) -> str:
    """The configured URL without any user name or password typed into it."""
    parts = urlsplit(value)
    if parts.username is None and parts.password is None:
        return value
    host = parts.hostname or ""
    return parts._replace(netloc=f"{host}:{parts.port}" if parts.port else host).geturl()


def effective_settings(settings: Settings) -> list[tuple[str, list[Setting]]]:
    """The settings in force, in groups. Secrets show only as set or not set."""

    def plain(name: str, value: object) -> Setting:
        return Setting(f"RENO_{name.upper()}", _plain(value))

    def hidden(name: str, value: object) -> Setting:
        return Setting(f"RENO_{name.upper()}", _marker(value), masked=True)

    return [
        (
            "Models and video",
            [
                plain(n, getattr(settings, n))
                for n in (
                    "assessor_model",
                    "planner_model",
                    "coordinator_model",
                    "qa_model",
                    "video_mode",
                    "native_video_max_mb",
                )
            ],
        ),
        (
            "Money, thresholds and alerts",
            [
                plain(n, getattr(settings, n))
                for n in (
                    "currency",
                    "approval_threshold",
                    "preferred_grade",
                    "change_request_pct",
                    "low_confidence_threshold",
                    "blocked_alert_days",
                    "slip_alert_days",
                    "overspend_alert_pct",
                    "qa_deviation_pct",
                )
            ],
        ),
        (
            "Schedule",
            [
                plain(n, getattr(settings, n))
                for n in ("timezone", "daily_run_hour", "hours_per_day", "workdays", "holidays")
            ],
        ),
        (
            "Media limits and jobs",
            [
                plain(n, getattr(settings, n))
                for n in (
                    "max_photo_mb",
                    "max_video_mb",
                    "max_items_per_upload",
                    "frame_interval_s",
                    "max_frames_per_video",
                    "batch_max_items",
                    "batch_max_mb",
                    "job_max_attempts",
                    "job_stale_after_s",
                    "job_heartbeat_s",
                    "outbox_max_attempts",
                )
            ],
        ),
        (
            "Storage and reference data",
            [
                Setting("RENO_DATABASE_URL", _database(settings)),
                plain("media_backend", settings.media_backend),
                plain("media_root", settings.media_root),
                plain("gcs_bucket", settings.gcs_bucket),
                plain("inventory_csv", settings.inventory_csv),
                plain("labor_csv", settings.labor_csv),
                plain("tier_rules_path", settings.tier_rules_path),
                plain("max_media_per_unit_phase", settings.max_media_per_unit_phase),
                plain("max_batches_per_run", settings.max_batches_per_run),
            ],
        ),
        (
            "Web, sign-in and email",
            [
                plain("app_env", settings.app_env),
                plain("web_host", settings.web_host or "default (loopback in dev, all in prod)"),
                plain("public_url", _public_url(settings.public_url)),
                plain("session_max_age_s", settings.session_max_age_s),
                plain("login_max_failures", settings.login_max_failures),
                plain("login_lockout_s", settings.login_lockout_s),
                plain("smtp_host", settings.smtp_host),
                plain("smtp_port", settings.smtp_port),
                plain("smtp_from", settings.smtp_from),
                plain("smtp_starttls", settings.smtp_starttls),
                hidden("smtp_user", settings.smtp_user),
                hidden("smtp_password", settings.smtp_password),
                hidden("cron_token", settings.cron_token),
                Setting(
                    "RENO_SECRET_KEY",
                    "not set: a random key per start, so sessions end on restart"
                    if DEFAULT_SECRET_KEY in settings.secret_key.get_secret_value().casefold()
                    else "set (hidden)",
                    masked=True,
                ),
            ],
        ),
    ]


@router.get("/settings")
def settings_page(request: Request, _: User = AdminUser) -> Response:
    groups = effective_settings(request.app.state.settings)
    return _page(request, "admin/settings.html", "settings", {"groups": groups})


# --- Reference data (inventory and labor CSV uploads) ------------------------------------------


@dataclass(frozen=True)
class UploadRow:
    id: str
    created_at: datetime
    row_count: int
    sha_short: str
    uploaded_by: str
    active: bool


def _kind(kind: str) -> Kind:
    if kind not in KINDS:
        raise LookupError("no such kind")
    return kind


def _reference_context(s: Session) -> dict[str, Any]:
    histories = {kind: reference_history(s, kind) for kind in KINDS}
    uploader_ids = {u.uploaded_by for rows in histories.values() for u in rows if u.uploaded_by}
    names = {u.id: u.email for u in s.scalars(select(User).where(User.id.in_(uploader_ids)))}
    sections = []
    for kind in KINDS:
        rows = [
            UploadRow(
                id=u.id,
                created_at=u.created_at,
                row_count=u.row_count,
                sha_short=u.sha256[:12],
                uploaded_by=names.get(u.uploaded_by or "", "unknown"),
                active=u.active,
            )
            for u in histories[kind]
        ]
        sections.append(
            {
                "kind": kind,
                "label": KIND_LABELS[kind],
                "history": rows,
                "active": next((r for r in rows if r.active), None),
            }
        )
    return {
        "sections": sections,
        "max_mb": MAX_UPLOAD_BYTES // (1024 * 1024),
        "error_labels": KIND_LABELS,
        "errors": [],
        "error_kind": None,
        "error_message": None,
    }


@router.get("/reference")
def reference_page(request: Request, _: User = AdminUser, s: Session = DB) -> Response:
    return _page(request, "admin/reference.html", "reference", _reference_context(s))


def _clip(text: str | None, limit: int) -> str | None:
    if text is None or len(text) <= limit:
        return text
    return text[:limit] + "…"


def _upload_failed(
    request: Request, s: Session, kind: str, errors: list[RowError], message: str | None = None
) -> Response:
    context = _reference_context(s)
    # A cell's text can be megabytes; show enough to find it (the page escapes it).
    shown = [
        replace(e, message=_clip(e.message, 300) or "", field=_clip(e.field, 80))
        for e in errors[:MAX_SHOWN_ERRORS]
    ]
    context.update(errors=shown, error_kind=kind, error_message=message)
    return render(
        request,
        "admin/reference.html",
        {"section": "reference", "notice": None, **context},
        status_code=422,
    )


async def _uploaded_file(request: Request, _: User = AdminUser) -> AsyncIterator[UploadFile | None]:
    """The ``file`` part of a multipart body, read only after the CSRF and role checks.

    Declaring ``File()`` on the route would make FastAPI parse (and spool) up to 5 MB before any
    dependency runs, so an anonymous caller could make the server do that work.
    """
    # The role check has just read the database, which on SQLite starts a transaction that owns
    # the write lock: let go before waiting on a body that a slow client may drip for seconds.
    request.state.db_session.rollback()
    form = await request.form()
    try:
        part = form.get("file")
        yield part if isinstance(part, UploadFile) else None
    finally:
        await form.close()  # drop the spooled temp file now, not at garbage collection


@_uploads.post("/reference/{kind}")
def upload_csv(
    request: Request,
    kind: str,
    file: UploadFile | None = Depends(_uploaded_file),
    actor: User = AdminUser,
    s: Session = DB,
) -> Response:
    kind = _kind(kind)
    if file is None:
        return _upload_failed(request, s, kind, [], "Choose a CSV file first.")
    raw = file.file.read(MAX_UPLOAD_BYTES + 1)  # never more than the limit plus one byte
    if len(raw) > MAX_UPLOAD_BYTES:
        message = f"The file is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
        return _upload_failed(request, s, kind, [], message)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        message = "The file is not valid UTF-8 text. Save it as CSV (UTF-8) and try again."
        return _upload_failed(request, s, kind, [], message)
    result = upload_reference(
        s,
        kind,
        text,
        actor_id=actor.id,
        settings=request.app.state.settings,
    )
    if result.errors:
        return _upload_failed(request, s, kind, result.errors)
    return _done("/admin/reference", f"uploaded-{kind}")


@router.post("/reference/uploads/{upload_id}/activate")
def activate(
    request: Request, upload_id: str, actor: User = AdminUser, s: Session = DB
) -> Response:
    activate_upload(s, upload_id, actor_id=actor.id, settings=request.app.state.settings)
    return _done("/admin/reference", "activated")


# --- Outbox ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class OutboxRow:
    id: str
    to: str
    subject: str
    status: str
    attempts: int
    last_error: str
    created_at: datetime


@router.get("/outbox")
def outbox_page(
    request: Request,
    status: Literal["failed", "pending", "sent"] = "failed",
    _: User = AdminUser,
    s: Session = DB,
) -> Response:
    counts = dict(s.execute(select(Outbox.status, func.count()).group_by(Outbox.status)).all())
    rows = s.scalars(
        select(Outbox)
        .where(Outbox.status == status)
        .order_by(Outbox.created_at.desc(), Outbox.id.desc())
        .limit(OUTBOX_LIMIT)
    )
    messages = [
        OutboxRow(
            id=m.id,
            to=", ".join(m.to) if isinstance(m.to, list) else "",
            subject=m.subject,
            status=m.status,
            attempts=m.attempts,
            last_error=m.last_error or "",
            created_at=m.created_at,
        )
        for m in rows
    ]
    context = {
        "status": status,
        "statuses": [(name, counts.get(name, 0)) for name in OUTBOX_STATUSES],
        "failed_count": counts.get("failed", 0),
        "messages": messages,
        "limit": OUTBOX_LIMIT,
    }
    return _page(request, "admin/outbox.html", "outbox", context)


@router.post("/outbox/retry-all")
def retry_all(_: User = AdminUser, s: Session = DB) -> Response:
    requeue_failed(s)
    return _done("/admin/outbox", "retried-all")


@router.post("/outbox/{outbox_id}/retry")
def retry_one(outbox_id: str, _: User = AdminUser, s: Session = DB) -> Response:
    if s.get(Outbox, outbox_id) is None:
        raise LookupError("no such message")
    if requeue_failed(s, [outbox_id]) != 1:
        raise GuardFailed(["This message is no longer failed. Reload the list."])
    return _done("/admin/outbox", "retried")


router.include_router(_uploads)
