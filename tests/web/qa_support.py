"""Builders for the QA screen, PDF and bundle tests: a unit in ``qa_review`` with a pending report.

Everything is stored directly (no model is called): three approved lines (one with no cost), their
issues, before/after media, a PO, one earlier ``superseded`` report and one ``pending`` report
whose verdicts are chosen by the test.
"""

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.models import (
    Baseline,
    Issue,
    IssueEvidence,
    Media,
    PoLine,
    PurchaseOrder,
    QaReport,
    ScopeLine,
    Unit,
)

HOSTILE = "<script>alert(1)</script>"
FORMULA = '=HYPERLINK("http://example.com","x")'


@dataclass
class QaWorld:
    unit_id: str
    report_id: str  # the pending report
    old_report_id: str  # the superseded one
    lines: dict[str, str] = field(default_factory=dict)  # name -> scope line id
    media: dict[str, str] = field(default_factory=dict)  # name -> media id
    issues: dict[str, str] = field(default_factory=dict)  # room name -> issue id
    po_id: str = ""


def _media(unit_id: str, phase: str, room: str, kind: str = "photo") -> Media:
    key = f"{phase}-{room}-{kind}"
    return Media(
        unit_id=unit_id,
        phase=phase,
        room=room,
        kind=kind,
        mime="image/jpeg" if kind == "photo" else "video/mp4",
        storage_key=f"{unit_id}/{key}",
        sha256=key.ljust(64, "0")[:64],
        bytes=10,
        width=10,
        height=10,
        duration_s=None if kind == "photo" else Decimal("12"),
    )


