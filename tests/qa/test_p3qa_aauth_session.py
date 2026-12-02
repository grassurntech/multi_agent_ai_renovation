"""P3QA adversarial: sessions, login, lockout, open redirects, enumeration and ``reno-admin``.

Cookies are Starlette signed cookies (itsdangerous ``TimestampSigner`` over base64 JSON). Forged
cookies are built here the same way, with a key the test chooses, to prove what a key-holder can do.
"""

import base64
import html
import io
import json
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import itsdangerous
import itsdangerous.timed
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_p3qa_aauth_support import (
    CANARY,
    COOKIE,
    PASSWORD,
    Env,
    csrf,
    login,
    make_env,
    seed,
    sign_in,
)

from reno_agents import passwords
from reno_agents.config import DEFAULT_SECRET_KEY, Settings
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import User
from reno_agents.services import users as user_service
from reno_agents.web.cli import main as cli_main

LOGIN_ERROR = "Email or password is wrong"


@pytest.fixture(autouse=True)
def _cheap_scrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**8)


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    yield from make_env(tmp_path)


def _forge(secret: str, payload: dict[str, Any]) -> str:
    data = base64.b64encode(json.dumps(payload).encode())
    return itsdangerous.TimestampSigner(secret).sign(data).decode()


def _signed_in(client: TestClient) -> bool:
    resp = client.get("/")
    return resp.status_code in (200, 303) and not resp.headers.get("location", "").startswith(
        "/login"
    )


def _bump(env: Env, user_id: str, **fields: Any) -> None:
    with env.factory() as s:
        row = s.get(User, user_id)
        assert row is not None
        for k, v in fields.items():
            setattr(row, k, v)
        s.commit()


# --- cookie integrity --------------------------------------------------------------------------


def test_payload_tampering_with_original_signature_is_anonymous(env: Env) -> None:
    with env.client() as client:
        sign_in(env, client, "pm")
        admin = env.user("admin")
        value = client.cookies[COOKIE]
        data, _, rest = value.partition(".")
        session = json.loads(base64.b64decode(data))
        session["uid"] = admin.id
        forged = base64.b64encode(json.dumps(session).encode()).decode() + "." + rest
        with env.client() as attacker:
            attacker.cookies.set(COOKIE, forged)
            assert attacker.get("/admin/users").status_code == 303


def test_cookie_signed_with_another_key_is_anonymous(env: Env) -> None:
    admin = env.user("admin")
    with env.client() as attacker:
        attacker.cookies.set(COOKIE, _forge("not-the-key", {"uid": admin.id, "epoch": 0}))
        resp = attacker.get("/admin/users")
        assert resp.status_code == 303 and resp.headers["location"].startswith("/login")


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-AAUTH-1: in the default dev mode the session key is the public 'changeme', so "
    "anyone who learns a user id (shown to every signed-in user in the dashboard PM filter) can "
    "forge that user's session; reno-web still binds 0.0.0.0",
)
def test_default_dev_secret_cannot_forge_a_session(tmp_path: Path) -> None:
    for env in make_env(tmp_path, secret_key=DEFAULT_SECRET_KEY):
        assert env.settings.app_env == "dev"
        pm = env.user("pm")
        with env.client() as client:
            sign_in(env, client, "field_inspector")
            # A field inspector learns the PM's id from an ordinary page they may open...
            seed.add_unit(env.factory, "U-1", pm_user_id=pm.id)
            assert pm.id in client.get("/").text
        # ...then forges the PM's session with the published default key (epoch is a small int).
        with env.client() as attacker:
            attacker.cookies.set(COOKIE, _forge(DEFAULT_SECRET_KEY, {"uid": pm.id, "epoch": 0}))
            resp = attacker.get("/approvals")
            assert resp.status_code == 303, "forged cookie was accepted as the PM"


def test_prod_refuses_the_default_and_weak_keys() -> None:
    for key in (
        DEFAULT_SECRET_KEY,
        "x" * 64,
        "changeme" + "abcdefghijklmnopqrstuvwxyz0123",
        "short",
    ):
        with pytest.raises(ValueError):
            Settings(app_env="prod", secret_key=key)  # type: ignore[arg-type]


