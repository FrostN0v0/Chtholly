"""Consumer-visible questions through actual Entari loading and separate processes."""

from __future__ import annotations

from pathlib import Path

from scripts.probe_questions import run_probe


def test_native_question_root_routing_wait_restart_answer_and_unknown(tmp_path: Path) -> None:
    prepare, resume = run_probe(tmp_path)
    assert prepare == {
        "question_probe_phase": "prepare",
        "actual_entari_load": True,
        "native_listener_dispatch": True,
        "confirmed_waits": 3,
        "other_members_continue": True,
        "unknown_send_not_open": True,
        "idle_task_model_calls": 0,
        "passive_group_routing": True,
        "confirmed_native_receipts": 11,
    }
    assert resume == {
        "question_probe_phase": "resume",
        "actual_entari_load": True,
        "native_listener_dispatch": True,
        "recovered_waits": 3,
        "fresh_native_generations": 3,
        "duplicate_answers_consumed": 3,
        "natural_group_answer": True,
        "unknown_source_not_replayed": True,
        "completed_tools_not_replayed": True,
        "confirmed_native_receipts": 3,
    }
