"""``reno-admin``: create the first admin and reset passwords from the shell.

Named ``test_admin_cli.py`` (not ``test_cli.py``) because ``tests/cli/test_cli.py`` (Task 7A) would
clash: test folders have no ``__init__.py``, so basenames must be unique.
"""

import io
from pathlib import Path

import pytest
from sqlalchemy import select

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import User
from reno_agents.passwords import verify_password
from reno_agents.web.cli import main

PW = "a long admin passphrase"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    url = f"sqlite:///{tmp_path / 'cli.db'}"
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    engine.dispose()
    return Settings(database_url=url)


def _users(settings: Settings) -> list[User]:
    engine = make_engine(settings.database_url)
    try:
        with make_session_factory(engine)() as s:
            return list(s.scalars(select(User)))
    finally:
        engine.dispose()


def _stdin(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(text))


def test_create_admin_cli_reads_password_from_stdin(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stdin(monkeypatch, PW + "\n")
    argv = ["create-admin", "--email", "Admin@Example.com", "--name", "Ada", "--password-stdin"]
    assert main(argv, settings=settings) == 0
    [user] = _users(settings)
    assert (user.email, user.display_name, user.roles) == ("admin@example.com", "Ada", ["admin"])
    assert verify_password(PW, user.password_hash)
    out = capsys.readouterr()
    assert PW not in out.out + out.err
    assert "admin@example.com" in out.out


def test_create_admin_prompts_twice_without_stdin_flag(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = iter([PW, PW])
    monkeypatch.setattr("reno_agents.web.cli.getpass.getpass", lambda prompt="": next(answers))
    assert main(["create-admin", "--email", "a@example.com", "--name", "A"], settings=settings) == 0
    assert verify_password(PW, _users(settings)[0].password_hash)


def test_create_admin_mismatched_confirmation_fails(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answers = iter([PW, PW + "x"])
    monkeypatch.setattr("reno_agents.web.cli.getpass.getpass", lambda prompt="": next(answers))
    assert main(["create-admin", "--email", "a@example.com", "--name", "A"], settings=settings) == 1
    assert "do not match" in capsys.readouterr().err
    assert _users(settings) == []


@pytest.mark.parametrize("password", ["short\n", "\n", ""])
def test_create_admin_refuses_short_password(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password: str,
) -> None:
    _stdin(monkeypatch, password)
    argv = ["create-admin", "--email", "a@example.com", "--name", "A", "--password-stdin"]
    assert main(argv, settings=settings) == 1
    assert "12" in capsys.readouterr().err
    assert _users(settings) == []


def test_create_admin_duplicate_email_fails(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["create-admin", "--email", "a@example.com", "--name", "A", "--password-stdin"]
    _stdin(monkeypatch, PW)
    assert main(argv, settings=settings) == 0
    _stdin(monkeypatch, PW)
    assert main(argv, settings=settings) == 1
    assert "already" in capsys.readouterr().err
    assert len(_users(settings)) == 1


def test_set_password_cli(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    _stdin(monkeypatch, PW)
    main(["create-admin", "--email", "a@example.com", "--name", "A", "--password-stdin"],
         settings=settings)  # fmt: skip
    _stdin(monkeypatch, "an entirely new passphrase\n")
    assert main(["set-password", "--email", "A@example.com", "--password-stdin"],
                settings=settings) == 0  # fmt: skip
    [user] = _users(settings)
    assert verify_password("an entirely new passphrase", user.password_hash)
    assert user.session_epoch == 1


def test_set_password_unknown_email(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stdin(monkeypatch, PW)
    argv = ["set-password", "--email", "nobody@example.com", "--password-stdin"]
    assert main(argv, settings=settings) == 1
    assert "no user" in capsys.readouterr().err


def test_missing_tables_give_a_clear_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'empty.db'}")
    _stdin(monkeypatch, PW)
    argv = ["create-admin", "--email", "a@example.com", "--name", "A", "--password-stdin"]
    assert main(argv, settings=settings) == 1
    assert "alembic upgrade head" in capsys.readouterr().err


def test_no_command_prints_usage(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main([])
    assert exc.value.code == 2
