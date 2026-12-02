"""``reno``: run the agents from the command line, with no web app (agent-first CLI).

    reno init
    reno unit create CODE --label L [--bedrooms N --bathrooms N --sq-ft N]
    reno media add CODE FILE... --phase before|progress|after [--room ROOM]
    reno assess CODE
    reno plan CODE
    reno show CODE
    reno demo [--photos DIR] [--fake]

Each command opens a session, calls the Phase 2 service directly (a CLI process is not a web
request, so calling a model here is fine), commits, and prints a table, or JSON with ``--json``.
An error is one line on stderr with exit code 1 (``--debug`` adds the traceback). A missing
model key exits with code 2, as does bad usage.
"""

import argparse
import json
import logging
import re
import shlex
import shutil
import sys
import traceback
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from google.adk.models.base_llm import BaseLlm
from pydantic import ValidationError
from sqlalchemy import Engine, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

import reno_agents.db
from reno_agents.calc.money import to_money
from reno_agents.cli.demo import (
    DEMO_DIR,
    DEMO_MARKER,
    DEMO_UNIT_CODE,
    FAKE_LABEL,
    fake_models,
    missing_key_vars,
    photos_in,
    write_sample_photos,
)
from reno_agents.config import Settings, get_settings
from reno_agents.db.base import make_engine, make_session_factory
from reno_agents.db.models import Issue, IssueEvidence, Media, ScopeLine, Unit
from reno_agents.domain.enums import Tier
from reno_agents.media import MB, MediaRejected
from reno_agents.media.factory import make_store
from reno_agents.media.intake import PHASES, ROOMS, detect_mime, ingest_file, normalize_room
from reno_agents.media.store import MediaStore
from reno_agents.services.assessment import run_assessment
from reno_agents.services.planning import run_planning
from reno_agents.services.reference_admin import active_reference
from reno_agents.services.units import create_unit
from reno_agents.timeutil import local_today

MIGRATIONS = Path(reno_agents.db.__file__).resolve().parent / "migrations"
TIERS = tuple(t.value for t in Tier)  # high, medium, low
SHORT_ID = 8
_CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")
LABEL_MAX = 120


class CliError(Exception):
    """A one-line message for stderr; exit code 1."""


class MissingKey(Exception):
    """A model key variable isn't set; exit code 2."""


# --- argument parsing ---------------------------------------------------------------------------


def _code(value: str) -> str:
    if not _CODE.fullmatch(value):
        raise argparse.ArgumentTypeError(
            "a unit code is 1-40 letters, digits, '.', '_' or '-', starting with a letter or digit"
        )
    return value


def _label(value: str) -> str:
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())
    if not text or len(text) > LABEL_MAX:
        raise argparse.ArgumentTypeError(f"a label is 1-{LABEL_MAX} printable characters")
    return text


def _count(low: int, high: int) -> Callable[[str], int]:
    def parse(value: str) -> int:
        if not value.isascii() or not value.isdigit() or not low <= int(value) <= high:
            raise argparse.ArgumentTypeError(f"must be a whole number from {low} to {high}")
        return int(value)

    return parse


