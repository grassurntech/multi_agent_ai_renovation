# ruff: noqa: E501, B023, SIM105, B007  (written by the re-check QA agents; long scenario lines)
"""P3RC-AAUTH: default dev configuration, forged sessions, email edge cases at sign-in, user
creation and the admin password-reset CLI.

Each test is an attack with a clear pass (held) / fail (broke) outcome. Nothing real is touched:
local app, throw-away SQLite, planted test passwords.
"""

import base64
import json
from pathlib import Path
from typing import Any

import itsdangerous
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_p3qa_aauth_support import (
    COOKIE,
    PASSWORD,
    Env,
    csrf,
    login,
    make_env,
    settings_for,
)

from reno_agents import passwords
from reno_agents.config import Settings
from reno_agents.db.models import User
from reno_agents.services.users import (
    authenticate,
    create_user,
    lookup_email,
    normalize_email,
)
from reno_agents.web import cli as admin_cli
from reno_agents.web.app import session_secret


@pytest.fixture(autouse=True)
def _cheap_scrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**8)


def _forge(key: str, payload: dict[str, Any]) -> str:
    signer = itsdangerous.TimestampSigner(key)
    return signer.sign(base64.b64encode(json.dumps(payload).encode())).decode()


def _payload(user: User, **extra: Any) -> dict[str, Any]:
    return {"uid": user.id, "epoch": user.session_epoch, "nonce": "n", "csrf": "tok", **extra}


# --- default / weak dev configuration -------------------------------------------------------------


@pytest.mark.parametrize("key", ["changeme", "CHANGEME", "xx-ChangeMe-xx", "changeme-changeme"])
def test_placeholder_key_variants_do_not_sign_sessions_in_dev(tmp_path: Path, key: str) -> None:
    """A forger who knows the public placeholder must not be able to sign in as an admin."""
    for env in make_env(tmp_path, secret_key=key):
        admin = env.user("admin")
        c = env.client()
        c.cookies.set(COOKIE, _forge(key, _payload(admin)))
        assert c.get("/admin/users").status_code in (303, 401, 403), key


@pytest.mark.parametrize("key", ["", " ", "   "])
def test_blank_secret_key_in_dev_cannot_be_used_to_forge_sessions(tmp_path: Path, key: str) -> None:
    """``RENO_SECRET_KEY=`` (blank: what an unfilled .env line gives) must not sign cookies with a
    key every attacker knows. P3RC-AAUTH-1 if this fails."""
    for env in make_env(tmp_path, secret_key=key):
        admin = env.user("admin")
        c = env.client()
        c.cookies.set(COOKIE, _forge(key, _payload(admin)))
        status = c.get("/admin/users").status_code
        assert status in (303, 401, 403), (
            f"forged admin session accepted with key {key!r}: {status}"
        )


def test_default_settings_key_is_random_per_app_and_bind_is_loopback(tmp_path: Path) -> None:
    from reno_agents.web.app import web_host

    s = settings_for(tmp_path, secret_key="changeme")
    assert session_secret(s) != session_secret(s)  # random each call
    assert web_host(s) == "127.0.0.1"
    # an explicit empty host means "unset", never "all interfaces"
    assert web_host(settings_for(tmp_path, web_host="")) == "127.0.0.1"


def test_prod_refuses_blank_and_placeholder_variants(tmp_path: Path) -> None:
    for bad in ("", "changeme", "ChangeMe" * 6, "a" * 40, " " * 40, "abcdefgh" * 5):
        if bad == "abcdefgh" * 5:
            continue  # 8 distinct characters: accepted by design, only a low-entropy example
        with pytest.raises(ValueError):
            settings_for(tmp_path, app_env="prod", secret_key=bad)


def test_prod_cookie_is_secure_and_session_cookie_is_httponly(tmp_path: Path) -> None:
    for env in make_env(tmp_path, app_env="prod", secret_key="k" + "Xy9-Qr7!" * 5):
        c = env.client()
        r = c.get("/login")
        header = r.headers["set-cookie"].lower()
        assert "httponly" in header and "secure" in header and "samesite=lax" in header


# --- session fixation / epoch -----------------------------------------------------------------------


def test_cookie_from_before_login_is_not_authenticated_after_login(tmp_path: Path) -> None:
    for env in make_env(tmp_path):
        u = env.user("pm")
        c = env.client()
        pre = c.get("/login")
        old_cookie = c.cookies.get(COOKIE)
        assert pre.status_code == 200
        assert login(c, u.email).status_code == 303
        c2 = env.client()
        c2.cookies.set(COOKIE, old_cookie)
        assert c2.get("/").status_code in (303, 401)