def seed_qa(
    factory: sessionmaker[Session],
    unit_id: str,
    *,
    pm_user_id: str | None = None,
    result: str = "flagged",
    verdicts: dict[str, str] | None = None,
    scope_pct: str = "100.00",
    photo_pct: str = "0.00",
    budget_pct: str = "5.00",
    timeline_pct: str = "12.50",
    with_mismatch: bool = False,
    summary: str = "Kitchen paint done; the dishwasher is missing.",
    description_of_trim: str = "Replace trim",
    report_flags: tuple[str, ...] = ("scope",),
    report_id: str | None = None,
) -> QaWorld:
    """Move ``unit_id`` to ``qa_review`` and give it records plus a pending and a superseded report.

    ``verdicts`` maps ``paint``/``trim``/``dish`` to a ``LineVerdict`` value (defaults: paint done,
    trim partial, dish missing). ``dish`` has no cost, so a miss on it is the zero-cost case.
    ``with_mismatch`` adds a fourth line, ``mismatch`` (verdict ``installed_mismatch``).
    """
    verdicts = {
        "paint": "done_as_specified",
        "trim": "partial",
        "dish": "missing",
        "mismatch": "installed_mismatch",
    } | (verdicts or {})
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        unit.stage = "qa_review"
        unit.pm_user_id = pm_user_id
        unit.completed_on = date(2026, 11, 20)
        s.add(
            Baseline(
                unit_id=unit_id,
                version=1,
                start_on=date(2026, 11, 2),
                planned_finish=date(2026, 11, 18),
                approved_budget=Decimal("800.00"),
            )
        )
        rooms = {"Kitchen": "Kitchen", "Living": "Living"}
        issues: dict[str, Issue] = {}
        for room in rooms:
            issue = Issue(
                unit_id=unit_id,
                room=room,
                category="paint",
                description=f"{room} paint problem",
                severity="moderate",
                est_quantity=Decimal("1"),
                quantity_unit="each",
                confidence=0.9,
                source="assessor",
            )
            s.add(issue)
            issues[room] = issue
        s.flush()

        def line(name: str, issue: Issue, description: str, total: str) -> ScopeLine:
            row = ScopeLine(
                unit_id=unit_id,
                issue_id=issue.id,
                room=issue.room,
                tier="high",
                description=description,
                task_code=None,
                labor_rate=Decimal("0"),
                substitution_group=None,
                primary_sku="PNT-002" if total != "0.00" else None,
                installed_sku=None,
                measured_qty=Decimal("10"),
                qty_unit="sq_ft",
                materials=Decimal(total),
                labor=Decimal("0"),
                total=Decimal(total),
                procurement_needed=total == "0.00",
                included=True,
                status="approved",
            )
            s.add(row)
            s.flush()
            return row

        paint = line("paint", issues["Kitchen"], "Paint the walls", "600.00")
        trim = line("trim", issues["Living"], description_of_trim, "200.00")
        dish = line("dish", issues["Kitchen"], "Install the dishwasher", "0.00")
        mismatch = (
            line("mismatch", issues["Living"], "Swap the faucet", "100.00")
            if with_mismatch
            else None
        )

        media = {
            "before_kitchen": _media(unit_id, "before", "Kitchen"),
            "after_kitchen": _media(unit_id, "after", "Kitchen"),
            "before_living": _media(unit_id, "before", "Living", "video"),
            "after_living": _media(unit_id, "after", "Living"),
        }
        s.add_all(media.values())
        s.flush()
        s.add(
            IssueEvidence(
                issue_id=issues["Kitchen"].id,
                media_id=media["before_kitchen"].id,
                ts_s=None,
            )
        )
        s.add(
            IssueEvidence(
                issue_id=issues["Living"].id,
                media_id=media["before_living"].id,
                ts_s=Decimal("4.5"),
            )
        )

        po = PurchaseOrder(unit_id=unit_id, supplier="Acme Supply", status="issued",
                           total=Decimal("152.00"))  # fmt: skip
        s.add(po)
        s.flush()
        s.add(
            PoLine(
                po_id=po.id,
                scope_line_id=paint.id,
                sku="PNT-002",
                qty=4,
                unit_cost=Decimal("38.00"),
                amount=Decimal("152.00"),
            )
        )

        base = {
            "unit_id": unit_id,
            "scope_pct": Decimal(scope_pct),
            "photo_pct": Decimal(photo_pct),
            "budget_pct": Decimal(budget_pct),
            "timeline_pct": Decimal(timeline_pct),
            "not_verifiable": 0,
            "photos_not_verifiable": 0,
            "not_verifiable_line_ids": [],
            "budget_spent": Decimal("840.00"),
            "budget_approved": Decimal("800.00"),
            "planned_finish": date(2026, 11, 18),
            "actual_finish": date(2026, 11, 20),
            "photo_results": [],
            "model": "test-model",
        }
        old = QaReport(
            **base,
            result="needs_evidence",
            flags=[],
            line_verdicts=[],
            summary="Earlier run, replaced.",
            decision="superseded",
            created_at=datetime(2026, 11, 21, 9, 0, tzinfo=UTC),
        )
        s.add(old)
        names = {"paint": paint, "trim": trim, "dish": dish}
        if mismatch is not None:
            names["mismatch"] = mismatch
        new = QaReport(
            **base | {"photo_results": [
                {"issue_id": issues["Kitchen"].id, "resolved_as_planned": True, "note": "ok"},
                {"issue_id": issues["Living"].id, "resolved_as_planned": None, "note": ""},
            ], "photos_not_verifiable": 1},
            result=result,
            flags=list(report_flags),
            line_verdicts=[
                {
                    "line_id": names[n].id,
                    "verdict": verdicts[n],
                    "model_verdict": verdicts[n],
                    "note": f"note about {n}" if n != "trim" else HOSTILE,
                }
                for n in names
            ],
            summary=summary,
            decision="pending",
            created_at=datetime(2026, 11, 22, 9, 0, tzinfo=UTC),
        )  # fmt: skip
        if report_id is not None:
            new.id = report_id
        s.add(new)
        s.flush()
        world = QaWorld(
            unit_id=unit_id,
            report_id=new.id,
            old_report_id=old.id,
            lines={n: ln.id for n, ln in names.items()},
            media={n: m.id for n, m in media.items()},
            issues={r: i.id for r, i in issues.items()},
            po_id=po.id,
        )
        s.commit()
        return world


def make_qa_unit(
    factory: sessionmaker[Session],
    *,
    code: str = "U-QA-1",
    label: str = "QA test unit",
    **kw: object,
) -> QaWorld:
    with factory() as s:
        unit = Unit(code=code, label=label)
        s.add(unit)
        s.commit()
        unit_id = unit.id
    return seed_qa(factory, unit_id, **kw)  # type: ignore[arg-type]
