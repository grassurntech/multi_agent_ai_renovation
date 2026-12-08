"""Design system and vendored files: tokens, no external URLs, pinned htmx, licences."""

import hashlib
import re
from pathlib import Path

from reno_agents import web

WEB = Path(web.__file__).resolve().parent
STATIC = WEB / "static"
TEMPLATES = WEB / "templates"


def test_htmx_vendored_hash_matches_readme() -> None:
    readme = (STATIC / "vendor" / "README.md").read_text(encoding="utf-8")
    row = next(line for line in readme.splitlines() if line.startswith("| `htmx.min.js`"))
    version = re.search(r"\| (2\.0\.\d+) \|", row)
    assert version, "README must record an htmx 2.0.x version"
    recorded = re.search(r"`([0-9a-f]{64})`", row)
    assert recorded, "README must record the SHA-256"
    actual = hashlib.sha256((STATIC / "vendor" / "htmx.min.js").read_bytes()).hexdigest()
    assert actual == recorded.group(1)
    assert (STATIC / "vendor" / "htmx-LICENSE.txt").is_file()


def test_fonts_vendored_with_licence() -> None:
    for weight in (300, 500, 600):
        font = STATIC / "fonts" / f"montserrat-{weight}.woff2"
        assert font.read_bytes()[:4] == b"wOF2", font.name
    assert "SIL Open Font License" in (STATIC / "fonts" / "OFL.txt").read_text(encoding="utf-8")


def _template_files() -> list[Path]:
    return sorted(p for p in TEMPLATES.rglob("*") if p.is_file())


def test_no_external_urls_in_templates_or_css() -> None:
    files = _template_files() + sorted(STATIC.glob("*.css"))
    assert files
    offenders = [
        str(p.relative_to(WEB)) for p in files if "http" in p.read_text(encoding="utf-8").lower()
    ]
    assert offenders == []


def test_no_safe_filter_or_inline_handlers_in_templates() -> None:
    # Autoescape must never be switched off, and the CSP forbids inline script and style.
    banned = re.compile(r"\|\s*safe\b|autoescape\s+false|<script(?![^>]*\bsrc=)|\son[a-z]+=|style=")
    offenders = [
        str(p.relative_to(WEB))
        for p in _template_files()
        if banned.search(p.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def test_brand_tokens_present_and_no_old_emerald() -> None:
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    tokens = {
        "--teal-dark": "#2D5C5A",
        "--teal-mid": "#5B9490",
        "--teal-light": "#7BB5B1",
        "--black": "#0A0A0A",
        "--pure-black": "#000000",
        "--white": "#FFFFFF",
        "--off-white": "#F5F7F7",
        "--gray-50": "#F9FAFB",
        "--gray-200": "#E5E7EB",
        "--gray-700": "#374151",
        "--radius": "8px",
    }
    for name, value in tokens.items():
        assert re.search(rf"{name}:\s*{value};", css, re.IGNORECASE), name
    assert "#10b981" not in css.lower()
    assert "cubic-bezier(0.4, 0, 0.2, 1)" in css
    assert "-0.025em" in css
    for path in [*_template_files(), *STATIC.rglob("*.css")]:
        assert "#10b981" not in path.read_text(encoding="utf-8").lower(), path.name


def test_no_logo_images_committed() -> None:
    images = [p for p in STATIC.rglob("*") if p.suffix.lower() in {".png", ".jpg", ".svg", ".gif"}]
    assert images == []


def test_upload_script_lets_a_waiting_file_be_removed() -> None:
    js = (STATIC / "upload.js").read_text(encoding="utf-8")
    assert '"Remove"' in js
    assert "items.splice(" in js


def test_issue_box_js_draws_without_inline_use_or_html_injection() -> None:
    js = (STATIC / "issue-box.js").read_text(encoding="utf-8")
    for name in ("box_x1", "box_y1", "box_x2", "box_y2"):
        assert name in js
    assert "toFixed(4)" in js
    # Nothing the CSP would block, and nothing from the page is parsed as HTML.
    for banned in ("innerHTML", "insertAdjacentHTML", "eval(", ".style", 'setAttribute("on'):
        assert banned not in js, banned
    page = (TEMPLATES / "issues" / "page.html").read_text(encoding="utf-8")
    assert "static_url('issue-box.js')" in page and "defer" in page


def _rule(css: str, selector: str) -> str:
    found = re.search(rf"(?m)^{re.escape(selector)} \{{([^}}]*)\}}", css)
    assert found, f"no rule for {selector}"
    return found.group(1)


def test_unit_page_buttons_have_depth_and_a_pressed_state() -> None:
    css = (STATIC / "units.css").read_text(encoding="utf-8")
    # A solid bottom edge at rest (0 offset blur) is what reads as a button, not a tag.
    for selector in (".unit-page .unit-links .btn", ".unit-page .jump-nav a"):
        assert re.search(r"0 [34]px 0 var\(--teal-", _rule(css, selector)), selector
        pressed = _rule(css, selector + ":active")
        assert "translateY(" in pressed and "0 1px 0 var(--teal-" in pressed, selector
    # Section links are squared off: the pill shape is what tags and badges use.
    assert "border-radius: var(--radius);" in _rule(css, ".unit-page .jump-nav a")


def test_raised_buttons_stay_on_the_unit_page() -> None:
    shared = (STATIC / "app.css").read_text(encoding="utf-8")
    assert "unit-page" not in shared
    assert "border-radius: var(--radius-pill);" in _rule(shared, ".jump-nav a")


def test_disclosure_summaries_keep_the_browser_arrow() -> None:
    """``display: flex`` on a summary removes its arrow, so nothing says it opens."""
    css = (STATIC / "uploads.css").read_text(encoding="utf-8")
    for selector in (
        ".ignore-list > summary, .left-out > summary",
        ".issue-card details > summary",
    ):
        rule = _rule(css, selector)
        assert "display: list-item;" in rule and "display: flex" not in rule, selector
        assert "min-height: 44px;" in rule, selector  # still a full touch target
