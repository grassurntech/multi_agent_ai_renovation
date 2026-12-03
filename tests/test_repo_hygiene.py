"""Public-repo hygiene: no real emails, no key-like strings, placeholder-only env example."""

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ALLOWED_EMAIL_DOMAINS = {"example.com", "example.org", "example.net"}
# Names that can never belong to anyone (RFC 2606 reserved top-level names, and subdomains of the
# example domains): hostile-address test data uses them, so it needs no real person's address.
RESERVED_LAST_LABELS = {"example", "test", "invalid", "localhost"}


def is_synthetic_domain(domain: str) -> bool:
    domain = domain.lower()
    return (
        domain in ALLOWED_EMAIL_DOMAINS
        or domain.rsplit(".", 1)[-1] in RESERVED_LAST_LABELS
        or any(domain.endswith("." + d) for d in ALLOWED_EMAIL_DOMAINS)
    )


# The project's own org domain: every commit author address uses it and history cannot be rewritten.
PROJECT_ORG_EMAIL_DOMAINS = {"grassurntech.com"}
# The commit-author check applies to the upstream repository only: CI sets this to 1 there, so a
# fork's contributors can use their own commit emails.
UPSTREAM_REPO = "grassurntech/multi_agent_ai_renovation"
UPSTREAM_CHECKS_ENV = "RENO_UPSTREAM_REPO_CHECKS"
BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".mp4", ".mov", ".lock"}
KEY_PATTERNS = [
    re.compile(r"AIza[0-9A-Za-z_\-]{35}"),  # Google API key
    re.compile(r"sk-(ant-)?[A-Za-z0-9_\-]{20,}"),  # OpenAI / Anthropic style
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"AKIA[0-9A-Z]{16}"),  # AWS access key id
    re.compile(r"gh[pousr]_[A-Za-z0-9]{36}"),  # GitHub token
    re.compile(r"xox[baprs]-[A-Za-z0-9\-]{10,}"),  # Slack token
    re.compile(r"[sr]k_live_[0-9A-Za-z]{24,}"),  # Stripe live key
]


def tracked_text_files() -> list[Path]:
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True)
    files = [ROOT / p for p in out.stdout.splitlines()]
    return [f for f in files if f.is_file() and f.suffix not in BINARY_SUFFIXES]


def test_no_real_email_addresses() -> None:
    email = re.compile(r"[A-Za-z0-9._%+\-]+@([A-Za-z0-9.\-]+\.[A-Za-z]{2,})")
    offenders = [
        (f.name, m.group(0))
        for f in tracked_text_files()
        for m in email.finditer(f.read_text(errors="ignore"))
        if not is_synthetic_domain(m.group(1))
    ]
    assert offenders == []


def test_no_key_like_strings() -> None:
    offenders = [
        (f.name, p.pattern)
        for f in tracked_text_files()
        for p in KEY_PATTERNS
        if p.search(f.read_text(errors="ignore"))
    ]
    assert offenders == []


def test_env_example_has_only_placeholders() -> None:
    for line in (ROOT / ".env.example").read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        allowed = {"changeme", "USD", "15000", "better"}
        assert value == "" or value.startswith("your-") or value in allowed, key


def test_required_public_repo_files_exist() -> None:
    for name in [
        "README.md",
        "LICENSE",
        "CONTRIBUTING.md",
        "CODE_OF_CONDUCT.md",
        "SECURITY.md",
        "CHANGELOG.md",
        ".env.example",
        ".github/workflows/ci.yml",
    ]:
        assert (ROOT / name).is_file(), name


def test_gitignore_blocks_key_and_credential_files() -> None:
    lines = set((ROOT / ".gitignore").read_text().splitlines())
    assert {"*.pem", "*.key", "*service-account*.json", "*.p12"} <= lines


def test_ci_actions_are_pinned_by_commit_sha() -> None:
    uses = re.findall(r"uses:\s*(\S+)", (ROOT / ".github/workflows/ci.yml").read_text())
    assert uses
    for ref in uses:
        assert re.fullmatch(r"[\w.\-]+/[\w.\-]+@[0-9a-f]{40}", ref), ref


def test_ci_verifies_gitleaks_checksum() -> None:
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    assert "sha256sum -c" in ci
    assert re.search(r"[0-9a-f]{64}\s+gitleaks\.tar\.gz", ci)


def test_license_has_project_copyright() -> None:
    assert "[yyyy]" not in (ROOT / "LICENSE").read_text()


def upstream_checks_enabled() -> bool:
    return os.environ.get(UPSTREAM_CHECKS_ENV) == "1"


def test_commit_author_check_skipped_outside_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(UPSTREAM_CHECKS_ENV, raising=False)
    assert not upstream_checks_enabled()
    monkeypatch.setenv(UPSTREAM_CHECKS_ENV, "0")
    assert not upstream_checks_enabled()
    monkeypatch.setenv(UPSTREAM_CHECKS_ENV, "1")
    assert upstream_checks_enabled()
    # CI turns the check on only when the workflow runs in the upstream repository.
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    assert f"{UPSTREAM_CHECKS_ENV}: ${{{{ github.repository == '{UPSTREAM_REPO}'" in ci


def test_commit_author_emails_are_allowed() -> None:
    if not upstream_checks_enabled():
        pytest.skip(f"upstream-only check: set {UPSTREAM_CHECKS_ENV}=1 to run")
    out = subprocess.run(
        ["git", "log", "--format=%ae%n%ce"], cwd=ROOT, capture_output=True, text=True, check=True
    )
    allowed = ALLOWED_EMAIL_DOMAINS | PROJECT_ORG_EMAIL_DOMAINS
    offenders = set()
    for addr in out.stdout.split():
        local, _, domain = addr.rpartition("@")
        domain = domain.lower()
        github_noreply = (local, domain) == ("noreply", "github.com") or domain == (
            "users.noreply.github.com"
        )
        if not github_noreply and domain not in allowed:
            offenders.add(addr)
    assert offenders == set()
