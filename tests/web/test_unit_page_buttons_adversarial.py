"""Adversarial checks for the raised buttons on the unit page.

A rule existing in the stylesheet does not mean it wins the cascade, so these resolve which
declaration applies to a header button in a given state.
"""

import re
from pathlib import Path

import pytest

import reno_agents.web

STATIC = Path(reno_agents.web.__file__).parent / "static"
PREFIX = ".unit-page .unit-links .btn"


def _winning(prop: str, classes: set[str], states: set[str]) -> str:
    """The value of ``prop`` from units.css that wins for ``.unit-page .unit-links`` > button."""
    css = re.sub(r"/\*.*?\*/", "", (STATIC / "units.css").read_text(encoding="utf-8"), flags=re.S)
    best: tuple[int, int, str] | None = None
    for order, (selectors, body) in enumerate(re.findall(r"([^{}]+)\{([^{}]*)\}", css)):
        value = re.search(rf"(?:^|;)\s*{prop}:([^;]+)", body)
        for selector in (s.strip() for s in selectors.split(",")):
            if value is None or not selector.startswith(PREFIX):
                continue
            last = selector.split()[-1]
            if not set(re.findall(r"\.([\w-]+)", last)) <= classes:
                continue
            if not set(re.findall(r":([\w-]+)", last)) <= states:
                continue
            specificity = len(re.findall(r"[.:][\w-]+", selector))
            if best is None or (specificity, order) > best[:2]:
                best = (specificity, order, value.group(1).strip())
    assert best, f"no {prop} for {classes} {states}"
    return best[2]


@pytest.mark.parametrize("variant", ["btn-ghost", "btn-primary"])
@pytest.mark.parametrize("states", [{"active"}, {"hover", "active"}], ids=["active", "mouse-down"])
def test_a_pressed_header_button_goes_flat(variant: str, states: set[str]) -> None:
    shadow = _winning("box-shadow", {"btn", "btn-sm", variant}, states)
    assert re.search(r"0 1px 0 var\(--teal-", shadow), shadow


def test_no_other_template_opts_into_the_raised_buttons() -> None:
    templates = STATIC.parent / "templates"
    users = [
        p.relative_to(templates).as_posix()
        for p in templates.rglob("*.html")
        if "unit-page" in p.read_text(encoding="utf-8")
    ]
    assert users == ["units/page.html"]


def test_every_raised_button_rule_is_scoped_to_the_unit_page() -> None:
    """units.css is also loaded by the dashboard and the leasing view."""
    css = re.sub(r"/\*.*?\*/", "", (STATIC / "units.css").read_text(encoding="utf-8"), flags=re.S)
    start = css.index(".unit-page .unit-links, .unit-page .jump-nav ul")
    block = css[start : css.index(".facts {")]
    for selectors, _ in re.findall(r"([^{}]+)\{([^{}]*)\}", block):
        for selector in selectors.split(","):
            assert selector.strip().startswith(".unit-page "), selector.strip()


def test_the_click_area_reaches_past_the_button() -> None:
    """A button slides on press, so without the margin clicks near its edges are dropped."""
    css = (STATIC / "units.css").read_text(encoding="utf-8")
    rule = re.search(r"(?m)^([^{}\n]*::after[^{}\n]*) \{([^}]*)\}", css)
    assert rule, "no ::after hit area"
    buttons = (".unit-links .btn", ".jump-nav a", ".job-status .btn")
    for selector in (f".unit-page {b}" for b in buttons):
        assert f"{selector}::after" in rule.group(1)
    assert "position: absolute;" in rule.group(2) and "inset: -6px 0;" in rule.group(2)


def test_the_job_retry_button_is_raised_too() -> None:
    css = (STATIC / "units.css").read_text(encoding="utf-8")
    for state in ("", ":hover", ":active"):
        assert re.search(rf"(?m)^[^{{}}\n]*\.unit-page \.job-status \.btn{state}[ ,]", css), state
    # The raised look itself, not only some rule naming the button.
    raised = (
        r"\.unit-page \.job-status \.btn,\n\.unit-page \.jump-nav a \{[^}]*0 3px 0 var\(--teal-"
    )
    assert re.search(raised, css)


def test_the_retry_click_area_stays_off_the_text_around_it() -> None:
    """Retry re-runs a paid job, so its enlarged click area must not cover its neighbours."""
    css = (STATIC / "units.css").read_text(encoding="utf-8")
    assert re.search(
        r"(?m)^\.unit-page \.job-status \.btn \{ margin-block: var\(--space-2\); \}", css
    )
