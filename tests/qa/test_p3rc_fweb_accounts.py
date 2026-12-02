# ruff: noqa: E402, F811, E501
"""P3RC-FWEB: accounts and configuration seen from the web: stricter addresses for new users while
older accounts still sign in, the dev session key, the loopback bind, the admin settings page.
"""

import io
import re
from typing import Any

import pytest
import test_p3rc_fweb_support  # noqa: F401  # first: it puts tests/web on sys.path
from sqlalchemy import func, select
from test_p3rc_fweb_support import (  # noqa: F401  (fixtures are used by name)
    PASSWORD,
    Env,
    _fast_hash,
    _pin_today,
    env,
    env_factory,
)

from reno_agents.db.models import User
from reno_agents.passwords import hash_password
from reno_agents.web import cli as admin_cli

NEW_USER = {"display_name": "New Person", "password": "a long enough password", "roles": "pm"}

GOOD = [
    "first.last+tag@sub.example.co.uk",
    "UPPER.Case@Example.COM",
    "o'brien@example.com",
    "a@b.co",
    "  padded@example.com  ",
]
BAD = [
    "plain",
    "a@b",
    "a@b.c1",
    "a b@example.com",
    "a@example.com,b@example.com",
    "Name <a@example.com>",
    '"quoted"@example.com',
    "a@[127.0.0.1]",
    "a@1.2.3.4",
    "=?utf-8?q?a=40evil.example=2C?=pm@example.com",
    "evil.example:pm@example.com",
    "a\r\nBcc: evil@example.com@example.com",
    "a..b@example.com",
    ".a@example.com",
    "a@-example.com",
    "café@example.com",
    "a@exaémple.com",
    "x" * 70 + "@example.com",
    "a@" + "b" * 250 + ".com",
]


def _make_legacy(env: Env, email: str, *roles: str) -> str:
    """An account made before the strict rule: written straight to the table."""
    with env.factory() as s:
        user = User(
            email=email,
            display_name="Legacy",
            roles=list(roles),
            password_hash=hash_password(PASSWORD),
            active=True,
        )
        s.add(user)
        s.commit()
        return user.id


