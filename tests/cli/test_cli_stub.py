"""Wave 0 registers the ``reno`` entry point; Task 7A replaces this stub and this test."""

import pytest

from reno_agents.cli.main import main


def test_reno_stub_says_not_built_yet(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 1
    assert "not built yet" in capsys.readouterr().err
