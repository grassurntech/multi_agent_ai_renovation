# ruff: noqa: E402, F811, E501
"""P3RC-FWEB: a slow request must not hold SQLite's one write lock while another person writes.

On the file database, with ``make_engine``'s transactions (every POST starts with BEGIN IMMEDIATE,
a GET starts lazily), a slow GET, a slow upload body, a slow admin CSV body and unknown-email
logins must all leave a concurrent write fast. A write that waited the whole slow request out would
take about as long as the slow request does.
"""

import threading
import time
from collections.abc import Callable
from typing import Any

import pytest
import test_p3rc_fweb_support  # noqa: F401  # first: it puts tests/web on sys.path
from sqlalchemy import func, select
from test_p3rc_fweb_support import (  # noqa: F401  (fixtures are used by name)
    Env,
    _fast_hash,
    _pin_today,
    env,
    env_factory,
    jpeg,
    race,
)
from upload_helpers import asgi_post, field, file_part_head

from reno_agents import passwords
from reno_agents.db.models import Unit

SLOW = 2.0  # seconds the slow request lasts
FAST = 1.0  # a write must finish within this while the slow one runs


def _unit(env: Env, code: str = "BLK-1", stage: str = "draft") -> str:
    with env.factory() as s:
        unit = Unit(code=code, label="Blocking", stage=stage)
        s.add(unit)
        s.commit()
        made = unit.id
    env.seat()
    return made


def _write_during(
    env: Env, slow: Callable[[], Any], *, start_after: float = 0.4
) -> tuple[Any, float, Any]:
    """Start ``slow`` on a thread; after ``start_after`` s time one PM write. Returns
    (slow result, write seconds, write response)."""
    writer = env.browser(env.user("pm"))
    token = writer.token()
    out: dict[str, Any] = {}

    def run_slow() -> None:
        try:
            out["slow"] = slow()
        except BaseException as exc:  # noqa: BLE001
            out["slow"] = exc

    thread = threading.Thread(target=run_slow)
    thread.start()
    time.sleep(start_after)
    began = time.monotonic()
    resp = writer.post(
        "/units", {"code": "BLK-W", "label": "written during the slow request"}, token=token
    )
    took = time.monotonic() - began
    thread.join(timeout=60)
    assert not thread.is_alive()
    return out["slow"], took, resp


