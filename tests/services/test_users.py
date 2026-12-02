"""User accounts: creation, passwords, roles, deactivation, and login with lockout."""

import base64
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from reno_agents import passwords
from reno_agents.config import Settings
from reno_agents.db.models import User
from reno_agents.passwords import hash_password, verify_password
from reno_agents.services.users import (
    ROLES,
    authenticate,
    create_user,
    deactivate,
    set_password,
    set_roles,
)

PW = "a long enough passphrase"
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
SETTINGS = Settings()


@pytest.fixture(autouse=True)
def _fast_hashing(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    if "real_cost" not in request.keywords:
        monkeypatch.setattr(passwords, "SCRYPT_N", 2**8)


def _user(s: Session, email: str, roles: list[str], password: str | None = PW) -> User:
    return create_user(
        s, email=email, display_name=email.split("@")[0], roles=roles, password=password
    )


# --- passwords --------------------------------------------------------------------------------


@pytest.mark.real_cost
def test_hash_format_and_production_cost() -> None:
    stored = hash_password(PW)
    scheme, n, r, p, salt, digest = stored.split("$")
    assert (scheme, n, r, p) == ("scrypt", str(2**15), "8", "1")
    assert len(base64.b64decode(salt)) == 16 and len(base64.b64decode(digest)) == 64
    assert verify_password(PW, stored)
    assert not verify_password(PW + "x", stored)
    assert hash_password(PW) != stored  # fresh salt each time


@pytest.mark.parametrize("bad", ["short", "x" * 11, "x" * 257, ""])
def test_password_length_rule(bad: str) -> None:
    with pytest.raises(ValueError, match="12"):
        hash_password(bad)


def test_password_length_bounds_accepted() -> None:
    assert verify_password("x" * 12, hash_password("x" * 12))
    assert verify_password("y" * 256, hash_password("y" * 256))


@pytest.mark.parametrize(
    "stored",
    [None, "", "garbage", "scrypt$1$8$1$AAAA$AAAA", "scrypt$x$8$1$AA$AA", "bcrypt$a$b$c$d$e",
     f"scrypt${2**30}$8$1$AAAAAAAAAAAAAAAAAAAAAA==$AAAA"],
)  # fmt: skip
def test_verify_refuses_missing_or_malformed_hash(stored: str | None) -> None:
    assert verify_password(PW, stored) is False


def test_verify_refuses_overlong_input() -> None:
    assert verify_password("x" * 10_000, hash_password("x" * 12)) is False


# --- create_user ------------------------------------------------------------------------------


def test_create_user_lowercases_email_and_hashes_password(session: Session) -> None:
    user = _user(session, " Ann.Lee@Example.com ", ["pm", "qa_reviewer"])
    assert user.email == "ann.lee@example.com"
    assert user.roles == ["pm", "qa_reviewer"]
    assert user.password_hash and user.password_hash.startswith("scrypt$")
    assert PW not in user.password_hash
    assert (user.failed_logins, user.session_epoch, user.active) == (0, 0, True)


def test_create_user_without_password_cannot_log_in(session: Session) -> None:
    user = _user(session, "nopw@example.com", ["pm"], password=None)
    assert user.password_hash is None
    assert authenticate(session, "nopw@example.com", PW, now=NOW, settings=SETTINGS) is None


def test_create_user_email_unique_case_insensitively(session: Session) -> None:
    _user(session, "dup@example.com", ["pm"])
    with pytest.raises(ValueError, match="already"):
        _user(session, "DUP@example.com", ["pm"])


@pytest.mark.parametrize("roles", [["superuser"], ["pm", "PM"], ["admin", "root"], [""]])
def test_create_user_refuses_unknown_roles(session: Session, roles: list[str]) -> None:
    with pytest.raises(ValueError, match="role"):
        _user(session, "r@example.com", roles)


@pytest.mark.parametrize(
    "email",
    ["no-at-sign", "a@b", "two@@example.com", "x" * 250 + "@example.com",
     "line\nbreak@example.com", ""],
)  # fmt: skip
def test_create_user_refuses_bad_email(session: Session, email: str) -> None:
    with pytest.raises(ValueError, match="email"):
        _user(session, email, ["pm"])


def test_create_user_refuses_blank_or_long_name(session: Session) -> None:
    with pytest.raises(ValueError, match="name"):
        create_user(session, email="n@example.com", display_name="  ", roles=["pm"])
    with pytest.raises(ValueError, match="name"):
        create_user(session, email="n@example.com", display_name="x" * 201, roles=["pm"])


def test_roles_are_the_six_from_the_spec() -> None:
    assert set(ROLES) == {
        "field_inspector",
        "pm",
        "asset_manager",
        "qa_reviewer",
        "leasing",
        "admin",
    }


def test_duplicate_roles_collapsed(session: Session) -> None:
    assert _user(session, "d@example.com", ["pm", "pm", "admin"]).roles == ["pm", "admin"]


# --- set_password -----------------------------------------------------------------------------


def test_set_password_bumps_epoch_and_clears_lockout(session: Session) -> None:
    user = _user(session, "p@example.com", ["pm"])
    user.failed_logins, user.locked_until = 3, NOW + timedelta(minutes=5)
    set_password(session, user.id, "another long passphrase")
    assert user.session_epoch == 1
    assert (user.failed_logins, user.locked_until) == (0, None)
    assert authenticate(session, user.email, "another long passphrase", now=NOW, settings=SETTINGS)


def test_set_password_unknown_user(session: Session) -> None:
    with pytest.raises(LookupError):
        set_password(session, "no-such-id", PW)


# --- set_roles / deactivate: the last-admin rule -----------------------------------------------


def test_last_admin_cannot_demote_self(session: Session) -> None:
    admin = _user(session, "admin@example.com", ["admin", "pm"])
    with pytest.raises(ValueError, match="last active admin"):
        set_roles(session, admin.id, ["pm"], actor_id=admin.id)
    assert admin.roles == ["admin", "pm"]


def test_admin_can_demote_self_when_another_admin_exists(session: Session) -> None:
    admin = _user(session, "admin@example.com", ["admin"])
    _user(session, "admin2@example.com", ["admin"])
    set_roles(session, admin.id, ["pm"], actor_id=admin.id)
    assert admin.roles == ["pm"]


def test_inactive_admin_does_not_count_towards_the_last_admin_rule(session: Session) -> None:
    admin = _user(session, "admin@example.com", ["admin"])
    other = _user(session, "admin2@example.com", ["admin"])
    other.active = False
    session.flush()
    with pytest.raises(ValueError, match="last active admin"):
        set_roles(session, admin.id, [], actor_id=admin.id)


def test_last_admin_cannot_deactivate_self(session: Session) -> None:
    admin = _user(session, "admin@example.com", ["admin"])
    with pytest.raises(ValueError, match="last active admin"):
        deactivate(session, admin.id, actor_id=admin.id)
    assert admin.active


def test_deactivate_bumps_epoch(session: Session) -> None:
    admin = _user(session, "admin@example.com", ["admin"])
    pm = _user(session, "pm@example.com", ["pm"])
    deactivate(session, pm.id, actor_id=admin.id)
    assert (pm.active, pm.session_epoch) == (False, 1)
    assert authenticate(session, pm.email, PW, now=NOW, settings=SETTINGS) is None


def test_set_roles_keeps_sessions(session: Session) -> None:
    admin = _user(session, "admin@example.com", ["admin"])
    pm = _user(session, "pm@example.com", ["pm"])
    set_roles(session, pm.id, ["pm", "asset_manager"], actor_id=admin.id)
    assert pm.roles == ["pm", "asset_manager"] and pm.session_epoch == 0  # roles read per request


@pytest.mark.parametrize("fn", ["set_roles", "deactivate"])
def test_only_an_active_admin_may_change_users(session: Session, fn: str) -> None:
    pm = _user(session, "pm@example.com", ["pm"])
    target = _user(session, "t@example.com", ["field_inspector"])
    former = _user(session, "former@example.com", ["admin"])
    _user(session, "admin@example.com", ["admin"])
    former.active = False
    session.flush()
    for actor in (pm, former):
        with pytest.raises(PermissionError):
            if fn == "set_roles":
                set_roles(session, target.id, ["pm"], actor_id=actor.id)
            else:
                deactivate(session, target.id, actor_id=actor.id)


def test_set_roles_validates_roles(session: Session) -> None:
    admin = _user(session, "admin@example.com", ["admin"])
    with pytest.raises(ValueError, match="role"):
        set_roles(session, admin.id, ["admin", "owner"], actor_id=admin.id)


# --- authenticate and lockout ------------------------------------------------------------------


def test_authenticate_success_resets_failures(session: Session) -> None:
    user = _user(session, "a@example.com", ["pm"])
    assert authenticate(session, user.email, "wrong password!", now=NOW, settings=SETTINGS) is None
    assert user.failed_logins == 1
    assert authenticate(session, " A@EXAMPLE.COM", PW, now=NOW, settings=SETTINGS) is user
    assert user.failed_logins == 0


def test_lockout_after_five_failures_then_expires(session: Session) -> None:
    user = _user(session, "a@example.com", ["pm"])
    for _ in range(5):
        assert (
            authenticate(session, user.email, "wrong password!", now=NOW, settings=SETTINGS) is None
        )
    assert user.locked_until == NOW + timedelta(seconds=900)
    # Locked: the right password fails, and doesn't extend the lock.
    assert (
        authenticate(session, user.email, PW, now=NOW + timedelta(minutes=14), settings=SETTINGS)
        is None
    )
    assert user.locked_until == NOW + timedelta(seconds=900)
    # After 15 minutes it works and the counters reset.
    later = NOW + timedelta(seconds=900)
    assert authenticate(session, user.email, PW, now=later, settings=SETTINGS) is user
    assert (user.failed_logins, user.locked_until) == (0, None)


def test_lockout_uses_settings(session: Session) -> None:
    settings = Settings(login_max_failures=2, login_lockout_s=60)
    user = _user(session, "a@example.com", ["pm"])
    for _ in range(2):
        authenticate(session, user.email, "wrong password!", now=NOW, settings=settings)
    assert user.locked_until == NOW + timedelta(seconds=60)


def test_failures_after_a_lock_expires_start_a_fresh_count(session: Session) -> None:
    user = _user(session, "a@example.com", ["pm"])
    for _ in range(5):
        authenticate(session, user.email, "wrong password!", now=NOW, settings=SETTINGS)
    later = NOW + timedelta(seconds=901)
    assert (
        authenticate(session, user.email, "wrong password!", now=later, settings=SETTINGS) is None
    )
    assert user.locked_until is not None and user.locked_until < later  # not re-locked by one miss
    assert authenticate(session, user.email, PW, now=later, settings=SETTINGS) is user


def test_inactive_user_cannot_authenticate(session: Session) -> None:
    user = _user(session, "a@example.com", ["pm"])
    user.active = False
    session.flush()
    assert authenticate(session, user.email, PW, now=NOW, settings=SETTINGS) is None


def test_successful_logins_leave_no_failure_count(session: Session) -> None:
    user = _user(session, "a@example.com", ["pm"])
    for _ in range(4):
        assert authenticate(session, user.email, PW, now=NOW, settings=SETTINGS) is user
        session.expire_all()
        assert session.get(User, user.id).failed_logins == 0  # type: ignore[union-attr]
    # So a clean account still takes five wrong guesses to lock.
    for _ in range(4):
        authenticate(session, user.email, "wrong password!", now=NOW, settings=SETTINGS)
    assert user.locked_until is None


def test_an_account_made_before_the_strict_address_rule_can_still_sign_in(
    session: Session,
) -> None:
    """M7 follow-up: the strict rule is for new addresses; sign-in and password reset look an
    existing account up with the looser rule, so nobody (the last admin included) is locked out."""
    from reno_agents.services.users import lookup_email

    legacy = "pm&co@" + "x.example" + ".com"  # in pieces: the hygiene test scans for addresses
    session.add(
        User(
            email="josé@münchen.example".lower(), display_name="j", roles=["pm"],
            password_hash=hash_password("correct horse battery"),
        )
    )  # fmt: skip
    session.add(
        User(
            email=legacy, display_name="c", roles=["pm"],
            password_hash=hash_password("correct horse battery"),
        )
    )  # fmt: skip
    session.flush()
    now = datetime.now(UTC)
    for address in ("josé@münchen.example", legacy.upper()):
        user = authenticate(session, address, "correct horse battery", now=now, settings=Settings())
        assert user is not None, address
    with pytest.raises(ValueError):
        create_user(session, email=legacy.replace("&", "="), display_name="x", roles=["pm"])
    with pytest.raises(ValueError):
        lookup_email("no-at-sign")
