"""The suite gives the same result whatever a developer's ``.env`` or shell holds.

Assertions here never name ``os.environ`` or a value from it: pytest would print it on failure.
No local or argument holds a copy of the environment either (``--showlocals`` would print that):
variables are set with ``monkeypatch`` and child processes inherit them.
"""

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
from google.adk.cli.utils.agent_loader import AgentLoader
from pydantic import ValidationError

from reno_agents.cli import demo
from reno_agents.config import Settings

REPO = Path(__file__).resolve().parents[1]


def _pytest(*args: str, cwd: Path) -> bool:
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args]
    return subprocess.run(command, cwd=cwd, capture_output=True, timeout=300).returncode == 0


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
    before = set(os.environ)
    try:
        AgentLoader(str(package.parent)).load_agent(app)
        leaked = probe in os.environ
    finally:
        for name in set(os.environ) - before:
            del os.environ[name]
        for module in [m for m in sys.modules if m.split(".")[0] == app]:
            del sys.modules[module]
    assert not leaked


LITELLM_PROBE = """
import sys
import dotenv

calls = []
dotenv.load_dotenv = lambda *args, **kwargs: calls.append(1)  # records, reads no file
import litellm

sys.exit(3 if calls else 0)
"""


def test_importing_litellm_reads_no_env_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """LiteLLM loads a ``.env`` found above its own files, so above a ``.venv`` in the repo."""
    if importlib.util.find_spec("litellm") is None:
        pytest.skip("litellm is in the optional 'providers' extra")
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")  # no price-list download
    # In a child: importing it here would be too late to see the call.
    run = subprocess.run([sys.executable, "-c", LITELLM_PROBE], capture_output=True, timeout=300)
    code = run.returncode
    assert code != 3, "importing LiteLLM tried to load a .env file into the test environment"
    assert code == 0, "the probe could not run"


def test_exported_settings_do_not_reach_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """The README says to ``source .env``, which exports every setting into the shell."""
    monkeypatch.setenv("RENO_SECRET_KEY", "fake-exported-key")
    monkeypatch.setenv("RENO_PUBLIC_URL", "http://fake.example.com")
    monkeypatch.setenv("reno_timezone", "Europe/Paris")  # names are read whatever their case
    passed = _pytest(
        "tests/test_config.py::test_phase3_defaults",
        "tests/test_config.py::test_dev_allows_default_secret",
        cwd=REPO,
    )
    assert passed, "a variable exported in the shell changed a test result"


SHELL_PROBE = """
import os

import pytest

from reno_agents.config import get_settings


def exported_model_is_in_use():
    return get_settings().assessor_model == "fake-value"


def seen():
    names = ("RENO_ENV_PROBE", "OPENAI_API_KEY", "GOOGLE_API_KEY")
    return [os.environ.get(name) == "fake-value" for name in names]


def test_before_live():
    used = exported_model_is_in_use()  # this also fills the settings cache
    assert not used


@pytest.mark.live
def test_live():
    got = seen()
    assert got == [True, True, True]
    used = exported_model_is_in_use()
    assert used


def test_not_live():
    got = seen()
    assert got == [False, False, False]
    used = exported_model_is_in_use()
    assert not used
    kept = [name in os.environ for name in ("RENO_LIVE_TESTS", "RENO_LIVE_QA_PHOTOS")]
    assert kept == [True, True]
"""


def test_only_live_tests_get_the_developers_settings_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shutil.copy(REPO / "tests" / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "test_probe.py").write_text(SHELL_PROBE, encoding="utf-8")
    for name in ("RENO_ENV_PROBE", "RENO_ASSESSOR_MODEL", "OPENAI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.setenv(name, "fake-value")
    monkeypatch.setenv("RENO_LIVE_TESTS", "1")  # runs the probe; it calls no model
    monkeypatch.setenv("RENO_LIVE_QA_PHOTOS", "2")
    passed = _pytest("--rootdir", str(tmp_path), str(tmp_path), cwd=tmp_path)
    assert passed, "provider keys and settings must reach live tests, and only those"


def _conftest() -> ModuleType:
    spec = importlib.util.spec_from_file_location("env_conftest", REPO / "tests" / "conftest.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_variable_in_the_example_env_file_is_removed() -> None:
    conftest = _conftest()
    example = (REPO / ".env.example").read_text(encoding="utf-8")
    names = set(re.findall(r"^#? ?([A-Z][A-Z0-9_]*)=", example, re.MULTILINE))
    kept = {n for n in names - conftest.RUNNER_VARS if not conftest.is_developer_setting(n)}
    assert "OPENAI_API_KEY" in names and kept == set()


def test_every_provider_key_the_product_knows_is_removed() -> None:
    names = set(demo.PROVIDER_KEYS.values()) | {"GOOGLE_API_KEY"}
    kept = {n for n in names if not _conftest().is_developer_setting(n)}
    assert kept == set()


def test_every_variable_ci_passes_to_pytest_is_kept() -> None:
    """Removing one would silently skip the check it turns on."""
    ci = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    passed_by_ci = set(re.findall(r"^\s+(RENO_[A-Z0-9_]+):", ci, re.MULTILINE))
    assert passed_by_ci and passed_by_ci <= _conftest().RUNNER_VARS


SENTINEL_PLUGIN = """
import os


def pytest_runtest_setup(item):
    os.environ["RENO_ENV_SENTINEL"] = "1"


def pytest_runtest_teardown(item):
    kept = "RENO_ENV_SENTINEL" in os.environ
    assert kept
"""


def test_importing_the_conftest_again_removes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``test_marker_gate`` does so mid-run; a clean-up there would hide a leak from later tests."""
    (tmp_path / "env_sentinel.py").write_text(SENTINEL_PLUGIN, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    passed = _pytest("-p", "env_sentinel", "tests/db/test_models.py::test_marker_gate", cwd=REPO)
    assert passed, "executing the root conftest a second time changed the environment"


def test_a_settings_validation_error_shows_no_input() -> None:
    with pytest.raises(ValidationError) as caught:
        Settings(app_env="prod", secret_key="fake-session-key")  # type: ignore[arg-type]
    shown = "fake-session-key" in str(caught.value)
    assert not shown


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
