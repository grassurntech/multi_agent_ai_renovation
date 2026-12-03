"""``reno-admin``: account tasks from the shell, for the first admin and for lost passwords.

    reno-admin create-admin --email E --name N [--password-stdin]
    reno-admin set-password --email E [--password-stdin]

The password is read with ``getpass`` (asked twice), or as one line from stdin with
``--password-stdin``. It is never taken as an argument, so it can't land in shell history.
The database must be migrated first (``alembic upgrade head``).
"""

import argparse
import getpass
import sys
from collections.abc import Sequence

from sqlalchemy import func, inspect, select
from sqlalchemy.exc import SQLAlchemyError

from reno_agents.config import Settings, SettingsError, get_settings
from reno_agents.db.base import make_engine, make_session_factory
from reno_agents.db.models import User
from reno_agents.passwords import check_password_rule
from reno_agents.services.users import create_user, lookup_email, set_password


class CliError(Exception):
    """A one-line message for stderr; exit code 1."""


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="reno-admin", description="Reno Agents account tasks.")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create-admin", help="create a user with the admin role")
    create.add_argument("--email", required=True)
    create.add_argument("--name", required=True)
    create.add_argument("--password-stdin", action="store_true", help="read one line from stdin")
    reset = sub.add_parser("set-password", help="set a user's password (ends their sessions)")
    reset.add_argument("--email", required=True)
    reset.add_argument("--password-stdin", action="store_true", help="read one line from stdin")
    return parser


def _read_password(from_stdin: bool) -> str:
    if from_stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = getpass.getpass("New password: ")
        if getpass.getpass("Repeat it: ") != password:
            raise CliError("the passwords do not match")
    try:
        check_password_rule(password)
    except ValueError as exc:
        raise CliError(str(exc)) from exc
    return password


def _run(args: argparse.Namespace, settings: Settings) -> str:
    engine = make_engine(settings.effective_database_url)
    try:
        if not inspect(engine.execution_options(sqlite_begin="lazy")).has_table("users"):
            raise CliError("the database has no tables yet: run `uv run alembic upgrade head`")
        password = _read_password(args.password_stdin)
        with make_session_factory(engine)() as s:
            if args.command == "create-admin":
                try:
                    user = create_user(
                        s, email=args.email, display_name=args.name, roles=["admin"],
                        password=password,
                    )  # fmt: skip
                except ValueError as exc:
                    raise CliError(str(exc)) from exc
                s.commit()
                return f"created admin {user.email}"
            try:
                address = lookup_email(args.email)
            except ValueError as exc:
                raise CliError(str(exc)) from exc
            user_row = s.scalar(select(User).where(func.lower(User.email) == address))
            if user_row is None:
                raise CliError(f"no user with email {address}")
            set_password(s, user_row.id, password)
            s.commit()
            return f"password set for {address}; their sessions have ended"
    finally:
        engine.dispose()


def main(argv: Sequence[str] | None = None, *, settings: Settings | None = None) -> int:
    """Run one command. Returns the exit code (0 ok, 1 error); bad usage exits with 2."""
    args = _parser().parse_args(argv)
    try:
        print(_run(args, settings or get_settings()))
    except SettingsError as exc:  # names and reasons only: a value can be a secret
        print(f"reno-admin: settings: {exc}", file=sys.stderr)
        return 1
    except CliError as exc:
        print(f"reno-admin: {exc}", file=sys.stderr)
        return 1
    except SQLAlchemyError as exc:  # no traceback: it could carry statement details
        print(
            f"reno-admin: database error ({type(exc).__name__}); nothing changed", file=sys.stderr
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