def _bathrooms(value: str) -> Decimal:
    try:
        number = Decimal(value) if value.isascii() else None
    except InvalidOperation:
        number = None
    if number is None or not number.is_finite() or not 0 <= number <= 50:
        raise argparse.ArgumentTypeError("must be a number from 0 to 50, such as 1.5")
    if number != number.quantize(Decimal("0.5")):
        raise argparse.ArgumentTypeError("must be a whole or half number, such as 1.5")
    return number


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="print JSON instead of a table")
    common.add_argument("--debug", action="store_true", help="show a traceback on error")

    parser = argparse.ArgumentParser(
        prog="reno",
        description="Run the Reno agents from the command line: create a unit, add photos, "
        "assess and plan. Settings come from RENO_* environment variables.",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    init = sub.add_parser(
        "init", parents=[common], help="create or migrate the database and check the setup"
    )
    init.set_defaults(handler=_cmd_init)

    unit = sub.add_parser("unit", help="units").add_subparsers(
        dest="unit_command", required=True, metavar="ACTION"
    )
    create = unit.add_parser("create", parents=[common], help="add a unit in stage draft")
    create.add_argument("code", type=_code)
    create.add_argument("--label", required=True, type=_label)
    create.add_argument("--bedrooms", type=_count(0, 50))
    create.add_argument("--bathrooms", type=_bathrooms)
    create.add_argument("--sq-ft", dest="sq_ft", type=_count(1, 1_000_000))
    create.set_defaults(handler=_cmd_unit_create)

    media = sub.add_parser("media", help="photos and videos").add_subparsers(
        dest="media_command", required=True, metavar="ACTION"
    )
    add = media.add_parser("add", parents=[common], help="add photos or videos to a unit")
    add.add_argument("code")
    add.add_argument("files", nargs="+", type=Path, metavar="FILE")
    add.add_argument("--phase", required=True, choices=sorted(PHASES))
    add.add_argument(
        "--room",
        help="room for every file; one of "
        + ", ".join(ROOMS)
        + " (anything else is stored as Other)",
    )
    add.set_defaults(handler=_cmd_media_add)

    assess = sub.add_parser(
        "assess", parents=[common], help="run the Assessor on the unit's before media"
    )
    assess.add_argument("code")
    assess.set_defaults(handler=_cmd_assess)

    plan = sub.add_parser("plan", parents=[common], help="run the Planner on the unit's issues")
    plan.add_argument("code")
    plan.set_defaults(handler=_cmd_plan)

    show = sub.add_parser("show", parents=[common], help="print a unit, its issues and lines")
    show.add_argument("code")
    show.set_defaults(handler=_cmd_show)

    demo = sub.add_parser(
        "demo",
        parents=[common],
        help="run create, add, assess and plan on a throwaway database",
    )
    demo.add_argument(
        "--photos", type=Path, metavar="DIR", help="your own photos (default: sample photos)"
    )
    demo.add_argument(
        "--fake", action="store_true", help="use a canned offline model: no key, no cost"
    )
    demo.set_defaults(handler=_cmd_demo)
    return parser


# --- entry point --------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None, *, settings: Settings | None = None) -> int:
    """Run one ``reno`` command and return its exit code: 0 ok, 1 error, 2 usage or missing key."""
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:  # --help (0) or bad usage (2): argparse has printed why
        return exc.code if isinstance(exc.code, int) else 2
    handler: Callable[[argparse.Namespace, Settings], int] = args.handler
    try:
        try:
            active = settings or get_settings()
        except ValidationError as exc:  # never echo the values: they can be secrets
            raise CliError(f"settings: {_validation_problems(exc, 'RENO_')}") from None
        with _quiet_libraries(args.debug):
            return handler(args, active)
    except MissingKey as exc:
        print(f"reno: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("reno: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        if args.debug:
            traceback.print_exc()
        print(f"reno: error: {_error_text(exc)}", file=sys.stderr)
        return 1


# Loggers of the model stack. ADK logs a failed model call with its own traceback before the
# error reaches ``main``; that would break "one line, no traceback unless --debug".
NOISY_LOGGERS = ("google_adk", "google_genai", "google", "litellm", "LiteLLM", "httpx", "httpcore")


@contextmanager
def _quiet_libraries(debug: bool) -> Iterator[None]:
    if debug:
        yield
        return
    saved = [(name, logging.getLogger(name).level) for name in NOISY_LOGGERS]
    for name, _ in saved:
        logging.getLogger(name).setLevel(logging.CRITICAL)
    try:
        yield
    finally:
        for name, level in saved:
            logging.getLogger(name).setLevel(level)


def _validation_problems(exc: ValidationError, prefix: str = "") -> str:
    """``FIELD: reason`` for each problem, never the offending value (it may be a secret)."""
    problems = []
    for err in exc.errors(include_input=False, include_url=False, include_context=False):
        field = ".".join(str(part) for part in err["loc"])
        reason = _one_line(err["msg"]).removeprefix("Value error, ")
        if not field:  # a cross-field check: its message names the variables itself
            problems.append(reason)
            continue
        problems.append(f"{prefix}{field.upper() if prefix else field}: {reason}")
    return "; ".join(problems)


def _error_text(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return _validation_problems(exc)
    if isinstance(exc, SQLAlchemyError):
        # The statement is left out: only the driver's own reason.
        reason = getattr(exc, "orig", None)
        detail = f": {_one_line(str(reason))}" if reason is not None else ""
        return f"database error ({type(exc).__name__}){detail}; nothing was saved"
    if isinstance(exc, KeyError) and exc.args:
        return _one_line(str(exc.args[0]))
    return _one_line(str(exc)) or type(exc).__name__


def _one_line(text: str) -> str:
    """Several lines (a ReferenceError lists one row error per line) joined with "; "."""
    lines = [" ".join(line.split()) for line in text.splitlines()]
    lines = [line for line in lines if line]
    if not lines:
        return ""
    head, rest = lines[0], lines[1:]
    if not rest:
        return head
    return f"{head} {'; '.join(rest)}" if head.endswith(":") else "; ".join(lines)


# --- database -----------------------------------------------------------------------------------


def _alembic_config(url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))  # configparser escaping
    return cfg


def _head(url: str) -> str | None:
    return ScriptDirectory.from_config(_alembic_config(url)).get_current_head()


def _migrate(url: str) -> str | None:
    """``alembic upgrade head`` on ``url``; returns the revision the database is now at."""
    command.upgrade(_alembic_config(url), "head")
    return _head(url)


def _check_schema(engine: Engine, url: str) -> None:
    with engine.connect() as conn:
        current = MigrationContext.configure(conn).get_current_revision()
    if current is None:
        raise CliError("the database has no tables yet: run `reno init` first")
    head = _head(url)
    if current != head:
        raise CliError(f"the database is at revision {current}, not {head}: run `reno init`")


def _sqlite_file(url: str) -> Path | None:
    parsed = make_url(url)
    name = parsed.database
    if parsed.get_backend_name() != "sqlite" or not name or name == ":memory:":
        return None
    return None if name.startswith("file:") else Path(name)


@contextmanager
def _database(settings: Settings) -> Iterator[sessionmaker[Session]]:
    """A session factory on the configured database, which must be migrated already."""
    url = settings.effective_database_url
    path = _sqlite_file(url)
    if path is not None and not path.exists():
        raise CliError(f"no database at {path}: run `reno init` first")
    engine = make_engine(url)
    try:
        _check_schema(engine, url)
        # Lazy: a command may sit in a model call; it must not hold SQLite's write lock meanwhile.
        yield make_session_factory(engine, lazy=True)
    finally:
        engine.dispose()


def _unit_by_code(s: Session, code: str) -> Unit:
    unit = s.scalar(select(Unit).where(Unit.code == code))
    if unit is None:
        raise CliError(f"unit {code!r} not found")
    return unit


def _require_keys(models: Iterable[str], *, hint: str = "") -> None:
    missing = missing_key_vars(models)
    if missing:
        names = " and ".join(missing)
        raise MissingKey(f"set {names} to call the configured models{hint}")


# --- JSON views ---------------------------------------------------------------------------------


def _qty(value: Decimal | None) -> str | None:
    """A quantity as plain text: ``Decimal("300.000000")`` → ``"300"``."""
    return None if value is None else format(value.normalize(), "f")


def _money(value: Decimal) -> str:
    return str(to_money(value))


def _unit_view(unit: Unit) -> dict[str, Any]:
    return {
        "id": unit.id,
        "code": unit.code,
        "label": unit.label,
        "stage": unit.stage,
        "bedrooms": unit.bedrooms,
        "bathrooms": _qty(unit.bathrooms),
        "sq_ft": unit.sq_ft,
    }


def _issue_views(s: Session, issues: Sequence[Issue]) -> list[dict[str, Any]]:
    ids = [i.id for i in issues]
    evidence: dict[str, list[dict[str, Any]]] = {i: [] for i in ids}
    rows = s.scalars(
        select(IssueEvidence)
        .where(IssueEvidence.issue_id.in_(ids))
        .order_by(IssueEvidence.media_id, IssueEvidence.ts_s, IssueEvidence.id)
    )
    for ev in rows:
        evidence[ev.issue_id].append({"media_id": ev.media_id, "ts_s": _qty(ev.ts_s)})
    return [
        {
            "id": i.id,
            "room": i.room,
            "category": i.category,
            "severity": i.severity,
            "description": i.description,
            "est_quantity": _qty(i.est_quantity),
            "confirmed_quantity": _qty(i.confirmed_quantity),
            "quantity_unit": i.quantity_unit,
            "confidence": i.confidence,
            "needs_review": i.needs_review,
            "removed": i.removed,
            "source": i.source,
            "evidence": evidence[i.id],
        }
        for i in issues
    ]


def _line_view(line: ScopeLine) -> dict[str, Any]:
    return {
        "id": line.id,
        "issue_id": line.issue_id,
        "tier": line.tier,
        "description": line.description,
        "status": line.status,
        "included": line.included,
        "substitution_group": line.substitution_group,
        "primary_sku": line.primary_sku,
        "fallback_skus": list(line.fallback_skus),
        "task_code": line.task_code,
        "measured_qty": _qty(line.measured_qty),
        "qty_unit": line.qty_unit,
        "purchase_qty": line.purchase_qty,
        "materials": _money(line.materials),
        "labor": _money(line.labor),
        "total": _money(line.total),
        "procurement_needed": line.procurement_needed,
        "procurement_note": line.procurement_note,
        "flags": list(line.flags),
    }


def _sorted_issues(issues: Iterable[Issue]) -> list[Issue]:
    return sorted(issues, key=lambda i: (i.created_at, i.id))


def _sorted_lines(lines: Iterable[ScopeLine]) -> list[ScopeLine]:
    rank = {tier: n for n, tier in enumerate(TIERS)}
    return sorted(lines, key=lambda ln: (rank.get(ln.tier, len(rank)), ln.created_at, ln.id))


def _totals(lines: Iterable[ScopeLine]) -> dict[str, str]:
    sums = dict.fromkeys(TIERS, Decimal("0"))
    for line in lines:
        if line.included and line.tier in sums:
            sums[line.tier] += line.total
    return {**{t: _money(v) for t, v in sums.items()}, "all": _money(sum(sums.values(), Decimal()))}


def _unit_issues(s: Session, unit_id: str) -> list[Issue]:
    return _sorted_issues(s.scalars(select(Issue).where(Issue.unit_id == unit_id)))


def _unit_lines(s: Session, unit_id: str) -> list[ScopeLine]:
    return _sorted_lines(s.scalars(select(ScopeLine).where(ScopeLine.unit_id == unit_id)))


def _show_view(s: Session, unit: Unit) -> dict[str, Any]:
    lines = _unit_lines(s, unit.id)
    return {
        "unit": _unit_view(unit),
        "issues": _issue_views(s, _unit_issues(s, unit.id)),
        "lines": [_line_view(ln) for ln in lines],
        "totals": _totals(lines),
    }


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


# --- tables -------------------------------------------------------------------------------------


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]], indent: str = "  ") -> str:
    widths = [len(h) for h in headers]
    for row in rows:
        widths = [max(w, len(cell)) for w, cell in zip(widths, row, strict=True)]
    out = []
    for row in (headers, *rows):
        out.append(indent + "  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)))
    return "\n".join(line.rstrip() for line in out)


def _plain(text: str) -> str:
    """``text`` with control characters written as escapes, so a file name can't drive the
    terminal (a name may hold ANSI sequences)."""
    return "".join(ch if ch.isprintable() else ch.encode("unicode_escape").decode() for ch in text)


def _shown(path: str | Path) -> str:
    """A path for the terminal: relative to the current folder when it is inside it."""
    try:
        return _plain(str(Path(path).absolute().relative_to(Path.cwd())))
    except ValueError:
        return _plain(str(path))


def _short(media_id: str) -> str:
    return media_id[:SHORT_ID]


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _issues_text(views: Sequence[dict[str, Any]]) -> str:
    if not views:
        return "  No issues."
    rows = []
    for n, v in enumerate(views, start=1):
        qty = v["confirmed_quantity"] or v["est_quantity"]
        evidence = ", ".join(
            _short(e["media_id"]) + (f"@{e['ts_s']}s" if e["ts_s"] is not None else "")
            for e in v["evidence"]
        )
        mark = " (removed)" if v["removed"] else (" (check)" if v["needs_review"] else "")
        rows.append(
            [
                str(n),
                v["room"],
                v["category"],
                v["severity"],
                f"{qty} {v['quantity_unit'] or ''}".strip() if qty else "-",
                f"{v['confidence']:.2f}{mark}",
                evidence or "-",
                _clip(v["description"], 60),
            ]
        )
    headers = ["#", "ROOM", "CATEGORY", "SEVERITY", "QTY", "CONF", "EVIDENCE", "DESCRIPTION"]
    note = (
        "\n  (check): confidence is low, so a person should confirm the issue."
        if any(v["needs_review"] and not v["removed"] for v in views)
        else ""
    )
    return _table(headers, rows) + note


def _lines_text(views: Sequence[dict[str, Any]], totals: dict[str, str], currency: str) -> str:
    if not views:
        return "  No scope lines."
    out = []
    for tier in TIERS:
        in_tier = [v for v in views if v["tier"] == tier]
        if not in_tier:
            continue
        out.append(f"  {tier.upper()} tier")
        for v in in_tier:
            out.append(f"    - {_clip(v['description'], 90)}")
            if v["procurement_needed"]:
                what = v["procurement_note"] or "no approved item fits"
                item = f"procurement needed ({_clip(what, 70)})"
            else:
                item = f"{v['substitution_group']} -> {v['primary_sku']} x{v['purchase_qty']}"
            labor = v["task_code"] or "no labor rate"
            out.append(f"      {item} | {labor} | {v['measured_qty']} {v['qty_unit']}")
            excluded = "" if v["included"] else " | not included"
            out.append(
                f"      materials {v['materials']} + labor {v['labor']} = {v['total']} {currency}"
                + excluded
            )
            if v["flags"]:
                out.append(f"      flags: {', '.join(v['flags'])}")
        out.append(f"    Tier total: {totals[tier]} {currency}")
    out.append(f"  Scope total: {totals['all']} {currency}")
    if any(v["procurement_needed"] and v["included"] for v in views):
        out.append("  Procurement-needed lines count as 0 until the PM adds a cost estimate.")
    return "\n".join(out)


def _unit_text(v: dict[str, Any]) -> str:
    facts = [
        f"{v['bedrooms']} bed" if v["bedrooms"] is not None else None,
        f"{v['bathrooms']} bath" if v["bathrooms"] is not None else None,
        f"{v['sq_ft']} sq ft" if v["sq_ft"] is not None else None,
    ]
    extra = ", ".join(f for f in facts if f)
    return f"Unit {v['code']} ({v['label']}{', ' + extra if extra else ''}): stage {v['stage']}"


# --- media --------------------------------------------------------------------------------------


@dataclass
class MediaReport:
    stored: list[dict[str, Any]] = field(default_factory=list)
    duplicates: list[dict[str, Any]] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)

    def view(self) -> dict[str, Any]:
        return {"stored": self.stored, "duplicates": self.duplicates, "rejected": self.rejected}

    def text(self) -> str:
        out = []
        if self.stored:
            rows = [[_shown(m["file"]), _short(m["media_id"]), m["kind"], m["room"] or "-"]
                    for m in self.stored]  # fmt: skip
            out.append(f"  Stored {len(self.stored)}:")
            out.append(_table(["FILE", "MEDIA", "KIND", "ROOM"], rows, indent="    "))
        if self.duplicates:
            out.append(f"  Already stored for this unit ({len(self.duplicates)}):")
            out += [f"    {_shown(m['file'])} = {_short(m['media_id'])}" for m in self.duplicates]
        if self.rejected:
            out.append(f"  Rejected ({len(self.rejected)}):")
            out += [f"    {_shown(r['file'])}: {r['reason']}" for r in self.rejected]
        return "\n".join(out) or "  No files."