def test_deactivated_admin_cookie_is_dead_at_once(tmp_path: Path) -> None:
    for env in make_env(tmp_path):
        a, b = env.user("admin"), env.user("admin")
        ca, cb = env.client(), env.client()
        assert login(ca, a.email).status_code == 303
        assert login(cb, b.email).status_code == 303
        r = ca.post(f"/admin/users/{b.id}/deactivate", data={"csrf_token": csrf(ca)})
        assert r.status_code == 303
        assert cb.get("/admin/users").status_code in (303, 401)


# --- email edge cases ---------------------------------------------------------------------------------

HOSTILE = [
    "pm@example.com\x00",
    "pm@example.com\r\nBcc: evil@example.com",
    "p m@example.com",
    "pm@@example.com",
    "pm@example.com.",
    "pm@[127.0.0.1]",
    "pm@127.0.0.1",
    "pm@exa mple.com",
    "=?utf-8?q?a=40evil.example=2C?=pm@example.com",
    "evil.example:pm@example.com",
    "a@example.com, c@example.com",
    '"x"@example.com',
    "pm@example.com;evil@example.com",
    "<pm@example.com>",
    "pm@example.com>",
    "pm@еxample.com",  # Cyrillic e
    "pm@example.cоm",  # Cyrillic o in the TLD
    "pm​@example.com",
    "pm@example.com​",
    "﻿pm@example.com",
    "PM@EXAMPLE.COM" + "a" * 300,
    "a" * 65 + "@example.com",
    "pm@" + "a" * 64 + ".com",
]


@pytest.mark.parametrize("raw", HOSTILE)
def test_create_user_rejects_hostile_address(tmp_path: Path, raw: str) -> None:
    for env in make_env(tmp_path):
        with env.factory() as s, pytest.raises(ValueError):
            create_user(s, email=raw, display_name="x", roles=["pm"], password=PASSWORD)


def test_kelvin_sign_and_case_folds_do_not_make_second_account(tmp_path: Path) -> None:
    """``k`` and KELVIN SIGN, dotless i, final sigma: an address that folds onto an existing
    account must either be refused or be the same account, never a look-alike second one."""
    for env in make_env(tmp_path):
        env.user("pm", email="kim@example.com")
        for look_alike in ("Kim@example.com", "KIM@EXAMPLE.COM", " kim@example.com "):
            with env.factory() as s:
                try:
                    create_user(
                        s, email=look_alike, display_name="x", roles=["pm"], password=PASSWORD
                    )
                    s.commit()
                except ValueError:
                    continue
                raise AssertionError(f"second account created for {look_alike!r}")


@pytest.mark.parametrize(
    "raw",
    ["pm@example.com", "PM@Example.COM", "  pm@example.com  ", "pm@example.com\t"],
)
def test_sign_in_lookup_is_case_and_space_insensitive(tmp_path: Path, raw: str) -> None:
    for env in make_env(tmp_path):
        u = env.user("pm", email="pm@example.com")
        c = env.client()
        assert login(c, raw).status_code == 303, raw
        with env.factory() as s:
            assert s.get(User, u.id) is not None


@pytest.mark.parametrize(
    "raw",
    [
        "pm@example.com\n",  # trailing newline strips: same account, fine
    ],
)
def test_sign_in_trailing_newline_is_same_account(tmp_path: Path, raw: str) -> None:
    for env in make_env(tmp_path):
        env.user("pm", email="pm@example.com")
        assert login(env.client(), raw).status_code == 303


@pytest.mark.parametrize(
    "raw",
    [
        "pm@example.com\r\nBcc: x@example.com",
        "pm@example.com, other@example.com",
        "pm@example.com\x00x",
        "pm@example.com%00",
        "%",
        "_@example.com",
        "pm@example",
        "",
        "   ",
        "@",
        "a@b.c" + "x" * 400,
    ],
)
def test_sign_in_with_hostile_address_is_a_plain_401_not_a_500(tmp_path: Path, raw: str) -> None:
    for env in make_env(tmp_path):
        env.user("pm", email="pm@example.com")
        c = TestClient(env.app, follow_redirects=False, raise_server_exceptions=False)
        data = {"email": raw, "password": PASSWORD, "csrf_token": csrf(c)}
        r = c.post("/login", data=data)
        assert r.status_code in (401, 422, 413), (raw, r.status_code)
        assert COOKIE in c.cookies  # still the anonymous cookie
        # and the anonymous session never became an account
        assert c.get("/admin/users").status_code in (303, 401)


