"""R-DIALOGUE: a user reply is stored with the assistant text just shown."""

import json

from mcp_footprint.choice_prompts import prompt_fixed_choice
from mcp_footprint.context_manager import bind_call_context, default_manager, reset_call_context
from mcp_footprint.task_archive import record_dialogue_turn


def _task(tmp_path, monkeypatch):
    monkeypatch.setenv("YETI_CONTEXT_RECORDS_ROOT", str(tmp_path))
    manager = default_manager()
    opened = manager.open_context()
    token = bind_call_context(opened)
    manager.task_create(opened["context_handle"], task_name="dialogue")
    return token


def test_a_reply_is_stored_with_the_shown_text_and_the_selected_option(tmp_path, monkeypatch):
    token = _task(tmp_path, monkeypatch)
    shown = "Which assay is this?\nBulk ATAC-seq"
    try:
        stored = record_dialogue_turn(
            assistant_text=shown,
            user_text="用 ATAC",
            slot="Q2",
            selected_id="ATAC",
        )
        rejected = record_dialogue_turn(
            assistant_text=shown,
            user_text="RNA",
            slot="Q2",
            selected_id="RNA",
        )
        free = record_dialogue_turn(
            assistant_text="Where is the BAM?",
            user_text="/data/library.bam",
        )
    finally:
        reset_call_context(token)

    assert stored["ok"] is True
    assert stored["stored"] is True
    body = json.loads(open(stored["path"], encoding="utf-8").read())
    assert body["assistant_text"] == shown
    assert body["user_text"] == "用 ATAC"
    assert body["selected_id"] == "ATAC"
    assert [row["id"] for row in body["options"]] == prompt_fixed_choice("Q2")["allowed_values"]
    assert rejected["ok"] is False
    assert rejected["error"] == "dialogue_incomplete"
    assert free["ok"] is True
    assert free["seq"] == 2
    assert free["options"] is None
    assert free["selected_id"] is None


def test_a_turn_without_a_task_is_not_written(tmp_path, monkeypatch):
    monkeypatch.setenv("YETI_CONTEXT_RECORDS_ROOT", str(tmp_path))
    missing = record_dialogue_turn(assistant_text="Which assay?", user_text="ATAC")
    assert missing["ok"] is False
    assert missing["error"] == "context_required"
    assert missing["written"] is False
    assert list(tmp_path.rglob("interaction-*.json")) == []