def _read(path: Path, settings: Settings) -> bytes:
    """The file's bytes; ``MediaRejected`` for a missing, unreadable or clearly too large file."""
    try:
        size = path.stat().st_size
        if not path.is_file():
            raise MediaRejected("not a file")
    except FileNotFoundError:
        raise MediaRejected("file not found") from None
    except OSError as exc:
        raise MediaRejected(f"could not read the file ({exc.strerror or 'error'})") from None
    try:
        with path.open("rb") as handle:
            head = handle.read(16)
        if detect_mime(head) is None:
            return head  # not a photo or video: intake refuses it by type, so read no further
        limit_mb = max(settings.max_photo_mb, settings.max_video_mb)
        if size > limit_mb * MB:  # never read a file no limit allows; intake checks the exact one
            raise MediaRejected(f"file too large (limit {limit_mb} MB)")
        return path.read_bytes()
    except OSError as exc:
        raise MediaRejected(f"could not read the file ({exc.strerror or 'error'})") from None


def _add_media(
    s: Session,
    store: MediaStore,
    unit: Unit,
    files: Sequence[tuple[Path, str | None]],
    *,
    phase: str,
    settings: Settings,
) -> MediaReport:
    """Ingest each file on its own, so the report can say what became of every one."""
    if len(files) > settings.max_items_per_upload:
        raise CliError(
            f"too many files: at most {settings.max_items_per_upload} per upload, got {len(files)}"
        )
    known = set(s.scalars(select(Media.id).where(Media.unit_id == unit.id)))
    report = MediaReport()
    for path, room in files:
        name = str(path)
        try:
            media = ingest_file(
                s,
                store,
                unit_id=unit.id,
                filename=path.name,
                data=_read(path, settings),
                phase=phase,
                room=room,
                uploader_id=None,
                settings=settings,
            )
        except MediaRejected as exc:
            report.rejected.append({"file": name, "reason": exc.reason})
            continue
        if media.id in known:
            report.duplicates.append({"file": name, "media_id": media.id})
            continue
        known.add(media.id)
        report.stored.append(
            {"file": name, "media_id": media.id, "kind": media.kind, "room": media.room}
        )
    return report


