"""The suite gives the same result whatever a developer's ``.env`` or shell holds.

Assertions here never name ``os.environ`` or a value from it: pytest would print it on failure.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from google.adk.cli.utils.agent_loader import AgentLoader

from reno_agents.config import Settings

REPO = Path(__file__).resolve().parents[1]


def test_adk_loader_reads_no_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ADK's loader searches the app folder and every parent for a ``.env``."""
    probe, app = "RENO_ENV_FILE_PROBE", "env_probe_app"
    (tmp_path / ".env").write_text(f"{probe}=fake-value\n", encoding="utf-8")
    package = tmp_path / "apps" / app
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("from . import agent\n", encoding="utf-8")
    (package / "agent.py").write_text(
        f"from google.adk.agents import LlmAgent\nroot_agent = LlmAgent(name={app!r})\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "path", list(sys.path))
    before = dict(os.environ)
    try:
        AgentLoader(str(package.parent)).load_agent(app)
        leaked = probe in os.environ
    finally:
        for name in set(os.environ) - set(before):
            del os.environ[name]
        for module in [m for m in sys.modules if m.split(".")[0] == app]:
            del sys.modules[module]
    assert not leaked


def test_exported_settings_do_not_reach_tests() -> None:
    """The README says to ``source .env``, which exports every setting into the shell."""
    env = dict(os.environ) | {
        "RENO_SECRET_KEY": "fake-exported-key",
        "RENO_PUBLIC_URL": "http://fake.example.com",
        "reno_timezone": "Europe/Paris",  # settings are read whatever the case of the name
    }
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests/test_config.py::test_phase3_defaults",
            "tests/test_config.py::test_dev_allows_default_secret",
        ],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    passed = run.returncode == 0
    assert passed, "a variable exported in the shell changed a test result"


def test_settings_repr_shows_no_secret() -> None:
    """A failing assertion on any field prints the whole ``Settings`` object."""
    hidden = ["fake-session-key", "fake-smtp-password", "fake-cron-token", "fake-db-password"]
    text = repr(
        Settings(
            secret_key=hidden[0],  # type: ignore[arg-type]
            smtp_password=hidden[1],  # type: ignore[arg-type]
            cron_token=hidden[2],  # type: ignore[arg-type]
            database_url=f"postgresql://reno:{hidden[3]}@example.com/reno",
        )
    )
    assert [value for value in hidden if value in text] == []
