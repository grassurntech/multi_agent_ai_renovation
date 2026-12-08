"""QA: the raised buttons on the unit page (user testing, batch 2).

The cascade test resolves ``box-shadow`` the way a browser does (specificity, then source order)
for the header actions. A rule existing is not enough: a more specific rule can silently beat it.
"""

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest
from assign_support import seated
from conftest import LoginAs
from fastapi.testclient import TestClient
from seed_units import add_unit
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.domain.enums import Stage

WEB = Path(__file__).resolve().parents[2] / "src" / "reno_agents" / "web"
PREFIX = ".unit-page .unit-links .btn"


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    """Whoever signs in here is on the units that exist at that moment."""
    return seated(login_as, factory)


def _declared(css: str, prop: str) -> list[tuple[str, str]]:
    """``(selector, value)`` for every rule that declares ``prop``, in source order."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    out = []
    for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        value = re.search(rf"(?<![\w-]){prop}\s*:\s*([^;]+)", body)
        if value:
            out += [(sel.strip(), value.group(1).strip()) for sel in selectors.split(",")]
    return out


def _winner(prop: str, classes: set[str], states: set[str]) -> str:
    """The value of ``prop`` a header action gets from units.css's raised-button rules."""
    best: tuple[tuple[int, int], str] | None = None
    css = (WEB / "static" / "units.css").read_text(encoding="utf-8")
    for order, (selector, value) in enumerate(_declared(css, prop)):
        if not selector.startswith(PREFIX):
            continue
        tail = selector[len(PREFIX) :]
        negated = re.findall(r":not\(:([\w-]+)\)", tail)
        plain = re.sub(r":not\([^)]*\)", "", tail)
        if set(negated) & states:
            continue
        if not set(re.findall(r"\.([\w-]+)", plain)) <= classes:
            continue
        if not set(re.findall(r":([\w-]+)", plain)) <= states:
            continue
        specificity = 3 + len(re.findall(r"[.:][\w-]+", plain)) + len(negated)
        if best is None or (specificity, order) >= best[0]:
            best = ((specificity, order), value)
    assert best, f"no {prop} for {classes} {states}"
    return best[1]


# A mouse or finger press is :hover and :active together.
@pytest.mark.parametrize("classes", [{"btn-ghost"}, {"btn-primary"}], ids=["other", "primary"])
@pytest.mark.parametrize("states", [{"active"}, {"hover", "active"}], ids=["active", "pointer"])
def test_a_pressed_header_action_goes_flat(classes: set[str], states: set[str]) -> None:
    shadow = _winner("box-shadow", classes, states)
    assert re.search(r"0 1px 0 var\(--teal-", shadow), f"still raised when pressed: {shadow}"
    assert _winner("transform", classes, states).startswith("translateY(")


class _Tree(HTMLParser):
    """The ancestors' classes of every element, plus a check that div/nav/header/section close."""

    TRACKED = ("div", "nav", "header", "section", "p")

    def __init__(self) -> None:
        super().__init__()
        self.stack: list[tuple[str, str]] = []
        self.found: list[tuple[str, str, bool, str]] = []  # tag, class, in .unit-page, parent class

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        cls = dict(attrs).get("class") or ""
        inside = any("unit-page" in c.split() for _, c in self.stack)
        parent = self.stack[-1][1] if self.stack else ""
        self.found.append((tag, cls, inside, parent))
        if tag in self.TRACKED:
            self.stack.append((tag, cls))

    def handle_endtag(self, tag: str) -> None:
        if tag in self.TRACKED:
            assert self.stack and self.stack[-1][0] == tag, f"unbalanced </{tag}>"
            self.stack.pop()


@pytest.mark.parametrize("role", ["pm", "field_inspector", "asset_manager", "qa_reviewer", "admin"])
@pytest.mark.parametrize("stage", [s.value for s in Stage])
def test_every_header_action_is_a_button_inside_the_wrapper(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    role: str,
    stage: str,
) -> None:
    unit_id = add_unit(factory, "QAB-1", stage=stage)
    login_as(role)
    page = client.get(f"/units/{unit_id}")
    assert page.status_code == 200
    tree = _Tree()
    tree.feed(page.text)
    assert not tree.stack, "unclosed elements"
    actions = [f for f in tree.found if f[0] == "a" and f[3] == "unit-links"]
    assert all(inside and "btn" in cls.split() for _, cls, inside, _ in actions)
    for wanted in ("unit-head", "jump-nav", "unit-sections"):
        assert [inside for _, cls, inside, _ in tree.found if cls == wanted] == [True], wanted
    assert " style=" not in page.text and "<style" not in page.text


def test_only_the_unit_page_opts_in_to_raised_buttons() -> None:
    users = [
        p.relative_to(WEB / "templates").as_posix()
        for p in (WEB / "templates").rglob("*.html")
        if "unit-page" in p.read_text(encoding="utf-8")
    ]
    assert users == ["units/page.html"]
    # units.css is also loaded by the dashboard and leasing pages: nothing there may be raised.
    css = (WEB / "static" / "units.css").read_text(encoding="utf-8")
    for selector, _ in _declared(css, "box-shadow"):
        if "btn" in selector or "jump-nav" in selector:
            assert selector.startswith(".unit-page "), selector
