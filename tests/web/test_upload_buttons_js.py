"""Which button upload.js shows, driven in Node against a stub DOM (no browser needed)."""

import shutil
import subprocess
from pathlib import Path

import pytest

HARNESS = Path(__file__).parent / "js" / "upload_buttons_harness.js"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_upload_page_shows_one_next_step_at_a_time() -> None:
    run = subprocess.run(
        ["node", str(HARNESS)], capture_output=True, text=True, timeout=60, check=False
    )
    assert run.returncode == 0, run.stdout + run.stderr
