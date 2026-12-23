"""R-DOWNLOAD-WAIT: the next step starts only after the previous one has finished."""

from mcp_footprint.confirmed_run import classify_pull
from mcp_footprint.executor import CommandResult
from mcp_footprint.progress_driver import (
    later_steps_may_start,
    setup_failure_shell,
    setup_wait_shell,
)
from mcp_footprint.readiness import setup_gaps_follow_later_steps
from mcp_footprint.setup_progress import ORCHESTRATED_TOOLS, SetupProgressWriter


def test_a_running_download_is_not_a_failed_step():
    assert later_steps_may_start(previous_status="in_progress") is False
    assert later_steps_may_start(previous_status="pending") is False
    assert later_steps_may_start(previous_status="failed") is False
    assert later_steps_may_start(previous_status="done") is True
    assert later_steps_may_start(previous_status="skipped") is True
    waiting = {
        "status": "failed",
        "stopped_at": "check_run_readiness",
        "steps": [{
            "tool": "pull_container_images",
            "status": "in_progress",
            "detail": {"images": [{"key": "TOBIAS", "state": "installing"}]},
        }],
    }
    assert classify_pull(waiting) == "wait"
    failed = {
        "status": "in_progress",
        "steps": [{
            "tool": "pull_container_images",
            "detail": {"images": [{"key": "TOBIAS", "state": "failed"}]},
        }],
    }
    assert classify_pull(failed) == "failed"
    pull_at = ORCHESTRATED_TOOLS.index("pull_container_images")
    ready_at = ORCHESTRATED_TOOLS.index("check_run_readiness")
    assert pull_at < ready_at


def test_the_driver_waits_instead_of_exiting():
    from mcp_footprint.confirmed_run import drive_confirmed_run

    docs = [
        {
            "status": "failed",
            "stopped_at": "check_run_readiness",
            "steps": [{
                "tool": "pull_container_images",
                "detail": {"images": [{"key": "TOBIAS", "state": "installing"}]},
            }],
        },
        {"status": "done", "steps": []},
    ]
    calls = {"sleep": 0, "setup": 0}

    def read_progress():
        return docs.pop(0)

    def run_setup():
        calls["setup"] += 1
        return {"complete": True}

    out = drive_confirmed_run(
        read_progress=read_progress,
        run_setup=run_setup,
        run_remaining=lambda: {"ok": True, "run_report": "report"},
        sleep=lambda: calls.__setitem__("sleep", calls["sleep"] + 1),
        max_rounds=4,
    )
    assert calls["sleep"] == 1
    assert calls["setup"] == 0
    assert out["ok"] is True


def test_missing_images_do_not_cancel_the_download():
    report = {
        "ok": False,
        "paths": [
            {"label": "env.drivers_dir", "state": "missing"},
            {"label": "env.reference_cache_script", "state": "missing"},
            {"label": "user.fragments", "state": "present"},
        ],
        "images": [{"state": "missing", "image_key": "TOBIAS"}],
    }
    assert setup_gaps_follow_later_steps(report) is True
    unreadable = {
        "ok": False,
        "paths": [{"label": "genome_fasta", "state": "inaccessible"}],
        "images": [{"state": "missing"}],
    }
    assert setup_gaps_follow_later_steps(unreadable) is False


def test_progress_script_waits_for_the_download():
    wait = setup_wait_shell()
    failure = setup_failure_shell()
    assert "download_alive" in wait
    assert "while download_alive" in wait
    assert "return 0" not in failure
    assert "exit 1" in failure
    assert failure.index("download_alive") < failure.index("exit 1")
    assert "check_run_readiness" not in failure


class _Mem:
    def __init__(self):
        self.files: dict[str, str] = {}

    def read_file(self, path, max_bytes=None):
        return CommandResult(True, 0, self.files.get(path, ""), "", "")

    def write_file(self, path, text):
        self.files[path] = text
        return CommandResult(True, 0, "", "", "")

    def mkdirs(self, path):
        return CommandResult(True, 0, "", "", "")