# --- commands -----------------------------------------------------------------------------------


def _cmd_init(args: argparse.Namespace, settings: Settings) -> int:
    url = settings.effective_database_url
    revision = _migrate(url)
    make_store(settings)  # refuses a media backend this build can't serve
    media_root = settings.resolve(settings.media_root)
    if settings.media_backend == "local":
        media_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(url)
    try:
        with make_session_factory(engine)() as s:
            ref = active_reference(s, settings)
    finally:
        engine.dispose()
    today = local_today(settings)
    missing = missing_key_vars([settings.assessor_model, settings.planner_model])
    counts = {
        "approved_items": len(ref.catalog.active(today)),
        "substitution_groups": len(ref.catalog.groups(today)),
        "labor_rates": len(ref.labor),
    }
    view: dict[str, Any] = {
        "database": make_url(url).render_as_string(hide_password=True),
        "revision": revision,
        "media_root": str(media_root) if settings.media_backend == "local" else None,
        "reference": counts,
        "models": {"assessor": settings.assessor_model, "planner": settings.planner_model},
        "missing_keys": missing,
    }
    if args.json:
        _print_json(view)
        return 0
    key_line = (
        f"Model key: set {' and '.join(missing)} before `reno assess` and `reno plan` "
        "(or try `reno demo --fake`, which needs no key)."
        if missing
        else "Model key: set."
    )
    print(
        "\n".join(
            [
                f"Database: {view['database']} (revision {revision}, up to date)",
                f"Media: {view['media_root'] or 'Google Cloud Storage'}",
                f"Reference data: {counts['approved_items']} approved items in "
                f"{counts['substitution_groups']} groups, {counts['labor_rates']} labor rates",
                f"Models: assessor {settings.assessor_model}, planner {settings.planner_model}",
                key_line,
                "",
                "Next:",
                '  reno unit create UNIT-101 --label "Unit 101"',
                "  reno media add UNIT-101 path/to/photos/*.jpg --phase before --room Kitchen",
                "  reno assess UNIT-101",
                "  reno plan UNIT-101",
                "  reno show UNIT-101",
            ]
        )
    )
    return 0


