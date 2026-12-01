"""``WorkerContext.reference(s)``: handlers see the active reference upload without a restart."""

from datetime import date
from pathlib import Path

from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import ReferenceUpload
from reno_agents.jobs.worker import WorkerContext
from reno_agents.media.store import LocalMediaStore
from reno_agents.notify.base import LogNotifier
from reno_agents.reference import Reference, load_reference
from reno_agents.services import reference_admin

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
TODAY = date(2026, 12, 1)


def _count(ref: Reference) -> int:
    return len(ref.catalog.active(TODAY))


def test_worker_context_reference_follows_the_active_upload(
    session: Session, tmp_path: Path
) -> None:
    reference_admin.clear_cache()
    settings = Settings(
        inventory_csv=SAMPLE / "inventory.csv",
        labor_csv=SAMPLE / "labor_rates.csv",
        tier_rules_path=REPO / "config" / "tier_rules.toml",
    )
    ref = load_reference(settings)
    ctx = WorkerContext(
        settings=settings, store=LocalMediaStore(tmp_path), ref=ref, notifier=LogNotifier(),
        today=lambda: date(2026, 12, 1),
    )  # fmt: skip
    assert ctx.reference(session) is ref  # no upload: the reference loaded at start-up

    lines = (SAMPLE / "inventory.csv").read_text(encoding="utf-8").splitlines(keepends=True)
    session.add(
        ReferenceUpload(kind="inventory", content="".join(lines[:-1]), sha256="0" * 64,
                        row_count=len(lines) - 2, active=True)
    )  # fmt: skip
    session.flush()
    updated = ctx.reference(session)
    assert _count(updated) == _count(ref) - 1
    assert updated.tier_rules is ref.tier_rules and updated.labor is ref.labor
