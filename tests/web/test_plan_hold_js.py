"""What plan.js holds back while a tick is saving, driven in Node against a stub DOM."""

import shutil
import subprocess
from pathlib import Path

import pytest

HARNESS = Path(__file__).parent / "js" / "plan_hold_harness.js"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_nothing_leaves_the_page_while_a_tick_is_still_saving() -> None:
    run = subprocess.run(
        ["node", str(HARNESS)], capture_output=True, text=True, timeout=60, check=False
    )
    assert run.returncode == 0, run.stdout + run.stderr