# --- session lifetime and revocation -----------------------------------------------------------


def test_session_has_an_absolute_lifetime(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """Using the session often does not extend it past ``session_max_age_s`` from sign-in."""
    start = time.time()
    clock = {"now": start}
    monkeypatch.setattr(itsdangerous.timed.time, "time", lambda: clock["now"])
    with env.client() as client:
        sign_in(env, client, "pm")
        for hours in (2, 6, 10, 11.9):
            clock["now"] = start + hours * 3600
            assert _signed_in(client), hours
            client.post("/login", data={"email": "nobody@example.com", "password": "x" * 12,
                                        "csrf_token": csrf(client)})  # fmt: skip
        clock["now"] = start + env.settings.session_max_age_s + 5
        assert not _signed_in(client)


@pytest.mark.parametrize("how", ["deactivate-reactivate", "cli-set-password", "admin-password"])
def test_captured_cookie_is_dead_after_revocation(env: Env, how: str, tmp_path: Path) -> None:
    with env.client() as victim:
        user = sign_in(env, victim, "pm")
        stolen = victim.cookies[COOKIE]
        admin = env.user("admin")
        with env.factory() as s:
            if how == "deactivate-reactivate":
                user_service.deactivate(s, user.id, actor_id=admin.id)
                user_service.reactivate(s, user.id, actor_id=admin.id)
            else:
                user_service.set_password(s, user.id, "a brand new password!")
            s.commit()
        with env.client() as attacker:
            attacker.cookies.set(COOKIE, stolen)
            assert not _signed_in(attacker)


def test_role_removal_applies_to_a_live_session(env: Env) -> None:
    with env.client() as client:
        user = sign_in(env, client, "admin", "pm")
        assert client.get("/admin/users").status_code == 200
        _bump(env, user.id, roles=["pm"])
        assert client.get("/admin/users").status_code == 403
        _bump(env, user.id, roles=[])
        assert client.get("/").status_code == 403


def test_pre_login_cookie_is_not_upgraded(env: Env) -> None:
    """Fixation: a cookie planted before login stays anonymous after the victim signs in."""
    with env.client() as victim:
        csrf(victim)
        planted = victim.cookies[COOKIE]
        sign_in(env, victim, "admin")
        assert victim.cookies[COOKIE] != planted
        with env.client() as attacker:
            attacker.cookies.set(COOKIE, planted)
            assert not _signed_in(attacker)


def test_epoch_missing_or_wrong_type_is_refused(tmp_path: Path) -> None:
    key = "p3qa-aauth-test-signing-key-not-a-secret-0123456789"
    for env in make_env(tmp_path, secret_key=key):
        user = env.user("admin")
        for payload in (
            {"uid": user.id},
            {"uid": user.id, "epoch": "0"},
            {"uid": user.id, "epoch": None},
            {"uid": user.id, "epoch": 0.0001},
            {"uid": [user.id], "epoch": 0},
            {"uid": {"$ne": None}, "epoch": 0},
        ):
            with env.client() as attacker:
                attacker.cookies.set(COOKIE, _forge(key, payload))
                assert attacker.get("/admin/users").status_code == 303, payload
        # control: a correct payload with the real key works, so the refusals above are real
        with env.client() as attacker:
            attacker.cookies.set(COOKIE, _forge(key, {"uid": user.id, "epoch": 0}))
            assert attacker.get("/admin/users").status_code == 200


# --- lockout -----------------------------------------------------------------------------------


def test_lockout_counts_case_and_whitespace_variants_as_one_account(env: Env) -> None:
    user = env.user("pm", email="kim.lock@example.com")
    variants = [
        "KIM.LOCK@EXAMPLE.COM",
        " kim.lock@example.com",
        "kim.lock@example.com\t",
        "Kim.Lock@Example.Com ",
        "Kim.lock@example.com",
    ]  # Kelvin sign lowercases to k
    with env.client() as client:
        for email in variants:
            resp = client.post("/login", data={"email": email, "password": "wrong password!!",
                                               "csrf_token": csrf(client)})  # fmt: skip
            assert resp.status_code == 401
        # the real password, the canonical address: locked
        assert login(client, user.email).status_code == 401
    row = env.get(User, user.id)
    assert row.locked_until is not None


def test_unicode_lookalike_addresses_do_not_reach_or_unlock_the_account(env: Env) -> None:
    user = env.user("pm", email="ana@example.com")
    with env.client() as client:
        for email in ("ａna@example.com", "anа@example.com", "ana@example。com"):
            resp = client.post("/login", data={"email": email, "password": PASSWORD,
                                               "csrf_token": csrf(client)})  # fmt: skip
            assert resp.status_code == 401, email
    assert env.get(User, user.id).failed_logins == 0


@pytest.mark.parametrize("case", ["unknown", "wrong", "deactivated", "locked", "no-password",
                                  "malformed-email", "overlong-password"])  # fmt: skip
def test_every_failed_login_looks_the_same_and_costs_one_scrypt(
    env: Env, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    calls: list[int] = []
    real = passwords._scrypt

    def counting(*args: Any, **kwargs: Any) -> bytes:
        calls.append(1)
        return real(*args, **kwargs)

    users: dict[str, str] = {}
    users["wrong"] = env.user("pm").email
    users["deactivated"] = env.user("pm").email
    users["locked"] = env.user("pm").email
    users["no-password"] = env.user("pm", password=None).email
    with env.factory() as s:
        for row in s.scalars(select(User)):
            if row.email == users["deactivated"]:
                row.active = False
            if row.email == users["locked"]:
                from reno_agents.db.base import utcnow

                row.locked_until = utcnow().replace(year=utcnow().year + 1)
        s.commit()
    email = users.get(case, "nobody@example.com" if case != "malformed-email" else "not an email")
    password = PASSWORD if case in ("deactivated", "locked", "no-password") else "wrong password!!"
    if case == "overlong-password":
        email, password = users["wrong"], PASSWORD + "x" * 300
    monkeypatch.setattr(passwords, "_scrypt", counting)
    with env.client() as client:
        token = csrf(client)
        calls.clear()
        resp = client.post("/login", data={"email": email, "password": password,
                                           "csrf_token": token})  # fmt: skip
    assert resp.status_code == 401
    assert LOGIN_ERROR in resp.text
    assert len(calls) == 1, (case, len(calls))
    assert "locked" not in resp.text.lower().replace("or the account is locked", "")
    assert "deactivat" not in resp.text.lower() and "no such" not in resp.text.lower()


# --- open redirect after login -----------------------------------------------------------------

REDIRECTS = [
    "https://evil.example.com/",
    "//evil.example.com/",
    "///evil.example.com/",
    "/\\evil.example.com/",
    "\\\\evil.example.com/",
    "/\\/evil.example.com/",
    "\\/evil.example.com",
    "/%2F%2Fevil.example.com",
    "%2F%2Fevil.example.com",
    "/%5Cevil.example.com",
    "javascript:alert(1)",
    "JaVaScRiPt:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "/\t/evil.example.com",
    "/\n/evil.example.com",
    "/\r\nLocation: https://evil.example.com",
    " //evil.example.com",
    "　//evil.example.com",
    "/／/evil.example.com",
    "/∕∕evil.example.com",
    "http:evil.example.com",
    "https:/evil.example.com",
    "/.//evil.example.com",
    "/login?next=//evil.example.com",
    "@evil.example.com",
    "/x\u0000//evil.example.com",
]


@pytest.mark.parametrize("target", REDIRECTS, ids=range(len(REDIRECTS)))
def test_login_next_never_leaves_the_site(env: Env, target: str) -> None:
    user = env.user("pm")
    with env.client() as client:
        resp = login(client, user.email, next_url=target)
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert "\r" not in location and "\n" not in location
        resolved = urlsplit(urljoin("http://testserver/login", location))
        assert (resolved.scheme, resolved.netloc) == ("http", "testserver"), location
        assert "evil" not in resolved.netloc
        # and the hidden field on the login page carries only a safe value
        page = client.get("/login", params={"next": target})
        match = re.search(r'name="next" value="([^"]*)"', page.text)
        assert match is not None
        shown = html.unescape(match.group(1))
        hidden = urlsplit(urljoin("http://testserver/login", shown))
        assert (hidden.scheme, hidden.netloc) == ("http", "testserver"), shown


# --- reno-admin --------------------------------------------------------------------------------


@pytest.fixture
def cli_settings(tmp_path: Path) -> Settings:
    url = f"sqlite:///{tmp_path / 'cli.db'}"
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    engine.dispose()
    return Settings(database_url=url)


def _cli_users(settings: Settings) -> list[User]:
    engine = make_engine(settings.database_url)
    try:
        with make_session_factory(engine)() as s:
            rows = list(s.scalars(select(User)))
            for r in rows:
                s.expunge(r)
            return rows
    finally:
        engine.dispose()


def _cli(monkeypatch: pytest.MonkeyPatch, settings: Settings, stdin: str, *argv: str) -> int:
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    return cli_main(list(argv), settings=settings)


def test_cli_never_echoes_the_password(
    cli_settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = f"{CANARY}-pw"  # 16 characters: valid
    short = CANARY[:8]  # too short
    assert _cli(monkeypatch, cli_settings, short + "\n", "create-admin", "--email",
                "a@example.com", "--name", "A", "--password-stdin") == 1  # fmt: skip
    assert _cli(monkeypatch, cli_settings, secret + "\n", "create-admin", "--email",
                "a@example.com", "--name", "A", "--password-stdin") == 0  # fmt: skip
    assert _cli(monkeypatch, cli_settings, secret + "\n", "create-admin", "--email",
                "A@EXAMPLE.COM", "--name", "A", "--password-stdin") == 1  # fmt: skip
    assert _cli(monkeypatch, cli_settings, secret + "\n", "set-password", "--email",
                "nobody@example.com", "--password-stdin") == 1  # fmt: skip
    out = capsys.readouterr()
    assert CANARY not in out.out + out.err


def test_cli_reads_only_the_first_stdin_line(
    cli_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = "first line password"
    assert _cli(monkeypatch, cli_settings, f"{first}\nsecond line injected\n", "create-admin",
                "--email", "b@example.com", "--name", "B", "--password-stdin") == 0  # fmt: skip
    [user] = _cli_users(cli_settings)
    assert passwords.verify_password(first, user.password_hash)
    assert user.roles == ["admin"]


def test_cli_set_password_does_not_revive_or_promote(
    cli_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = make_engine(cli_settings.database_url)
    with make_session_factory(engine)() as s:
        u = user_service.create_user(s, email="gone@example.com", display_name="Gone",
                                     roles=["leasing"], password=PASSWORD)  # fmt: skip
        u.active = False
        s.commit()
    engine.dispose()
    assert _cli(monkeypatch, cli_settings, "a different password\n", "set-password", "--email",
                " GONE@example.com ", "--password-stdin") == 0  # fmt: skip
    [user] = _cli_users(cli_settings)
    assert user.active is False and user.roles == ["leasing"]
    # and create-admin on that address doesn't turn the deactivated account into an admin
    assert _cli(monkeypatch, cli_settings, "a different password\n", "create-admin", "--email",
                "gone@example.com", "--name", "X", "--password-stdin") == 1  # fmt: skip
    [user] = _cli_users(cli_settings)
    assert user.roles == ["leasing"]


@pytest.mark.parametrize(
    "argv",
    [
        ["create-admin", "--email", "x@example.com", "--name", "X", "--password", "p" * 20],
        ["create-admin", "--email", "x@example.com", "--name", "X", "--roles", "pm"],
        ["set-password", "--email", "x@example.com", "p" * 20],
        ["create-admin", "--email", "x@example.com\n@evil", "--name", "X", "--password-stdin"],
        ["create-admin", "--email", "x@example.com", "--name", "bad\x1bname", "--password-stdin"],
    ],
)
def test_cli_refuses_password_arguments_and_bad_values(
    cli_settings: Settings, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    try:
        code = _cli(monkeypatch, cli_settings, "a long enough password\n", *argv)
    except SystemExit as exc:  # argparse usage error
        code = int(exc.code or 0)
    assert code != 0
    assert _cli_users(cli_settings) == []
