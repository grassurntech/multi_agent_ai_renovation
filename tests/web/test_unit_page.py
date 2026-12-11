"""The unit page and its section partials (Phase 3 Task 8): ``GET /units/{id}``."""

import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from assign_support import assign, seated
from conftest import LoginAs, login
from fastapi.testclient import TestClient
from seed_units import (
    add_approval,
    add_baseline,
    add_frame,
    add_issue,
    add_line,
    add_media,
    add_task,
    add_unit,
    media_ids_in,
)
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.models import (
    Activity,
    CostEntry,
    Job,
    PoLine,
    PurchaseOrder,
    StageEvent,
    User,
)
from reno_agents.domain.enums import Stage
from reno_agents.media.store import MediaStore
from reno_agents.services.assignment import set_people
from reno_agents.timeutil import local_today

SECTIONS = (
    "overview",
    "media",
    "issues",
    "plan",
    "approvals",
    "roadmap",
    "pos",
    "budget",
    "timeline",
    "audit",
    "jobs",
)


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    """Whoever signs in here is on the units that exist at that moment."""
    return seated(login_as, factory)


def section_ids(html: str) -> list[str]:
    return re.findall(r'<section[^>]* id="sec-([a-z]+)"', html)


@pytest.mark.parametrize("stage", [s.value for s in Stage])
def test_unit_page_sections_render_for_each_stage(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
    stage: str,
) -> None:
    today = local_today(web_settings)
    unit_id = add_unit(factory, "ST-1", stage=stage, label="Stage unit")
    add_issue(factory, unit_id, description="Cracked tile")
    line = add_line(factory, unit_id, total="800.00")
    add_task(factory, unit_id, line, start=today, finish=today + timedelta(days=2))
    add_baseline(factory, unit_id, finish=today + timedelta(days=9))
    add_approval(factory, unit_id, decision="approved")
    login_as("pm")
    page = client.get(f"/units/{unit_id}")
    assert page.status_code == 200
    assert section_ids(page.text) == list(SECTIONS)
    assert "ST-1" in page.text and "Stage unit" in page.text
    assert f"badge stage-{stage}" in page.text
    for name in SECTIONS:  # every partial renders on its own too
        partial = client.get(f"/units/{unit_id}/_{name}")
        assert partial.status_code == 200, name
        # The jobs partial is the block inside its card, so it can replace itself while polling.
        assert section_ids(partial.text) == ([] if name == "jobs" else [name])
        assert ('id="job-status"' in partial.text) == (name == "jobs")
        assert "<html" not in partial.text


