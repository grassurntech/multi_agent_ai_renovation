"""The worker reads its data paths through ``Settings.resolve`` (TD-007)."""

from pathlib import Path

import pytest

from reno_agents.media.store import LocalMediaStore

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"


def test_default_context_resolves_media_root_against_base_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from reno_agents import config
    from reno_agents.jobs import worker

    monkeypatch.setenv("RENO_BASE_DIR", str(tmp_path / "base"))
    monkeypatch.setenv("RENO_MEDIA_ROOT", "media")
    monkeypatch.setenv("RENO_INVENTORY_CSV", str(SAMPLE / "inventory.csv"))
    monkeypatch.setenv("RENO_LABOR_CSV", str(SAMPLE / "labor_rates.csv"))
    monkeypatch.setenv("RENO_TIER_RULES_PATH", str(REPO / "config" / "tier_rules.toml"))
    monkeypatch.chdir(tmp_path)
    config.get_settings.cache_clear()
    try:
        ctx = worker.default_context()
    finally:
        config.get_settings.cache_clear()
    assert isinstance(ctx.store, LocalMediaStore)
    assert ctx.store.root == (tmp_path / "base" / "media").resolve()
