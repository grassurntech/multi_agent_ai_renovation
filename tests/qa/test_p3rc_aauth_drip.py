# ruff: noqa: F811
"""P3RC-AAUTH: slow clients against a real uvicorn server.

A request whose body arrives slowly must not hold SQLite's single write lock while it waits (the
transaction of a POST starts with ``BEGIN IMMEDIATE`` at the first read, which is the role check).
Each test opens a raw socket, sends the headers and part of the body, then checks that another
writer can commit at once; the last one also deactivates the sender while the body is in flight.
"""

import contextlib
import socket
import sqlite3
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
import uvicorn
from sqlalchemy import func, select
from test_p3qa_aauth_support import SAMPLE, Env, _load, assign, csrf
from test_p3qa_fweb_support import login as fweb_login
from test_p3rc_aauth_race import _fast, client_for, fenv  # noqa: F401

from reno_agents.db.models import ReferenceUpload

qa_support = _load("qa_support")
BOUNDARY = "----rcboundary"


class Live:
    def __init__(self, env: Env) -> None:
        cfg = uvicorn.Config(env.app, host="127.0.0.1", port=0, log_level="error", lifespan="off")
        self.server = uvicorn.Server(cfg)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(100):
            if self.server.started:
                break
            time.sleep(0.05)
        self.port = self.server.servers[0].sockets[0].getsockname()[1]

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(5)


@pytest.fixture
def live(fenv: Env) -> Iterator[Live]:
    lv = Live(fenv)
    try:
        yield lv
    finally:
        lv.stop()


def _cookie(client: Any) -> str:
    return "; ".join(f"{k}={v}" for k, v in client.cookies.items())


def _multipart(filename: str, content: bytes, fields: dict[str, str] | None = None) -> bytes:
    parts = b""
    for k, v in (fields or {}).items():
        parts += (f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'
                   ).encode()  # fmt: skip
    parts += (f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; '
              f'filename="{filename}"\r\nContent-Type: text/csv\r\n\r\n').encode()  # fmt: skip
    return parts + content + f"\r\n--{BOUNDARY}--\r\n".encode()


def _open(port: int, path: str, cookie: str, body: bytes, send_first: int) -> socket.socket:
    sock = socket.create_connection(("127.0.0.1", port), timeout=15)
    head = (f"POST {path} HTTP/1.1\r\nHost: x\r\nCookie: {cookie}\r\n"
            f"Content-Type: multipart/form-data; boundary={BOUNDARY}\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode()  # fmt: skip
    sock.sendall(head + body[:send_first])
    return sock


def _can_write(db_path: str) -> bool:
    conn = sqlite3.connect(db_path, timeout=0.5)
    try:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


def _read_status(sock: socket.socket) -> int:
    data = b""
    with contextlib.suppress(OSError):
        while b"\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
    try:
        return int(data.split(b" ", 2)[1])
    except (IndexError, ValueError):
        return 0


def test_dripping_admin_upload_does_not_hold_the_write_lock(fenv: Env, live: Live) -> None:
    admin = fenv.user("admin")
    c, tok = client_for(fenv, admin.email)
    body = _multipart("inv.csv", (SAMPLE / "inventory.csv").read_bytes())
    sock = _open(live.port, f"/admin/reference/inventory?csrf_token={tok}", _cookie(c), body, 200)
    try:
        time.sleep(0.5)  # the role check has run; the body is stuck mid-way
        assert _can_write(fenv.engine.url.database), "a half-sent admin upload holds the write lock"
    finally:
        sock.close()


def test_dripping_media_upload_does_not_hold_the_write_lock(fenv: Env, live: Live) -> None:
    world = qa_support.make_qa_unit(fenv.factory, code="DRIP-1")
    user = fenv.user("field_inspector")
    assign(fenv.factory, world.unit_id, user)
    c, tok = client_for(fenv, user.email)
    body = _multipart("a.jpg", b"\xff\xd8\xff" + b"x" * 5000, {"phase": "after", "room": "Kitchen"})
    sock = _open(live.port, f"/units/{world.unit_id}/media?csrf_token={tok}", _cookie(c), body, 300)
    try:
        time.sleep(0.5)
        assert _can_write(fenv.engine.url.database), "a half-sent media upload holds the write lock"
    finally:
        sock.close()


@pytest.mark.parametrize(
    "path",
    ["/units/{u}/start", "/units/{u}/complete", "/units/{u}/qa/rerun", "/admin/users",
     "/units/{u}/assess"],
)  # fmt: skip
def test_dripping_multipart_post_to_a_form_route_does_not_hold_the_write_lock(
    fenv: Env, live: Live, path: str
) -> None:
    world = qa_support.make_qa_unit(fenv.factory, code="DRIP-2")
    user = fenv.user("admin", "pm", "qa_reviewer", "asset_manager")
    assign(fenv.factory, world.unit_id, user)
    c, tok = client_for(fenv, user.email)
    body = _multipart("x.bin", b"x" * 5000, {"email": "a@example.com"})
    sock = _open(live.port, path.format(u=world.unit_id) + f"?csrf_token={tok}", _cookie(c),
                 body, 200)  # fmt: skip
    try:
        time.sleep(0.5)
        assert _can_write(fenv.engine.url.database), f"half-sent POST {path} holds the write lock"
    finally:
        sock.close()


def test_admin_deactivated_while_the_upload_body_is_in_flight_stores_nothing(
    fenv: Env, live: Live
) -> None:
    boss, victim = fenv.user("admin"), fenv.user("admin")
    cb, tb = client_for(fenv, boss.email)
    cv, tv = client_for(fenv, victim.email)
    data = (SAMPLE / "inventory.csv").read_bytes()
    body = _multipart("inv.csv", data)
    sock = _open(live.port, f"/admin/reference/inventory?csrf_token={tv}", _cookie(cv), body, 300)
    try:
        time.sleep(0.5)
        r = cb.post(f"/admin/users/{victim.id}/deactivate", data={"csrf_token": tb})
        assert r.status_code == 303
        sock.sendall(body[300:])
        status = _read_status(sock)
    finally:
        sock.close()
    with fenv.factory() as s:
        stored = s.scalar(select(func.count()).select_from(ReferenceUpload)) or 0
    assert stored == 0, f"a deactivated admin's upload was stored (status {status})"
    assert status in (303, 401, 403), status
    _ = (csrf, fweb_login)
