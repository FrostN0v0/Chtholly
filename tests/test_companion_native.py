"""Consumer-visible companion routing and shared-turn integration regression."""

from __future__ import annotations

import sys
import json
from pathlib import Path
import subprocess

from scripts.native_probe_transport import probe_environment

ROOT = Path(__file__).resolve().parents[1]


def test_native_companion_decisions_routing_steering_and_receipts(tmp_path: Path) -> None:
    environment = probe_environment(ROOT, tmp_path)
    environment["COMPANION_PROBE_PORT"] = "0"
    result = subprocess.run(
        [sys.executable, str(ROOT / "tests" / "fixtures" / "companion_dialogue_probe.py")],
        cwd=tmp_path,
        env=environment,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    summaries = []
    for line in result.stdout.splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and "official_decisions_admission" in value:
            summaries.append(value)
    assert summaries == [
        {
            "new_scope_directed_entry": True,
            "ambient_scope_owner": True,
            "directed_member_independent": True,
            "member_followup_without_classifier": True,
            "per_message_reply_targets": True,
            "per_member_native_mentions": True,
            "stale_candidate_sent": False,
            "private_native_route": True,
            "host_to_live_history": True,
            "low_score_no_generation": True,
            "official_decisions_admission": True,
            "ambient_supplement_admitted": True,
            "read_only_prior_group_context": True,
            "directed_private_bypass": True,
            "unavailable_main_model_decision": True,
            "main_model_fallback_can_silence": True,
            "official_decisions_requests": 6,
            "real_native_receipts": 10,
            "distinct_group_authors": 3,
        }
    ], result.stdout + result.stderr
