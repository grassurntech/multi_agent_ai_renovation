"""What ignore-guard.js stops, driven in Node against a stub DOM (no browser needed)."""

import shutil
import subprocess
from pathlib import Path

import pytest

HARNESS = Path(__file__).parent / "js" / "ignore_guard_harness.js"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_a_run_waits_for_unsaved_changes_to_the_ignore_list() -> None:
    run = subprocess.run(
        ["node", str(HARNESS)], capture_output=True, text=True, timeout=60, check=False
    )
    assert run.returncode == 0, run.stdout + run.stderr