def _text(resp: Any) -> str:
    m = re.search(r"<main.*?</main>", resp.text, re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", m.group(0) if m else resp.text)).strip()


# --- new users --------------------------------------------------------------------------------------


@pytest.mark.parametrize("email", GOOD)
def test_a_plain_address_creates_a_user_who_can_sign_in(env: Env, email: str) -> None:
    adm = env.browser(env.user("admin"))
    resp = adm.post("/admin/users", [("email", email), *[(k, v) for k, v in NEW_USER.items()]])
    assert resp.status_code == 303, _text(resp)
    stored = email.strip()
    fresh = env.browser()
    pw = NEW_USER["password"]
    assert fresh.login(stored.upper(), pw).status_code == 303
    assert env.browser().login(stored.lower(), pw).status_code == 303
    assert env.bad == []


@pytest.mark.parametrize("email", BAD, ids=lambda e: repr(e)[:40])
def test_an_odd_address_is_refused_for_a_new_user_in_plain_words(env: Env, email: str) -> None:
    adm = env.browser(env.user("admin"))
    before = None
    with env.factory() as s:
        before = s.scalar(select(func.count()).select_from(User))
    resp = adm.post("/admin/users", [("email", email), *[(k, v) for k, v in NEW_USER.items()]])
    assert resp.status_code == 422, (resp.status_code, _text(resp)[:200])
    assert "valid email address" in resp.text
    for leak in ("Traceback", "strict_address", "emailaddr", "sqlalchemy"):
        assert leak not in resp.text
    with env.factory() as s:
        assert s.scalar(select(func.count()).select_from(User)) == before
    assert env.bad == []


def test_a_new_address_that_differs_only_in_case_from_an_old_one_is_a_duplicate(env: Env) -> None:
    adm = env.browser(env.user("admin"))
    _make_legacy(env, "Taken@Example.com", "pm")
    resp = adm.post(
        "/admin/users", [("email", "taken@example.COM"), *[(k, v) for k, v in NEW_USER.items()]]
    )
    assert resp.status_code == 422 and "already exists" in resp.text


# --- older accounts keep working -------------------------------------------------------------------

LEGACY = [
    "a,b@example.com",
    "joe=smith@corp.example",
    "weird?name@corp.example",
    "user@sub_domain.example.com",
    "unié@exemple.fr",
    "user@192.168.1.10.5",
    '"quoted name"@example.com'.replace(" ", ""),
    "Mixed.Case@Example.COM",
]


@pytest.mark.parametrize("email", LEGACY, ids=lambda e: repr(e)[:40])
def test_an_older_account_with_a_loose_address_still_signs_in_and_works(
    env: Env, email: str
) -> None:
    _make_legacy(env, email, "pm")
    b = env.browser()
    assert b.login(email).status_code == 303, "an older account is locked out"
    assert b.login(email.upper()).status_code in (303, 401)  # case folding of non-ASCII may differ
    assert b.get("/units/new").status_code == 200
    resp = b.post("/units", {"code": f"L-{abs(hash(email)) % 10000}", "label": "legacy made"})
    assert resp.status_code == 303
    assert env.bad == []


def test_a_legacy_admin_can_still_sign_in_manage_users_and_reset_a_password(env: Env) -> None:
    _make_legacy(env, "joe=admin@corp.example", "admin")
    victim = _make_legacy(env, "weird?name@corp.example", "pm")
    adm = env.browser("joe=admin@corp.example")
    assert adm.get("/admin/users").status_code == 200
    resp = adm.post(f"/admin/users/{victim}/password", {"password": "another long password"})
    assert resp.status_code == 303, _text(resp)
    assert (
        env.browser().login("weird?name@corp.example", "another long password").status_code == 303
    )
    assert adm.post(f"/admin/users/{victim}/roles", [("roles", "leasing")]).status_code == 303
    assert adm.post(f"/admin/users/{victim}/deactivate").status_code == 303
    assert adm.post(f"/admin/users/{victim}/reactivate").status_code == 303
    assert env.bad == []


def test_the_cli_resets_a_legacy_password_and_refuses_a_new_odd_admin(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_legacy(env, "joe=smith@corp.example", "admin")
    monkeypatch.setattr("sys.stdin", io.StringIO("a brand new long password\n"))
    code = admin_cli.main(
        ["set-password", "--email", "JOE=smith@corp.example", "--password-stdin"],
        settings=env.settings,
    )
    assert code == 0, capsys.readouterr().err
    assert (
        env.browser().login("joe=smith@corp.example", "a brand new long password").status_code
        == 303
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("a brand new long password\n"))
    code = admin_cli.main(
        ["create-admin", "--email", "a b@example.com", "--name", "X", "--password-stdin"],
        settings=env.settings,
    )
    err = capsys.readouterr().err
    assert code == 1 and "valid email address" in err
    assert "Traceback" not in err


def test_sign_in_with_garbage_emails_is_a_plain_401_not_a_500(env: Env) -> None:
    b = env.browser()
    for email in ["", " ", "x", "a@b", "\x00@x.com", "a" * 400 + "@example.com", "é" * 50]:
        resp = b.login(email)
        assert resp.status_code in (401, 422), (email[:20], resp.status_code)
    assert env.bad == []


# --- the session key and the bind ------------------------------------------------------------------


def test_with_the_placeholder_key_sessions_work_but_end_with_the_process(
    env_factory: Any,
) -> None:
    from fastapi.testclient import TestClient

    from reno_agents.media.store import LocalMediaStore
    from reno_agents.web.app import create_app

    env: Env = env_factory(secret_key="changeme")
    user = env.user("pm")
    b = env.browser(user)
    assert b.get("/units/new").status_code == 200  # works within the process
    restarted = create_app(env.settings, env.factory, LocalMediaStore(env.settings.media_root))
    with TestClient(restarted, follow_redirects=False) as c:
        c.cookies.update(b.client.cookies)
        resp = c.get("/units/new")
        assert resp.status_code == 303 and "/login" in resp.headers["location"]


def test_a_forged_cookie_signed_with_the_placeholder_key_is_not_accepted(env_factory: Any) -> None:
    """The point of the change: with ``changeme`` anyone could sign a session for a user id."""
    import base64
    import json

    import itsdangerous
    from fastapi.testclient import TestClient

    env: Env = env_factory(secret_key="changeme")
    victim = env.user("admin")
    payload = base64.b64encode(json.dumps({"user_id": victim.id}).encode())
    for key in ("changeme",):
        signed = itsdangerous.TimestampSigner(key).sign(payload).decode()
        with TestClient(env.app, follow_redirects=False) as c:
            c.cookies.set("reno_session", signed)
            assert c.get("/admin/users").status_code in (303, 401, 403)


def test_a_chosen_key_keeps_sessions_across_a_restart(env_factory: Any) -> None:
    from fastapi.testclient import TestClient

    from reno_agents.media.store import LocalMediaStore
    from reno_agents.web.app import create_app

    env: Env = env_factory()
    b = env.browser(env.user("pm"))
    restarted = create_app(env.settings, env.factory, LocalMediaStore(env.settings.media_root))
    with TestClient(restarted, follow_redirects=False) as c:
        c.cookies.update(b.client.cookies)
        assert c.get("/units/new").status_code == 200


def test_reno_web_main_binds_loopback_in_dev_and_all_interfaces_in_prod(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    import uvicorn

    from reno_agents import config
    from reno_agents.web import app as app_module

    seen: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(kw))
    for name in list(__import__("os").environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("RENO_DATABASE_URL", f"sqlite:///{tmp_path / 'main.sqlite3'}")
    monkeypatch.setenv("RENO_MEDIA_ROOT", str(tmp_path / "media"))
    monkeypatch.setenv("PORT", "8123")

    def run(**env: str) -> dict[str, Any]:
        seen.clear()
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        config.get_settings.cache_clear()
        try:
            app_module.main()
        finally:
            config.get_settings.cache_clear()
        return dict(seen)

    assert run()["host"] == "127.0.0.1"
    assert run(RENO_WEB_HOST="")["host"] == "127.0.0.1"
    assert run(RENO_WEB_HOST="0.0.0.0")["host"] == "0.0.0.0"  # noqa: S104
    prod = run(
        RENO_APP_ENV="prod", RENO_SECRET_KEY="q7Zk3VbN9xLp2WmT5yHs8DfG1aRc4EuJ", RENO_WEB_HOST=""
    )
    assert prod["host"] == "0.0.0.0" and prod["port"] == 8123  # noqa: S104


def test_reno_web_main_refuses_the_placeholder_key_in_prod_without_printing_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from reno_agents import config
    from reno_agents.web import app as app_module

    for name in list(__import__("os").environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("RENO_APP_ENV", "prod")
    monkeypatch.setenv("RENO_SECRET_KEY", "ChangeMe-ChangeMe-ChangeMe-ChangeMe-123")
    config.get_settings.cache_clear()
    try:
        with pytest.raises(SystemExit) as info:
            app_module.main()
    finally:
        config.get_settings.cache_clear()
    assert "ChangeMe-ChangeMe" not in str(info.value)
    assert "RENO_SECRET_KEY" in str(info.value)


# --- the admin settings page ------------------------------------------------------------------------


def _settings_rows(html: str) -> dict[str, str]:
    pairs = re.findall(r"<dt>(.*?)</dt>\s*<dd>(.*?)</dd>", html, re.S)
    clean = lambda s: re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s)).strip()  # noqa: E731
    return {clean(k): clean(v) for k, v in pairs}


def test_the_settings_page_says_the_session_key_is_random_when_it_is_the_placeholder(
    env_factory: Any,
) -> None:
    env: Env = env_factory(secret_key="changeme")
    page = env.browser(env.user("admin")).get("/admin/settings")
    assert page.status_code == 200
    rows = _settings_rows(page.text)
    assert "random key per start" in rows["RENO_SECRET_KEY"], rows
    assert "changeme" not in page.text.replace("random key per start", "")


def test_the_settings_page_hides_every_secret(env_factory: Any) -> None:
    from reno_agents.config import Settings  # noqa: F401
    from reno_agents.web.app import create_app

    env: Env = env_factory()
    settings = Settings(
        media_root=env.settings.media_root,
        inventory_csv=env.settings.inventory_csv,
        labor_csv=env.settings.labor_csv,
        tier_rules_path=env.settings.tier_rules_path,
        secret_key="a-very-secret-signing-key-value-123456",
        smtp_password="smtp-pass-123456",
        smtp_user="smtp-user-xyz",
        cron_token="cron-token-abcdef-123456",
        public_url="https://user:hunter2@reno.example.com/app",
        database_url="postgresql://dbuser:dbpass-987@db.internal/reno",
    )

    from reno_agents.media.store import LocalMediaStore

    app = create_app(settings, env.factory, LocalMediaStore(settings.media_root))
    env.app = app
    page = env.browser(env.user("admin")).get("/admin/settings")
    assert page.status_code == 200
    for secret in (
        "a-very-secret-signing-key-value-123456",
        "smtp-pass-123456",
        "smtp-user-xyz",
        "cron-token-abcdef-123456",
        "hunter2",
        "dbpass-987",
        "dbuser",
        "db.internal",
    ):
        assert secret not in page.text, secret
    assert _settings_rows(page.text)["RENO_SECRET_KEY"] == "set (hidden)"


@pytest.mark.xfail(
    strict=True,
    reason="P3RC-FWEB-6: the admin settings page does not list RENO_MAX_BATCHES_PER_RUN, RENO_MAX_MEDIA_PER_UNIT_PHASE or RENO_WEB_HOST",
)
def test_the_settings_page_lists_the_new_cost_limits_an_admin_is_told_to_change(
    env: Env,
) -> None:
    """The refusals say "RENO_MAX_BATCHES_PER_RUN"; the page that shows the settings in force
    should list it, and the per-phase media limit (P3RC-FWEB-6)."""
    page = env.browser(env.user("admin")).get("/admin/settings")
    assert "RENO_MAX_BATCHES_PER_RUN" in page.text
    assert "RENO_MAX_MEDIA_PER_UNIT_PHASE" in page.text
    assert "RENO_WEB_HOST" in page.text
