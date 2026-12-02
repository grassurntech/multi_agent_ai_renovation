# ruff: noqa: E402, F811, E501
"""P3RC-FWEB: a mixed load on the SQLite file database. Readers (GET pages, lazy transactions),
writers (POST, BEGIN IMMEDIATE), uploads (lazy, per file) and sign-ins all run at once from many
browsers. Nothing may answer 5xx ("database is locked", a pool timeout), no row may be lost, and
every login must still work.
"""

import random
import threading

import test_p3rc_fweb_support  # noqa: F401  # first: it puts tests/web on sys.path
from sqlalchemy import func, select
from test_p3rc_fweb_support import (  # noqa: F401  (fixtures are used by name)
    Env,
    _fast_hash,
    _pin_today,
    env,
    env_factory,
    jpeg,
)

from reno_agents.db.models import Issue, Media, Unit

WORKERS = 10
STEPS = 25


def test_mixed_readers_writers_uploaders_and_logins_never_5xx(env: Env) -> None:
    pm_user = env.user("pm")
    fi_user = env.user("field_inspector")
    adm_user = env.user("admin")
    with env.factory() as s:
        unit = Unit(code="SOAK-1", label="Soak", stage="assessed")
        s.add(unit)
        s.commit()
        unit_id = unit.id

    counters = {"issue": 0, "photo": 0, "unit": 0}
    lock = threading.Lock()
    failures: list[str] = []

    def worker(n: int) -> None:
        rng = random.Random(n)
        who = [pm_user, fi_user, adm_user][n % 3]
        b = env.browser(who)
        for step in range(STEPS):
            kind = rng.choice(["page", "page", "issue", "photo", "unit", "login", "admin"])
            try:
                if kind == "page":
                    path = rng.choice(
                        [
                            f"/units/{unit_id}",
                            f"/units/{unit_id}/issues",
                            f"/upload?unit_id={unit_id}",
                            "/",
                            "/units/new",
                            f"/units/{unit_id}/_jobs",
                        ]
                    )
                    r = b.get(path)
                elif kind == "issue":
                    r = b.post(
                        f"/units/{unit_id}/issues/add",
                        {
                            "room": "Kitchen",
                            "category": "paint",
                            "description": f"soak {n}-{step}",
                            "severity": "minor",
                        },
                    )
                    if r.status_code == 303:
                        with lock:
                            counters["issue"] += 1
                elif kind == "photo":
                    r = (
                        b.upload(
                            unit_id,
                            "before",
                            [("Kitchen", f"s{n}-{step}.jpg", jpeg(n * 1000 + step))],
                        )
                        if who is not adm_user
                        else b.get("/admin/users")
                    )
                    if r.status_code == 200 and "Stored" in r.text:
                        with lock:
                            counters["photo"] += 1
                elif kind == "unit":
                    r = (
                        b.post("/units", {"code": f"SOAK-{n}-{step}", "label": "s"})
                        if who is not fi_user
                        else b.get("/upload")
                    )
                    if r.status_code == 303:
                        with lock:
                            counters["unit"] += 1
                elif kind == "login":
                    r = env.browser().login(who.email)
                else:
                    r = b.get("/admin/users") if who is adm_user else b.get("/units/new")
                if r.status_code >= 500:
                    failures.append(f"{kind} -> {r.status_code}")
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{kind} raised {type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(WORKERS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=300)
    assert not any(t.is_alive() for t in threads), "a request hung"
    assert failures == [], failures[:10]
    assert env.bad == [], env.bad[:10]
    with env.factory() as s:
        assert (
            s.scalar(select(func.count()).select_from(Issue).where(Issue.unit_id == unit_id))
            == counters["issue"]
        )
        assert (
            s.scalar(select(func.count()).select_from(Media).where(Media.unit_id == unit_id))
            == counters["photo"]
        )
        assert (
            s.scalar(select(func.count()).select_from(Unit).where(Unit.code.like("SOAK-%-%")))
            == counters["unit"]
        )