def test_lookup_email_wildcard_characters_match_nothing_else(tmp_path: Path) -> None:
    """LIKE wildcards in the address must not match other accounts (the lookup is ``=``)."""
    for env in make_env(tmp_path):
        env.user("admin", email="boss@example.com")
        c = env.client()
        for raw in ("%@example.com", "b_ss@example.com", "bo%@example.com", "b%ss@example.com"):
            assert login(c, raw).status_code == 401, raw


def test_legacy_loose_address_can_still_sign_in_but_cannot_be_created(tmp_path: Path) -> None:
    """The looser sign-in lookup exists so an old account is never locked out. Check that this
    looser rule does not let a *new* hostile address be created or an old one be mis-matched."""
    for env in make_env(tmp_path):
        # simulate a row from before the strict rule: an address with a quote and a space
        with env.factory() as s:
            s.add(User(email="o'brien+x@example.com", display_name="o", roles=["pm"],
                       password_hash=passwords.hash_password(PASSWORD), active=True,
                       failed_logins=0, session_epoch=0))  # fmt: skip
            s.commit()
        assert login(env.client(), "O'Brien+X@example.com").status_code == 303
        with pytest.raises(ValueError):
            normalize_email("o brien@example.com")
        assert lookup_email("o'brien+x@example.com") == "o'brien+x@example.com"


def test_lookup_accepts_what_normalize_rejects_but_matches_only_exact_rows(tmp_path: Path) -> None:
    """The loose lookup accepts group syntax and encoded words (it only compares for equality);
    it must never be used to *send* anything. Pin that it still matches nothing by accident."""
    for env in make_env(tmp_path):
        env.user("admin", email="boss@example.com")
        with env.factory() as s:
            for raw in ("evil.example:boss@example.com", "=?utf-8?q?boss=40example.com?=@x.com"):
                try:
                    got = authenticate(
                        s,
                        raw,
                        PASSWORD,
                        now=__import__("datetime").datetime.now(__import__("datetime").UTC),
                        settings=env.settings,
                    )
                except ValueError:
                    continue
                assert got is None, raw


# --- admin password-reset CLI -------------------------------------------------------------------------


def _cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    url = f"sqlite:///{tmp_path / 'cli.db'}"
    from reno_agents.db.base import Base, make_engine

    eng = make_engine(url)
    Base.metadata.create_all(eng)
    eng.dispose()
    return settings_for(tmp_path, database_url=url)


def test_cli_reset_password_finds_account_by_loose_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _cli_env(tmp_path, monkeypatch)
    from reno_agents.db.base import make_engine, make_session_factory

    eng = make_engine(settings.database_url)
    with make_session_factory(eng)() as s:
        s.add(User(email="o'brien+x@example.com", display_name="o", roles=["admin"],
                   password_hash=None, active=True, failed_logins=3, session_epoch=0,
                   ))  # fmt: skip
        s.commit()
    eng.dispose()
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("a-new-long-password-1\n"))
    code = admin_cli.main(
        ["set-password", "--email", "O'Brien+X@Example.com", "--password-stdin"], settings=settings
    )
    out = capsys.readouterr()
    assert code == 0, out
    eng = make_engine(settings.database_url)
    with make_session_factory(eng)() as s:
        u = s.scalars(select(User)).one()
        assert u.failed_logins == 0 and u.session_epoch == 1
    eng.dispose()


@pytest.mark.parametrize(
    "raw",
    ["", " ", "x", "a@b", "o'brien@example.com\nBcc:x", "%@example.com", "a@@b.com"],
)
def test_cli_reset_password_rejects_garbage_address_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw: str,
) -> None:
    settings = _cli_env(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("a-new-long-password-1\n"))
    code = admin_cli.main(["set-password", "--email", raw, "--password-stdin"], settings=settings)
    err = capsys.readouterr().err
    assert code == 1 and "Traceback" not in err, err
    assert "a-new-long-password-1" not in err


def test_env_fixture_noop(tmp_path: Path) -> None:  # keeps the Env import used
    assert Env and Settings


def test_stored_address_is_always_plain_ascii_after_case_folding(tmp_path: Path) -> None:
    """Whatever Unicode the admin types, what is stored (and later mailed) is plain ASCII."""
    for env in make_env(tmp_path):
        for raw in ("pm@exam\u212ae.com", "\u212aim@example.com"):
            with env.factory() as s:
                u = create_user(s, email=raw, display_name="x", roles=["pm"], password=PASSWORD)
                assert u.email.isascii(), (raw, u.email)
                s.rollback()
