"""flyctl applies a `[[restart]]` block without `processes` to one group only: the first `[processes]` key by name."""

import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIGS = {path.name: tomllib.loads(path.read_text(encoding="utf-8")) for path in sorted(REPO_ROOT.glob("fly.*.toml"))}
MULTI_GROUP = [name for name, config in CONFIGS.items() if len(config.get("processes", {})) > 1]
RECORDERS = ["fly.recording_worker.toml", "fly.generic_recording_worker.toml"]


@pytest.mark.parametrize("name", MULTI_GROUP)
def test_restart_blocks_name_their_process_groups(name):
    config = CONFIGS[name]
    for block in config.get("restart", []):
        assert block.get("processes"), f"{name}: [[restart]] without processes"
        assert set(block["processes"]) <= set(config["processes"])


@pytest.mark.parametrize("name", RECORDERS)
def test_every_recorder_group_restarts_always(name):
    config = CONFIGS[name]
    always = {
        group
        for block in config.get("restart", [])
        if block.get("policy") == "always"
        for group in block.get("processes", [])
    }
    assert always == set(config["processes"])
