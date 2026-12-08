"""P3RC5: the per-phase file limit under concurrency (re-sends, different files, video, both
SQLite transaction modes, the web route).

Invariants: a phase never holds more rows than the limit; a file that ends up stored is never
refused; no stray stored file; no write lock left behind. ffmpeg is faked. No PostgreSQL.
"""

import hashlib
import io
import os
import random
import re
import sqlite3
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from qa_volume import repo_settings
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents import passwords
from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Media, Unit
from reno_agents.domain.enums import Stage
from reno_agents.media import MediaRejected, intake
from reno_agents.media.store import LocalMediaStore
from reno_agents.media.video import VideoInfo
from reno_agents.services.users import create_user
from reno_agents.web.app import create_app

PASSWORD = "correct horse battery"  # test-only


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**8)

    def strip(src: Path, dst: Path) -> None:
        dst.write_bytes(src.read_bytes())

    monkeypatch.setattr(intake, "strip_video_metadata", strip)
    monkeypatch.setattr(
        intake, "probe", lambda p: VideoInfo(duration_s=Decimal("3"), width=160, height=120)
    )


def png(n: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (n % 256, 40, 90)).save(buf, format="PNG")
    return buf.getvalue()


def mov(n: int) -> bytes:
    return b"\x00\x00\x00\x14ftypqt  " + f"CANARY-7f3a-{n}".encode() * 20


MAKE: dict[str, Callable[[int], bytes]] = {"photo": png, "video": mov}


@dataclass
class Rig:
    settings: Settings
    store: LocalMediaStore
    engine: Engine
    db: Path
    unit_id: str

    def factory(self, lazy: bool) -> sessionmaker[Session]:
        return make_session_factory(self.engine, lazy=lazy)

    def upload(self, data: bytes, *, lazy: bool, phase: str = "after") -> str:
        with self.factory(lazy)() as s:
            got = intake.ingest_file(
                s, self.store, unit_id=self.unit_id, filename="f", data=data, phase=phase,
                room="Kitchen", uploader_id=None, settings=self.settings,
            )  # fmt: skip
            s.commit()
            return got.id

    def rows(self) -> list[Media]:
        with self.factory(True)() as s:
            return list(s.scalars(select(Media)))

    def files(self) -> set[str]:
        root = self.settings.media_root
        return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}

    def check(self, limit: int) -> None:
        rows = self.rows()
        for phase in ("before", "progress", "after"):
            assert sum(m.phase == phase for m in rows) <= limit, phase
        assert self.files() == {m.storage_key for m in rows}, "stray or missing stored file"
        probe = sqlite3.connect(self.db, timeout=0, isolation_level=None)
        try:
            probe.execute("BEGIN IMMEDIATE")  # raises if a write lock was left behind
            probe.execute("ROLLBACK")
        finally:
            probe.close()


def make_rig(tmp_path: Path, limit: int) -> Rig:
    db = tmp_path / "u.sqlite3"
    engine = make_engine(f"sqlite:///{db}")
    Base.metadata.create_all(engine)
    settings = repo_settings(
        media_root=tmp_path / "media",
        max_media_per_unit_phase=limit,
        secret_key="test-secret-key-for-signing-cookies-only",
    )
    with make_session_factory(engine)() as s:
        unit = Unit(code="U-1", label="u")
        s.add(unit)
        s.commit()
        unit_id = unit.id
    return Rig(settings, LocalMediaStore(settings.media_root), engine, db, unit_id)


@pytest.fixture
def build(tmp_path: Path) -> Iterator[Callable[[int], Rig]]:
    made: list[Rig] = []

    def go(limit: int) -> Rig:
        made.append(make_rig(tmp_path, limit))
        return made[-1]

    yield go
    for r in made:
        r.engine.dispose()


# --- random concurrency ------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["lazy", "immediate", "mixed"])
@pytest.mark.parametrize("kind", ["photo", "video"])
@pytest.mark.parametrize("seed", range(5))
def test_control_threads_never_break_the_limit_or_refuse_a_stored_file(
    build: Callable[[int], Rig], mode: str, kind: str, seed: int
) -> None:
    rng = random.Random(f"{mode}-{kind}-{seed}")
    limit = rng.randint(1, 3)
    r = build(limit)
    jobs = [
        (rng.randrange(5), rng.choice(["after", "after", "before"]), rng.random() < 0.5)
        for _ in range(16)
    ]
    gate = threading.Barrier(len(jobs))
    stored: list[tuple[int, str, str]] = []
    refused: list[tuple[int, str]] = []
    errors: list[BaseException] = []

    def go(n: int, phase: str, coin: bool) -> None:
        lazy = mode == "lazy" or (mode == "mixed" and coin)
        try:
            gate.wait()
            stored.append((n, phase, r.upload(MAKE[kind](n), lazy=lazy, phase=phase)))
        except MediaRejected:
            refused.append((n, phase))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=go, args=j) for j in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    assert errors == []
    r.check(limit)
    have = {(m.sha256, m.phase): m.id for m in r.rows()}
    # Re-encoded photos: learn each source's stored hash from a successful answer.
    ids = {m.id: m.sha256 for m in r.rows()}
    sha_of = {n: ids[i] for n, _p, i in stored}
    if kind == "video":
        sha_of = {n: hashlib.sha256(mov(n)).hexdigest() for n in range(5)}
    for n, phase, media_id in stored:
        assert have[(sha_of[n], phase)] == media_id
    for n, phase in refused:
        assert (sha_of.get(n), phase) not in have, ("a stored file was refused", n, phase)