def test_a_slow_get_does_not_hold_the_write_lock(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from reno_agents.web.routes import issues

    pm = env.browser(env.user("pm"))
    unit_id = _unit(env, stage="assessed")
    real = issues._context

    def slow_context(*a: Any, **k: Any) -> Any:
        out = real(*a, **k)
        time.sleep(SLOW)  # the page has read what it needs; rendering is slow
        return out

    monkeypatch.setattr(issues, "_context", slow_context)
    slow, took, resp = _write_during(env, lambda: pm.get(f"/units/{unit_id}/issues"))
    assert slow.status_code == 200
    assert resp.status_code == 303
    assert took < FAST, f"a write waited {took:.2f}s behind a slow GET"
    assert env.bad == []


def test_a_slow_get_that_stays_inside_the_session_still_lets_a_writer_in(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sleep *between two reads* of one GET (a lazy transaction must not have started)."""
    from reno_agents.web.routes import issues

    pm = env.browser(env.user("pm"))
    unit_id = _unit(env, stage="assessed")
    real = issues._live_issues

    def slow_live(*a: Any, **k: Any) -> Any:
        time.sleep(SLOW)
        return real(*a, **k)

    monkeypatch.setattr(issues, "_live_issues", slow_live)
    slow, took, resp = _write_during(env, lambda: pm.get(f"/units/{unit_id}/issues"))
    assert slow.status_code == 200 and resp.status_code == 303
    assert took < FAST, f"a write waited {took:.2f}s behind a slow GET"


def _slow_chunks(first: bytes, pieces: int, gap: float, tail: bytes) -> Any:
    yield first
    for _ in range(pieces):
        time.sleep(gap)
        yield b"\x01" * 1024
    yield tail


def test_a_slow_upload_body_does_not_hold_the_write_lock(env: Env) -> None:
    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env)
    prelude = field("phase", "before") + field("room", "Kitchen") + file_part_head("slow.jpg")
    tail = f"\r\n--{__import__('upload_helpers').BOUNDARY}--\r\n".encode()
    chunks = _slow_chunks(prelude + jpeg(1)[:200], 4, SLOW / 4, tail)
    token = fi.token()
    slow, took, resp = _write_during(
        env, lambda: asgi_post(env.app, fi.client, f"/units/{unit_id}/media", chunks, csrf=token)
    )
    assert not isinstance(slow, BaseException), slow
    assert resp.status_code == 303
    assert took < FAST, f"a write waited {took:.2f}s behind a slow upload body"
    assert env.bad == []


def test_a_slow_admin_csv_body_does_not_hold_the_write_lock(env: Env) -> None:
    adm = env.browser(env.user("admin"))
    token = adm.token()
    first = (
        b"--"
        + __import__("upload_helpers").BOUNDARY.encode()
        + b'\r\nContent-Disposition: form-data; name="file"; filename="inventory.csv"\r\n'
        b"Content-Type: text/csv\r\n\r\n" + env.settings.inventory_csv.read_bytes()[:500]
    )
    tail = f"\r\n--{__import__('upload_helpers').BOUNDARY}--\r\n".encode()
    chunks = _slow_chunks(first, 4, SLOW / 4, tail)
    slow, took, resp = _write_during(
        env,
        lambda: asgi_post(env.app, adm.client, "/admin/reference/inventory", chunks, csrf=token),
    )
    assert not isinstance(slow, BaseException), slow
    assert resp.status_code == 303
    assert took < FAST, f"a write waited {took:.2f}s behind a slow admin CSV body"


def test_unknown_email_logins_with_real_scrypt_do_not_slow_a_writer(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**14)  # production cost
    attackers = [env.browser() for _ in range(8)]
    tokens = [a.token() for a in attackers]

    def storm() -> Any:
        return race(
            [
                lambda a=a, t=t, i=i: a.client.post(
                    "/login",
                    data={"email": f"nobody{i}@example.com", "password": "x" * 20, "csrf_token": t},
                )
                for i, (a, t) in enumerate(zip(attackers, tokens, strict=True))
            ]
        )

    results, took, resp = _write_during(env, storm, start_after=0.05)
    assert all(r.status_code == 401 for r in results), [
        getattr(r, "status_code", r) for r in results
    ]
    assert resp.status_code == 303
    assert took < FAST, f"a write waited {took:.2f}s behind unknown-email logins"
    assert env.bad == []


def test_many_writers_at_once_all_succeed(env: Env) -> None:
    n = 60
    browsers = [env.browser(env.user("pm")) for _ in range(n)]
    tokens = [b.token() for b in browsers]
    results = race(
        [
            lambda b=b, t=t, i=i: b.post("/units", {"code": f"MANY-{i}", "label": "m"}, token=t)
            for i, (b, t) in enumerate(zip(browsers, tokens, strict=True))
        ]
    )
    assert [getattr(r, "status_code", r) for r in results] == [303] * n
    with env.factory() as s:
        assert s.scalar(select(func.count()).select_from(Unit).where(Unit.code.like("MANY-%"))) == n
    assert env.bad == []


def test_known_account_login_storm_cost_to_a_writer(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Measured, not bounded tightly: wrong-password attempts at a *known* address run scrypt while
    holding the write lock (the UPDATE that counts the attempt). How long does a writer wait?"""
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**14)  # production cost
    victim = env.user("pm", email="victim@example.com")
    attackers = [env.browser() for _ in range(8)]
    tokens = [a.token() for a in attackers]

    def storm() -> Any:
        return race(
            [
                lambda a=a, t=t: a.client.post(
                    "/login",
                    data={"email": victim.email, "password": "wrong-password-123", "csrf_token": t},
                )
                for a, t in zip(attackers, tokens, strict=True)
            ]
        )

    writer = env.browser(env.user("pm"))
    wtokens = [writer.token() for _ in range(1)]
    lat: list[float] = []
    done = threading.Event()

    def writes() -> None:
        i = 0
        while not done.is_set():
            began = time.monotonic()
            r = writer.post("/units", {"code": f"ST-{i}", "label": "w"}, token=wtokens[0])
            lat.append(time.monotonic() - began)
            assert r.status_code == 303
            i += 1

    thread = threading.Thread(target=writes)
    thread.start()
    started = time.monotonic()
    results = storm()
    storm_s = time.monotonic() - started
    done.set()
    thread.join(timeout=30)
    t_pw = time.monotonic()
    passwords.hash_password("x" * 20)
    one_scrypt = time.monotonic() - t_pw
    print(
        f"P3RC-FWEB measure: storm {storm_s:.2f}s, one hash {one_scrypt:.2f}s, "
        f"{len(lat)} writes, max write {max(lat):.2f}s, mean {sum(lat) / len(lat):.2f}s"
    )
    assert [r.status_code for r in results].count(401) >= 5
    assert max(lat) < 5.0, f"a write waited {max(lat):.2f}s behind wrong-password logins"


def _big_inventory(env: Env, target_bytes: int) -> bytes:
    lines = env.settings.inventory_csv.read_text().splitlines()
    header, rows = lines[0], lines[1:]
    out = [header]
    size, n = len(header), 0
    while n < 19_900 and size < target_bytes:
        row = rows[n % len(rows)].split(",")
        row[0] = f"BIG-{n:06d}"
        line = ",".join(row)
        out.append(line)
        size += len(line) + 1
        n += 1
    return ("\n".join(out) + "\n").encode()


def test_a_five_megabyte_inventory_csv_does_not_freeze_writers_for_long(env: Env) -> None:
    """The CSV is parsed and stored inside one write transaction: how long does a writer wait?"""
    adm = env.browser(env.user("admin"))
    csv = _big_inventory(env, 4_900_000)
    token = adm.token()
    began = time.monotonic()

    def upload() -> Any:
        out = adm.client.post(
            "/admin/reference/inventory",
            files={"file": ("inventory.csv", csv, "text/csv")},
            headers={"X-CSRF-Token": token},
        )
        return out, time.monotonic() - began

    (slow, upload_s), took, resp = _write_during(env, upload, start_after=0.3)
    print(
        f"P3RC-FWEB measure: upload {slow.status_code} took {upload_s:.2f}s, writer waited {took:.2f}s"
    )
    assert slow.status_code == 303, slow.text[-500:]
    assert resp.status_code == 303
    assert took < 10, f"a writer waited {took:.2f}s behind one admin CSV upload"


def _hold_write_lock(env: Env, seconds: float) -> threading.Thread:
    """Another process-like writer: BEGIN IMMEDIATE and sit on the lock."""
    ready = threading.Event()

    def hold() -> None:
        with env.engine.connect() as conn:
            conn.exec_driver_sql("SELECT 1")  # BEGIN IMMEDIATE by the engine's begin hook
            conn.exec_driver_sql("UPDATE users SET display_name = display_name")
            ready.set()
            time.sleep(seconds)
            conn.rollback()

    thread = threading.Thread(target=hold)
    thread.start()
    assert ready.wait(5)
    return thread


@pytest.mark.parametrize("htmx", [False, True])
def test_an_upload_waiting_for_the_write_lock_does_not_freeze_the_event_loop(
    env: Env, htmx: bool
) -> None:
    """One event loop serves every request of a process (uvicorn). The result page of an upload
    reads the expired unit and user again; if that read runs on the loop while another writer holds
    SQLite's lock, every request of the process waits (P3RC-FWEB-11). Both requests are sent on ONE
    loop here (a TestClient per person has a loop of its own and would hide it)."""
    import asyncio

    import httpx
    from test_p3rc_fweb_support import BOUNDARY, multipart

    fi, _ = env.signed_in("field_inspector")
    unit_id = _unit(env)
    data = jpeg(5)
    assert (
        fi.upload(unit_id, "before", [("Kitchen", "k.jpg", data)]).status_code == 200
    )  # a duplicate next
    token = fi.token()
    cookies = dict(fi.client.cookies)
    headers = {
        "Content-Type": f"multipart/form-data; boundary={BOUNDARY}",
        "X-CSRF-Token": token,
        **({"HX-Request": "true"} if htmx else {}),
    }
    body = multipart("before", [("Kitchen", "k.jpg", data)])
    holder = _hold_write_lock(env, 2.5)

    async def scenario() -> tuple[int, float]:
        transport = httpx.ASGITransport(app=env.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", cookies=cookies
        ) as c:
            began0 = time.monotonic()
            upload = asyncio.create_task(
                c.post(f"/units/{unit_id}/media", content=body, headers=headers)
            )
            await asyncio.sleep(0.8)
            began = time.monotonic()
            health = await c.get("/healthz")
            waited = time.monotonic() - began
            result = await upload
            print(
                f"P3RC-FWEB measure: upload finished {time.monotonic() - began0:.2f}s after start, healthz waited {waited:.2f}s"
            )
            assert health.status_code == 200
            return result.status_code, waited

    status, waited = asyncio.run(scenario())
    holder.join(timeout=10)
    assert status == 200
    assert waited < 1.0, (
        f"/healthz waited {waited:.2f}s: the event loop was blocked on the database"
    )