def _create_unit(
    s: Session,
    code: str,
    label: str,
    *,
    bedrooms: int | None,
    bathrooms: Decimal | None,
    sq_ft: int | None,
) -> Unit:
    if s.scalar(select(Unit.id).where(Unit.code == code)) is not None:
        raise CliError(f"a unit with code {code!r} already exists")
    unit = create_unit(s, code=code, label=label)
    unit.bedrooms, unit.bathrooms, unit.sq_ft = bedrooms, bathrooms, sq_ft
    s.flush()
    return unit


def _cmd_unit_create(args: argparse.Namespace, settings: Settings) -> int:
    with _database(settings) as factory, factory() as s:
        try:
            unit = _create_unit(
                s, args.code, args.label,
                bedrooms=args.bedrooms, bathrooms=args.bathrooms, sq_ft=args.sq_ft,
            )  # fmt: skip
            s.commit()
        except IntegrityError:  # another process created the same code first
            raise CliError(f"a unit with code {args.code!r} already exists") from None
        view = _unit_view(unit)
    if args.json:
        _print_json(view)
    else:
        print(f"Created {_unit_text(view)}")
        print(f"Next: reno media add {args.code} FILE... --phase before --room ROOM")
    return 0


def _cmd_media_add(args: argparse.Namespace, settings: Settings) -> int:
    with _database(settings) as factory, factory() as s:
        unit = _unit_by_code(s, args.code)
        files = [(path, args.room) for path in args.files]
        report = _add_media(s, make_store(settings), unit, files, phase=args.phase,
                            settings=settings)  # fmt: skip
        s.commit()
    if args.json:
        _print_json(report.view())
    else:
        print(f"{args.code}, {args.phase} media:")
        print(report.text())
        room = normalize_room(args.room) if args.room else None
        if room is not None and room.casefold() != " ".join(args.room.split()).casefold():
            print(f"  Note: room {_plain(args.room)!r} is stored as {room!r}.")
            if room == "Other":
                print(f"  Rooms: {', '.join(ROOMS)}.")
    if not report.stored and not report.duplicates:
        print("reno: error: no file was stored", file=sys.stderr)
        return 1
    return 0


