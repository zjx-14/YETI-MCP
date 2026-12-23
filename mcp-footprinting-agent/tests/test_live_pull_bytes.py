"""A live image pull counts its own bytes, not the shared cache."""

from mcp_footprint.executor import CommandResult, _apptainer_cachedir
from mcp_footprint.setup_progress import (
    apply_live_pull_feedback,
    installing_image_bytes,
    live_pull_probe_command,
)


TOBIAS_CACHE = 9_101_347_609
BIOTOOLS_NEW = 13_453_812
BIOTOOLS_LOCK = 2_007_544_710


def test_shared_cache_is_not_the_pull_numerator():
    assert installing_image_bytes(
        sif_bytes=0,
        pull_bytes=BIOTOOLS_NEW,
        cache_bytes=TOBIAS_CACHE,
        baseline=None,
    ) == BIOTOOLS_NEW
    assert installing_image_bytes(
        sif_bytes=0,
        pull_bytes=0,
        cache_bytes=TOBIAS_CACHE,
        baseline=None,
    ) == 0


def test_baseline_counts_only_growth_after_this_pull_started():
    assert installing_image_bytes(
        sif_bytes=0,
        pull_bytes=BIOTOOLS_NEW,
        cache_bytes=TOBIAS_CACHE,
        baseline=TOBIAS_CACHE - BIOTOOLS_NEW,
    ) == BIOTOOLS_NEW


def test_cache_shrink_falls_back_to_files_written_by_this_pull():
    assert installing_image_bytes(
        sif_bytes=0,
        pull_bytes=BIOTOOLS_NEW,
        cache_bytes=TOBIAS_CACHE - 4_343_025_664,
        baseline=TOBIAS_CACHE,
    ) == BIOTOOLS_NEW


def test_destination_sif_wins_once_it_exists():
    assert installing_image_bytes(
        sif_bytes=1_800_000_000,
        pull_bytes=BIOTOOLS_NEW,
        cache_bytes=TOBIAS_CACHE,
        baseline=TOBIAS_CACHE,
    ) == 1_800_000_000


def test_probe_command_does_not_assign_the_whole_cache():
    command = live_pull_probe_command("/work/_workspace/containers", "/work/_workspace/apptainer_cache")
    assert "pull.cache0" in command
    assert "echo CACHE" not in command
    assert _apptainer_cachedir(
        "export APPTAINER_TMPDIR=/work/_workspace/apptainer_tmp "
        "APPTAINER_CACHEDIR=/work/_workspace/apptainer_cache; ",
        "/work/_workspace/containers",
    ) == "/work/_workspace/apptainer_cache"


class _Cfg:
    runs_root = "/work"
    execution = type("Execution", (), {"containers_dir": "/work/_workspace/containers"})()


class _Ex:
    def __init__(self, stdout: str):
        self.stdout = stdout
        self.commands: list[str] = []

    def run(self, command, timeout=60, effect=False):
        self.commands.append(command)
        return CommandResult(True, 0, self.stdout, "", command)


def test_live_feedback_reports_biotools_bytes_not_the_tobias_cache(monkeypatch):
    monkeypatch.setattr(
        "mcp_footprint.setup_progress._image_lock_bytes",
        lambda key: BIOTOOLS_LOCK if key == "biotools" else 4_757_665_432,
    )
    monkeypatch.setattr(
        "mcp_footprint.setup_progress._image_estimate_hours",
        lambda keys: {key: 0.1115 for key in keys},
    )
    stdout = "\n".join([
        "PULL tobias idle 4343025664 10 0 1 2 3 0 9101347609 none",
        (
            "PULL biotools installing 0 611 none 100 200 0 "
            f"{BIOTOOLS_NEW} {TOBIAS_CACHE} {TOBIAS_CACHE - BIOTOOLS_NEW}"
        ),
        "SIF tobias 4343025664",
    ])
    doc = {
        "status": "in_progress",
        "image_keys": ["tobias", "biotools"],
        "steps": [{"tool": "pull_container_images", "status": "in_progress"}],
    }
    updated = apply_live_pull_feedback(_Cfg(), _Ex(stdout), doc)
    row = updated["steps"][0]
    images = {item["key"]: item for item in row["detail"]["images"]}
    assert images["biotools"]["bytes"] == BIOTOOLS_NEW
    assert images["biotools"]["bytes"] < BIOTOOLS_LOCK
    assert "8.5 GiB" not in str(row.get("message") or "")
    assert "13 MiB / 1.9 GiB" in str(row.get("message") or "")