def test_unit_page_for_a_bare_draft_unit_says_what_is_missing(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = add_unit(factory, "EMPTY-1")
    login_as("pm")
    page = client.get(f"/units/{unit_id}").text
    for text in ("No photos yet", "No issues", "No tasks yet", "No purchase orders", "No jobs"):
        assert text in page


def test_unknown_unit_and_unknown_section_are_404(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = add_unit(factory, "NF-1")
    login_as("pm")
    assert client.get("/units/does-not-exist").status_code == 404
    assert client.get("/units/does-not-exist/_media").status_code == 404
    assert client.get(f"/units/{unit_id}/_nothing").status_code == 404


def test_hostile_issue_text_escaped_on_unit_page(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
) -> None:
    unit_id = add_unit(factory, "H-1", label="<b>bold</b>")
    add_issue(
        factory,
        unit_id,
        room="<script>alert('room')</script>",
        description="<script>alert(1)</script>",
        category='"><img src=x onerror=alert(2)>',
    )
    line = add_line(factory, unit_id, description="<script>alert('line')</script>")
    add_task(factory, unit_id, line)
    add_approval(factory, unit_id, note="<script>alert('note')</script>")
    login_as("pm")
    for url in (f"/units/{unit_id}", f"/units/{unit_id}/_issues", f"/units/{unit_id}/_roadmap"):
        page = client.get(url).text
        assert "<script>alert" not in page
        assert "<img src=x" not in page
        assert "<b>bold</b>" not in page
    full = client.get(f"/units/{unit_id}").text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in full  # still shown, as text
    assert "&lt;script&gt;alert(&#39;note&#39;)&lt;/script&gt;" in full


def test_removed_issues_are_not_listed(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = add_unit(factory, "RM-1")
    add_issue(factory, unit_id, description="Visible problem")
    add_issue(factory, unit_id, description="Removed problem", removed=True)
    login_as("pm")
    page = client.get(f"/units/{unit_id}/_issues").text
    assert "Visible problem" in page
    assert "Removed problem" not in page


def test_low_confidence_issue_is_tagged(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = add_unit(factory, "LC-1")
    add_issue(factory, unit_id, description="Maybe a stain", needs_review=True)
    login_as("pm")
    assert "needs a human look" in client.get(f"/units/{unit_id}/_issues").text


def test_evidence_link_has_timestamp_fragment(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    app: object,
) -> None:
    store: MediaStore = app.state.store  # type: ignore[attr-defined]
    unit_id = add_unit(factory, "EV-1")
    video = add_media(factory, store, unit_id, kind="video", room="Bath 1")
    photo = add_media(factory, store, unit_id, kind="photo", room="Kitchen")
    add_issue(factory, unit_id, description="Leak", evidence=(video, "12.50"))
    add_issue(factory, unit_id, description="Crack", evidence=(photo, None))
    login_as("pm")
    page = client.get(f"/units/{unit_id}/_issues").text
    assert f'href="/units/{unit_id}/media/{video}/view?back=unit&amp;t=12.5"' in page
    assert f'href="/units/{unit_id}/media/{photo}/view?back=unit"' in page  # no timestamp


def test_evidence_naming_another_units_media_is_not_linked(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    app: object,
) -> None:
    store: MediaStore = app.state.store  # type: ignore[attr-defined]
    mine = add_unit(factory, "EV-MINE")
    theirs = add_unit(factory, "EV-THEIRS")
    foreign = add_media(factory, store, theirs)
    add_issue(factory, mine, description="Odd", evidence=(foreign, "1.0"))
    login_as("pm")
    assert foreign not in client.get(f"/units/{mine}").text


def test_gallery_groups_media_by_phase_then_room(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    app: object,
) -> None:
    store: MediaStore = app.state.store  # type: ignore[attr-defined]
    unit_id = add_unit(factory, "G-1")
    after_kitchen = add_media(factory, store, unit_id, phase="after", room="Kitchen")
    before_bath = add_media(factory, store, unit_id, phase="before", room="Bath 1")
    before_kitchen = add_media(factory, store, unit_id, phase="before", room="Kitchen")
    progress = add_media(factory, store, unit_id, phase="progress", room=None)
    login_as("pm")
    page = client.get(f"/units/{unit_id}/_media").text
    order = media_ids_in(page, unit_id)
    assert order == [before_kitchen, before_bath, progress, after_kitchen]  # intake room order
    assert page.index("Before") < page.index("Progress") < page.index("After")
    assert f'src="/units/{unit_id}/media/{before_kitchen}/thumb"' in page
    assert 'loading="lazy"' in page


def test_budget_section_shows_approved_actual_and_variance(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
) -> None:
    unit_id = add_unit(factory, "BU-1", stage="in_progress")
    line = add_line(factory, unit_id, description="Paint walls", total="1000.00")
    other = add_line(factory, unit_id, description="Floor", total="500.00", status="done")
    add_line(factory, unit_id, description="Not approved yet", total="9999.00", status="proposed")
    with factory() as s:
        s.add(CostEntry(scope_line_id=line, kind="materials", amount=Decimal("250.00")))
        s.add(CostEntry(scope_line_id=line, kind="labor", amount=Decimal("100.50")))
        s.add(CostEntry(scope_line_id=other, kind="labor", amount=Decimal("620.00")))
        s.commit()
    login_as("pm")
    page = client.get(f"/units/{unit_id}/_budget").text
    assert 'data-line-actual="350.50"' in page
    assert 'data-line-approved="1,000.00"' in page
    assert 'data-line-variance="-649.50"' in page  # actual minus approved
    assert 'data-line-actual="620.00"' in page
    assert 'data-line-variance="120.00"' in page
    assert 'data-total-approved="1,500.00"' in page
    assert 'data-total-actual="970.50"' in page
    assert "Not approved yet" not in page  # only approved and done lines are budget lines


def test_plan_section_groups_lines_by_tier_and_links_to_the_plan_page(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = add_unit(factory, "PL-1", stage="planned")
    add_line(
        factory, unit_id, description="Big job", tier="high", total="3000.00", status="proposed"
    )
    add_line(
        factory, unit_id, description="Small job", tier="low", total="100.00", status="proposed"
    )
    add_line(factory, unit_id, description="Left out", tier="low", total="50.00", included=False)
    login_as("pm")
    page = client.get(f"/units/{unit_id}/_plan").text
    assert f'href="/units/{unit_id}/plan"' in page
    assert page.index("Big job") < page.index("Small job")
    assert 'data-tier="high" data-total="3,000.00"' in page
    assert 'data-tier="low" data-total="100.00"' in page  # excluded lines don't count


def test_roadmap_groups_tasks_by_trade_with_planned_and_projected_dates(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
) -> None:
    today = local_today(web_settings)
    unit_id = add_unit(factory, "RO-1", stage="in_progress", approved_on=today)
    paint = add_line(factory, unit_id, description="Paint job")
    demo = add_line(factory, unit_id, description="Demo job")
    add_task(
        factory,
        unit_id,
        paint,
        trade="paint",
        hours="8",
        start=date(2030, 1, 7),
        finish=date(2030, 1, 7),
    )
    add_task(
        factory, unit_id, demo, trade="demo", hours="8", status="done",
        start=date(2030, 1, 2), finish=date(2030, 1, 2), done_on=date(2030, 1, 3),
    )  # fmt: skip
    login_as("pm")
    page = client.get(f"/units/{unit_id}/_roadmap").text
    assert page.index("Demo") < page.index("Paint")  # trade order, not creation order
    assert 'data-planned="2030-01-07 to 2030-01-07"' in page
    assert re.search(r'data-projected="\d{4}-\d{2}-\d{2} to \d{4}-\d{2}-\d{2}"', page)
    assert "done 2030-01-03" in page


def test_pos_section_lists_orders_and_links_to_each(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
) -> None:
    unit_id = add_unit(factory, "PO-1", stage="approved")
    line = add_line(factory, unit_id)
    with factory() as s:
        po = PurchaseOrder(
            unit_id=unit_id, supplier="Example Supply <b>Co</b>", total=Decimal("420.00")
        )
        s.add(po)
        s.flush()
        s.add(
            PoLine(
                po_id=po.id,
                scope_line_id=line,
                sku="SKU-1",
                qty=3,
                unit_cost=Decimal("140"),
                amount=Decimal("420"),
            )
        )
        s.commit()
        po_id = po.id
    login_as("pm")
    page = client.get(f"/units/{unit_id}/_pos").text
    assert f'href="/units/{unit_id}/pos/{po_id}"' in page
    assert "420.00" in page and "draft" in page
    assert "<b>Co</b>" not in page


def test_audit_log_merges_stage_events_and_activity_by_time(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
) -> None:
    unit_id = add_unit(factory, "AU-1")
    base = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)
    with factory() as s:
        s.add(
            StageEvent(
                unit_id=unit_id, event="assessor_run", from_stage="draft", to_stage="assessed",
                note="first", at=base,
            )
        )  # fmt: skip
        s.add(
            Activity(
                unit_id=unit_id, action="task_status_set",
                detail={"status": "done", "note": "<script>x</script>"},
                at=base + timedelta(hours=1),
            )
        )  # fmt: skip
        s.add(
            StageEvent(
                unit_id=unit_id, event="planner_run", from_stage="assessed", to_stage="planned",
                at=base + timedelta(hours=2),
            )
        )  # fmt: skip
        s.commit()
    login_as("pm")
    page = client.get(f"/units/{unit_id}/_audit").text
    assert (
        page.index("assessed → planned")
        < page.index("task_status_set")
        < page.index("draft → assessed")
    )
    assert "<script>x</script>" not in page  # activity detail is escaped text


def test_jobs_section_shows_status_and_error_only_to_admins(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    app: object,
    make_user: Callable[..., User],
) -> None:
    unit_id = add_unit(factory, "JB-1")
    with factory() as s:
        s.add(
            Job(kind="assess_unit", unit_id=unit_id, status="failed", error="boom: secret detail")
        )
        s.add(Job(kind="plan_unit", unit_id=unit_id, status="queued"))
        s.commit()
    login_as("pm")
    page = client.get(f"/units/{unit_id}/_jobs").text
    # GET /units/{id}/_jobs is served by the upload task's jobs route (labels, retry, admin-only
    # error); this unit page's own inline section renders the same ``#job-status`` block.
    assert "Assessor" in page and "Failed" in page and "Planner" in page and "Queued" in page
    assert "secret detail" not in page
    # While a job is unfinished the section polls itself.
    assert f'hx-get="/units/{unit_id}/_jobs"' in page and 'hx-trigger="every 3s"' in page

    with TestClient(app, follow_redirects=False) as admin_client:  # type: ignore[arg-type]
        admin = make_user("admin")
        assert login(admin_client, admin.email) == 303
        admin_page = admin_client.get(f"/units/{unit_id}/_jobs")
        assert admin_page.status_code == 200
        assert "secret detail" in admin_page.text


def test_jobs_section_stops_polling_when_nothing_is_unfinished(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = add_unit(factory, "JB-2")
    with factory() as s:
        s.add(Job(kind="assess_unit", unit_id=unit_id, status="done"))
        s.commit()
    login_as("pm")
    assert "every 3s" not in client.get(f"/units/{unit_id}/_jobs").text


def test_header_shows_pm_and_role_gated_links(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
) -> None:
    pm = login_as("pm")
    unit_id = add_unit(factory, "HD-1", pm_user_id=pm.id)
    page = client.get(f"/units/{unit_id}").text
    assert pm.display_name in page
    assert f'href="/upload?unit_id={unit_id}"' in page  # a PM can upload


def test_timeline_lists_milestones(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = add_unit(
        factory,
        "TL-1",
        stage="complete",
        approved_on=date(2026, 11, 2),
        completed_on=date(2026, 11, 20),
    )
    add_baseline(factory, unit_id, start=date(2026, 11, 3), finish=date(2026, 11, 18))
    login_as("pm")
    page = client.get(f"/units/{unit_id}/_timeline").text
    for text in ("2026-11-02", "2026-11-03", "2026-11-18", "2026-11-20"):
        assert text in page


def test_video_without_a_frame_gets_a_placeholder_not_a_broken_thumbnail(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    app: object,
) -> None:
    store: MediaStore = app.state.store  # type: ignore[attr-defined]
    unit_id = add_unit(factory, "VP-1")
    bare = add_media(factory, store, unit_id, kind="video", room="Living")
    framed = add_media(factory, store, unit_id, kind="video", room="Kitchen", phase="after")
    add_frame(factory, store, framed, unit_id)
    login_as("pm")
    page = client.get(f"/units/{unit_id}/_media").text
    assert f"/media/{bare}/thumb" not in page
    assert f"/media/{framed}/thumb" in page
    assert "No preview" in page


def _head(page: str) -> str:
    return page.split('class="unit-head"', 1)[1].split("</header>", 1)[0]


def test_header_has_plan_and_issues_buttons(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    user = login_as("pm")
    unit_id = add_unit(factory, "HB-1", stage="planned", pm_user_id=user.id)
    head = _head(client.get(f"/units/{unit_id}").text)
    assert f'class="btn btn-primary btn-sm" href="/units/{unit_id}/plan"' in head
    assert f'href="/units/{unit_id}/issues"' in head


def test_plan_button_is_primary_for_any_pm_while_the_unit_has_none(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = add_unit(factory, "HB-2", stage="planned")
    login_as("pm")
    head = _head(client.get(f"/units/{unit_id}").text)
    assert f'class="btn btn-primary btn-sm" href="/units/{unit_id}/plan"' in head


@pytest.mark.parametrize(
    ("roles", "stage"),
    [(("asset_manager",), "planned"), (("pm", "admin"), "planned"), (("pm",), "approved")],
)
def test_plan_button_is_secondary_for_everyone_else(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    make_user: Callable[..., User],
    roles: tuple[str, ...],
    stage: str,
) -> None:
    owner = make_user("pm")
    viewer = login_as(*roles)
    pm_id = viewer.id if stage == "approved" else owner.id
    unit_id = add_unit(factory, "HB-3", stage=stage, pm_user_id=pm_id)
    if "asset_manager" in roles:
        assign(factory, unit_id, viewer)
    head = _head(client.get(f"/units/{unit_id}").text)
    assert f'class="btn btn-ghost btn-sm" href="/units/{unit_id}/plan"' in head


@pytest.mark.parametrize(("role", "stage"), [("pm", "draft"), ("pm", "assessed")])
def test_unplanned_unit_has_no_plan_button(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    role: str,
    stage: str,
) -> None:
    unit_id = add_unit(factory, "HB-4", stage=stage)
    login_as(role)
    head = _head(client.get(f"/units/{unit_id}").text)
    assert f"/units/{unit_id}/plan" not in head
    assert f'href="/units/{unit_id}/issues"' in head


@pytest.mark.parametrize("role", ["field_inspector", "qa_reviewer"])
def test_header_buttons_follow_roles(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], role: str
) -> None:
    unit_id = add_unit(factory, "HB-5", stage="planned")
    login_as(role)
    head = _head(client.get(f"/units/{unit_id}").text)
    assert f"/units/{unit_id}/plan" not in head
    assert (f'href="/units/{unit_id}/issues"' in head) == (role == "field_inspector")


def test_section_links_use_jump_nav(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = add_unit(factory, "JN-1")
    login_as("pm")
    assert '<nav class="jump-nav"' in client.get(f"/units/{unit_id}").text


def test_the_unit_page_scopes_its_raised_buttons(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = add_unit(factory, "RB-1")
    login_as("pm")
    html = client.get(f"/units/{unit_id}").text
    start = html.index('<div class="unit-page">')
    assert start < html.index('<header class="unit-head">') < html.index('<nav class="jump-nav"')


def test_audit_log_names_the_people_in_a_change_never_their_ids(
    client: TestClient, make_user: Callable[..., User], factory: sessionmaker[Session]
) -> None:
    admin, inspector = make_user("admin"), make_user("field_inspector")
    unit_id = add_unit(factory, "U-PPL-1")
    with factory() as s:
        set_people(s, unit_id, actor_id=admin.id, changes={"inspector": (None, inspector.id)})
        s.commit()
    assert login(client, admin.email) == 303
    page = client.get(f"/units/{unit_id}/_audit").text
    assert f"Field inspector: Not assigned → {inspector.display_name}" in page
    assert inspector.id not in page and "people_changed" not in page