def _assess(s: Session, settings: Settings, unit: Unit) -> list[dict[str, Any]]:
    issues = run_assessment(s, make_store(settings), unit.id, settings=settings)
    s.commit()
    return _issue_views(s, _sorted_issues(issues))


def _plan(s: Session, settings: Settings, unit: Unit) -> list[ScopeLine]:
    ref = active_reference(s, settings)
    lines = run_planning(s, unit.id, settings=settings, ref=ref, today=local_today(settings))
    s.commit()
    return _sorted_lines(lines)


def _cmd_assess(args: argparse.Namespace, settings: Settings) -> int:
    _require_keys([settings.assessor_model])
    with _database(settings) as factory, factory() as s:
        unit = _unit_by_code(s, args.code)
        views = _assess(s, settings, unit)
        unit_view = _unit_view(unit)
    if args.json:
        _print_json({"unit": unit_view, "issues": views})
    else:
        print(f"{_unit_text(unit_view)}. The Assessor stored {len(views)} issue(s):")
        print(_issues_text(views))
        print(f"Next: reno plan {args.code}")
    return 0


def _cmd_plan(args: argparse.Namespace, settings: Settings) -> int:
    _require_keys([settings.planner_model])
    with _database(settings) as factory, factory() as s:
        unit = _unit_by_code(s, args.code)
        lines = _plan(s, settings, unit)
        views = [_line_view(ln) for ln in lines]
        totals = _totals(lines)
        unit_view = _unit_view(unit)
    if args.json:
        _print_json({"unit": unit_view, "lines": views, "totals": totals})
    else:
        print(f"{_unit_text(unit_view)}. The Planner proposed {len(views)} line(s):")
        print(_lines_text(views, totals, settings.currency))
    return 0


