"""Missing demo packages download before the plan is confirmed."""

from mcp_footprint.context_manager import bind_call_context, default_manager, reset_call_context
from mcp_footprint.request_plan import demo_switch_block, reset_request_plan_for_tests
from mcp_footprint.session_record import _execution_identity_refusal


def _task(tmp_path, monkeypatch):
    monkeypatch.setenv("YETI_CONTEXT_RECORDS_ROOT", str(tmp_path))
    manager = default_manager()
    opened = manager.open_context()
    token = bind_call_context(opened)
    created = manager.task_create(opened["context_handle"], task_name="demo-download")
    return token, created


def test_early_demo_download_does_not_need_a_frozen_plan(tmp_path, monkeypatch):
    token, created = _task(tmp_path, monkeypatch)
    try:
        allowed = _execution_identity_refusal(
            "prepare_demo",
            {"scenario": "bmmc", "confirm_download": True},
        )
        package = _execution_identity_refusal(
            "install_demo_package",
            {"package": "bmmc", "confirm_download": True},
        )
        blocked = _execution_identity_refusal(
            "prepare_demo",
            {"scenario": "bmmc", "confirm_download": False},
        )
        setup = _execution_identity_refusal("run_setup_environment", {})
    finally:
        reset_call_context(token)

    assert allowed is None
    assert package is None
    assert blocked is not None
    assert blocked["error"] == "demo_input_download_required"
    assert blocked["needs_confirmation"] is True
    assert "confirm_download=True" in blocked["next"]
    assert blocked["task_id"] == created["task_id"]
    assert setup is not None
    assert setup["error"] == "frozen_plan_required"


def test_confirm_download_opens_the_demo_install_gate():
    reset_request_plan_for_tests()
    assert demo_switch_block(scenario="bmmc", confirm_download=True) is None
    assert demo_switch_block(package="fimo_chr19", confirm_download=True) is None
    refused = demo_switch_block(scenario="bmmc", confirm_download=False)
    assert refused is not None
    assert refused["ok"] is False
    assert "confirm_download=True" in refused["next"]