def test_step_status_survives_a_reorder():
    writer = SetupProgressWriter.__new__(SetupProgressWriter)
    writer.path = "/work/_setup/setup_progress.json"
    writer.ex = _Mem()
    writer.cfg = None
    writer.save({
        "status": "failed",
        "started_at": 1,
        "finished_at": 2,
        "steps": [
            {"tool": "sync_drivers", "status": "done", "message": "synced"},
            {"tool": "check_run_readiness", "status": "failed", "message": "images missing"},
            {"tool": "pull_container_images", "status": "pending", "message": ""},
        ],
    })
    doc = writer.init_from_plan(
        setup_steps=[
            {"tool": "sync_drivers", "reason": "orchestrated"},
            {"tool": "pull_container_images", "reason": "orchestrated"},
            {"tool": "check_run_readiness", "reason": "orchestrated"},
        ],
        plan={"confirmed": True},
    )
    names = [row["tool"] for row in doc["steps"]]
    assert names == ["sync_drivers", "pull_container_images", "check_run_readiness"]
    by_status = {row["tool"]: row["status"] for row in doc["steps"]}
    assert by_status["sync_drivers"] == "done"
    assert by_status["pull_container_images"] == "pending"
    assert by_status["check_run_readiness"] == "failed"
    assert doc["status"] == "in_progress"
    assert later_steps_may_start(previous_status=by_status["pull_container_images"]) is False


def test_unfinished_demo_keeps_the_package_overall(monkeypatch):
    from mcp_footprint.demo_packages import overlay_demo_download

    demo = {
        "ok": True,
        "measured": True,
        "packages": [
            {"package": "mini_reference", "state": "ready"},
            {"package": "bmmc", "state": "absent"},
        ],
        "bars": {"overall_pct": 40.0, "text": "Overall progress 40%"},
        "summary": "Overall progress 40%",
        "note": "No demo package download is running on the execution host.",
        "plan": {"started": True, "order": ""},
    }
    monkeypatch.setattr("mcp_footprint.demo_packages.demo_download_health", lambda: demo)
    out = {
        "bars": {"overall_pct": 0.0, "text": "Overall progress 0%"},
        "summary": "Whole-task progress 0%",
        "note": "waiting",
        "progress": {
            "status": "in_progress",
            "steps": [
                {"tool": "prepare_demo", "status": "in_progress"},
                {"tool": "sync_drivers", "status": "pending"},
            ],
        },
    }
    overlay_demo_download(out, setup_started=True)
    assert out["bars"]["overall_pct"] == 40.0
    assert out["summary"] == "Overall progress 40%"


def test_a_later_setup_step_keeps_the_plan_overall(monkeypatch):
    from mcp_footprint.demo_packages import overlay_demo_download

    demo = {
        "ok": True,
        "measured": True,
        "packages": [
            {"package": "mini_reference", "state": "ready"},
            {"package": "bmmc", "state": "absent"},
        ],
        "bars": {"overall_pct": 40.0, "text": "Overall progress 40%"},
        "summary": "Overall progress 40%",
        "note": "still downloading",
        "plan": {"started": True, "order": ""},
    }
    monkeypatch.setattr("mcp_footprint.demo_packages.demo_download_health", lambda: demo)
    out = {
        "bars": {"overall_pct": 12.0, "text": "Overall progress 12%"},
        "summary": "plan 12%",
        "note": "image",
        "setup": {
            "progress": {
                "steps": [
                    {"tool": "prepare_demo", "status": "in_progress"},
                    {"tool": "pull_container_images", "status": "in_progress"},
                ],
            },
        },
    }
    overlay_demo_download(out, setup_started=True)
    assert out["bars"]["overall_pct"] == 12.0
    assert out["summary"] == "plan 12%"
    assert out["demo_download"]["bars"]["overall_pct"] == 40.0


def test_remaining_packages_run_in_order_and_a_failure_stops():
    from mcp_footprint.demo_remote import package_chain_script, stopped_package_error

    script = package_chain_script([
        {
            "package": "bmmc",
            "archive": "/cache/bmmc.tar.gz",
            "destination": "/demo/data/bmmc",
            "top_name": "bmmc",
            "how": "place",
            "reference": "/demo/reference",
            "sha256": "abc",
            "url": "https://example.invalid/bmmc",
            "version": "v1",
            "extractor": "/cache/extract.py",
        },
        {
            "package": "fimo_chr19",
            "archive": "/cache/fimo.tar.gz",
            "destination": "/demo/resources/fimo_chr19",
            "top_name": "fimo",
            "how": "place",
            "reference": "/demo/reference",
            "sha256": "def",
            "url": "https://example.invalid/fimo",
            "version": "v1",
            "extractor": "/cache/extract.py",
        },
    ])
    assert script.index("bmmc.tar.gz") < script.index("fimo.tar.gz")
    assert "set -e" in script
    assert stopped_package_error("bmmc", {"alive": False, "exit_code": 28, "log_tail": "timed out"}) == (
        "bmmc stopped with exit 28. timed out"
    )
    assert stopped_package_error("bmmc", {"alive": True, "exit_code": 28}) is None
    assert stopped_package_error("bmmc", {"alive": False, "exit_code": 0}) is None