# --- forced interleavings through the web route (lazy transactions) -----------------------------


def _client(r: Rig) -> tuple[TestClient, str]:
    factory = make_session_factory(r.engine)  # the web app's default: BEGIN IMMEDIATE
    with factory() as s:
        pm = create_user(
            s, email="pm@example.com", display_name="pm", roles=["pm"], password=PASSWORD
        )
        unit = s.get(Unit, r.unit_id)
        assert unit is not None
        unit.pm_user_id = pm.id
        s.commit()
    client = TestClient(create_app(r.settings, factory, r.store), follow_redirects=False)

    def token() -> str:
        found = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/login").text)
        assert found
        return found.group(1)

    data = {"email": "pm@example.com", "password": PASSWORD, "csrf_token": token()}
    assert client.post("/login", data=data).status_code == 303
    return client, token()


def _post(client: TestClient, token: str, unit_id: str, files: list[bytes]) -> Any:
    return client.post(
        f"/units/{unit_id}/media",
        headers={"X-CSRF-Token": token, "HX-Request": "true"},
        data={"phase": "after", "room": "Kitchen"},
        files=[("file", (f"f{i}", data)) for i, data in enumerate(files)],
    )


def _states(resp: Any) -> list[str]:
    return re.findall(r'data-state="([a-z]+)"', resp.text)


def _inject(
    monkeypatch: pytest.MonkeyPatch, r: Rig, point: str, action: Callable[[], None]
) -> list[bool]:
    """Run ``action`` once, as another request would, at ``point`` of the next upload."""
    fired: list[bool] = []

    def once() -> None:
        if not fired:
            fired.append(True)
            action()

    if point == "before-count":  # after the first look for its own bytes, before the count
        check = intake._check_can_add

        def counted(*a: Any, **k: Any) -> None:
            if not k["lock"]:
                once()
            check(*a, **k)

        monkeypatch.setattr(intake, "_check_can_add", counted)
    else:  # after the file reached the store, before the write lock
        for name in ("put", "put_file"):
            real = getattr(r.store, name)

            def put(key: str, value: Any, real: Any = real) -> None:
                real(key, value)
                once()

            monkeypatch.setattr(r.store, name, put)
    return fired


@pytest.mark.parametrize("point", ["before-count", "after-store"])
@pytest.mark.parametrize("kind", ["photo", "video"])
@pytest.mark.parametrize("same", [True, False], ids=["twin", "other"])
def test_control_web_route_when_another_upload_takes_the_last_slot(
    build: Callable[[int], Rig],
    monkeypatch: pytest.MonkeyPatch,
    point: str,
    kind: str,
    same: bool,
) -> None:
    r = build(1)
    client, token = _client(r)
    with client:
        mine = MAKE[kind](1)
        theirs = mine if same else MAKE[kind](2)
        fired = _inject(monkeypatch, r, point, lambda: r.upload(theirs, lazy=False) and None)
        resp = _post(client, token, r.unit_id, [mine])
        assert fired
        assert _states(resp) == (["duplicate"] if same else ["rejected"]), resp.text
        assert resp.status_code == (200 if same else 422)
        assert len(r.rows()) == 1
        r.check(1)
        # A later re-send of the winner, in the same app, is still a duplicate at the limit.
        assert _states(_post(client, token, r.unit_id, [theirs])) == ["duplicate"]
        r.check(1)


@pytest.mark.parametrize("kind", ["photo", "video"])
def test_control_one_request_with_resends_and_new_files_at_the_limit(
    build: Callable[[int], Rig], kind: str
) -> None:
    r = build(2)
    client, token = _client(r)
    make = MAKE[kind]
    with client:
        assert _states(_post(client, token, r.unit_id, [make(1), make(2)])) == ["stored"] * 2
        resp = _post(client, token, r.unit_id, [make(3), make(1), make(4), make(2)])
        assert _states(resp) == ["rejected", "duplicate", "rejected", "duplicate"]
        r.check(2)


def test_control_a_resend_after_qa_passed_mid_upload_adds_nothing(
    build: Callable[[int], Rig], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The twin lands and QA passes between this upload's two early reads: it may be called a
    duplicate, but nothing is added."""
    r = build(5)

    def action() -> None:
        r.upload(png(1), lazy=False)
        with r.factory(False)() as s:
            unit = s.get(Unit, r.unit_id)
            assert unit is not None
            unit.stage = Stage.READY_TO_LEASE.value
            s.commit()

    _inject(monkeypatch, r, "before-count", action)
    r.upload(png(1), lazy=True)
    assert len(r.rows()) == 1
    r.check(5)