def _cmd_show(args: argparse.Namespace, settings: Settings) -> int:
    with _database(settings) as factory, factory() as s:
        view = _show_view(s, _unit_by_code(s, args.code))
    if args.json:
        _print_json(view)
    else:
        print(_unit_text(view["unit"]))
        print("Issues:")
        print(_issues_text(view["issues"]))
        print("Scope lines:")
        print(_lines_text(view["lines"], view["totals"], settings.currency))
    return 0


def _cmd_demo(args: argparse.Namespace, settings: Settings) -> int:
    models = [settings.assessor_model, settings.planner_model]
    if not args.fake:
        _require_keys(models, hint=", or run `reno demo --fake` to try it offline with no key")
    demo_dir = settings.resolve(DEMO_DIR).absolute()
    real_data = [
        p
        for p in (
            _sqlite_file(settings.effective_database_url),
            settings.resolve(settings.media_root),
        )
        if p is not None and p.resolve().is_relative_to(demo_dir.resolve())
    ]
    if real_data:
        raise CliError(
            f"RENO_DATABASE_URL or RENO_MEDIA_ROOT points inside {demo_dir}, "
            "which each demo run replaces"
        )
    photos: Path | None = args.photos
    files: list[tuple[Path, str | None]] | None = None
    if photos is not None:
        if not photos.is_dir():
            raise CliError(f"--photos {photos} is not a folder")
        if photos.resolve().is_relative_to(demo_dir.resolve()):
            raise CliError(f"--photos must be outside {demo_dir}, which each demo run replaces")
        # The previous demo's own files may sit under a --photos folder: never list them.
        demo_root = demo_dir.resolve()
        files = [
            (p, room) for p, room in photos_in(photos) if not p.resolve().is_relative_to(demo_root)
        ]
        if not files:
            raise CliError(f"no files in {photos}")
        if len(files) > settings.max_items_per_upload:
            raise CliError(
                f"too many files: at most {settings.max_items_per_upload} per upload, "
                f"got {len(files)}"
            )
    _reset_demo_dir(demo_dir)
    db_path = demo_dir / "demo.sqlite3"
    demo_settings = settings.model_copy(
        update={
            "database_url": f"sqlite:///{db_path}",
            "media_root": demo_dir / "media",
            "media_backend": "local",
        }
    )
    if files is None:
        files = write_sample_photos(demo_dir / "photos")

    url = demo_settings.effective_database_url
    _migrate(url)
    engine = make_engine(url)
    models_ctx: AbstractContextManager[BaseLlm | None] = (
        fake_models() if args.fake else nullcontext()
    )
    try:
        with make_session_factory(engine, lazy=True)() as s:
            unit = _create_unit(
                s, DEMO_UNIT_CODE, "Demo unit 101", bedrooms=2, bathrooms=Decimal("1"), sq_ft=850
            )
            s.commit()
            report = _add_media(s, make_store(demo_settings), unit, files, phase="before",
                                settings=demo_settings)  # fmt: skip
            s.commit()
            if not report.stored:
                raise CliError("none of the photos could be stored: " + _reasons(report))
            with models_ctx:
                issues = _assess(s, demo_settings, unit)
                lines = _plan(s, demo_settings, unit)
            view = _show_view(s, unit)
    finally:
        engine.dispose()

    if args.json:
        _print_json(
            {
                "fake_model": bool(args.fake),
                "database": str(db_path),
                "unit": view["unit"],
                "media": report.view(),
                "issues": view["issues"],
                "lines": view["lines"],
                "totals": view["totals"],
            }
        )
        return 0
    banner = (
        f"reno demo: {FAKE_LABEL}. Canned answers built from the photo ids: no model was called, "
        "nothing was billed, and the issues are not a real inspection."
        if args.fake
        else f"reno demo: real models (assessor {models[0]}, planner {models[1]})."
    )
    print(banner)
    print(f"Throwaway database: {_shown(db_path)}")
    print()
    print(f"1. Created {_unit_text(view['unit'] | {'stage': 'draft'})}")
    print(f"2. Added before photos ({'your folder' if photos else 'synthetic samples'}):")
    print(report.text())
    print(f"3. Assessor{' (' + FAKE_LABEL + ')' if args.fake else ''}: {len(issues)} issue(s)")
    print(_issues_text(issues))
    print(f"4. Planner{' (' + FAKE_LABEL + ')' if args.fake else ''}: {len(lines)} line(s)")
    print(_lines_text([_line_view(ln) for ln in lines], view["totals"], settings.currency))
    print()
    print(f"Unit {DEMO_UNIT_CODE} is now {view['unit']['stage']}: a PM would pick lines and submit")
    print("the scope for approval in the web app.")
    # A relative SQLite path joins RENO_BASE_DIR, so it only works when that is this folder.
    from_here = settings.base_dir.absolute() == Path.cwd()
    look_url = shlex.quote(f"sqlite:///{_shown(db_path) if from_here else db_path}")
    print(f"Look again: RENO_DATABASE_URL={look_url} uv run reno show {DEMO_UNIT_CODE}")
    if args.fake:
        print(
            "Run the real agents: set GOOGLE_API_KEY, then `uv run reno demo` "
            "(add `--photos DIR` for your own photos)."
        )
    return 0


def _is_demo_leftover(entry: Path) -> bool:
    """Something only ``reno demo`` makes: lets a folder from a build without the marker go."""
    return entry.name in {"media", "photos"} or entry.name.startswith("demo.sqlite3")


def _reset_demo_dir(demo_dir: Path) -> None:
    """Start the demo folder empty. Only a folder this command made (it holds the marker) is
    replaced; any other non-empty folder is left alone."""
    if demo_dir.is_symlink():
        raise CliError(f"{demo_dir} is a link; remove it so `reno demo` can make its own folder")
    if demo_dir.exists():
        ours = (demo_dir / DEMO_MARKER).is_file() or all(map(_is_demo_leftover, demo_dir.iterdir()))
        if not ours:
            raise CliError(
                f"{demo_dir} exists and was not created by `reno demo`; "
                "move it or delete it yourself"
            )
        shutil.rmtree(demo_dir)
    demo_dir.mkdir(parents=True, exist_ok=True)
    (demo_dir / DEMO_MARKER).write_text(
        "Made by `reno demo`. Each run replaces this whole folder.\n", encoding="utf-8"
    )


def _reasons(report: MediaReport) -> str:
    return "; ".join(f"{_plain(Path(r['file']).name)}: {r['reason']}" for r in report.rejected[:3])


if __name__ == "__main__":
    raise SystemExit(main())
