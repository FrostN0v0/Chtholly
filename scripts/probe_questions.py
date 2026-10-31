"""Run the actual Entari question probe across two fresh Python processes.

Usage: uv run python -m scripts.probe_questions
No production configuration, credentials, adapters or accounts are used.
"""

from __future__ import annotations

import os
import sys
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess


def run_probe(directory: Path) -> list[dict[str, object]]:
    root = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    environment.pop("PYTHONHOME", None)
    environment.update(PYTHONPATH=str(root), LITELLM_LOCAL_MODEL_COST_MAP="True")
    summaries = []
    for phase in ("prepare", "resume"):
        result = subprocess.run(
            [sys.executable, str(root / "tests" / "fixtures" / "question_workflow_probe.py"), phase],
            cwd=directory,
            env=environment,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=150,
            check=False,
        )
        if result.returncode:
            raise RuntimeError(f"Native question probe {phase} failed:\n{result.stdout}\n{result.stderr}")
        phase_summaries = []
        for line in result.stdout.splitlines():
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict) and value.get("question_probe_phase") == phase:
                phase_summaries.append(value)
        if len(phase_summaries) != 1:
            raise RuntimeError(f"Missing unique {phase} probe result:\n{result.stdout}\n{result.stderr}")
        summaries.append(phase_summaries[0])
    return summaries


def main() -> int:
    with TemporaryDirectory(prefix="chtholly-question-probe-") as temporary:
        summaries = run_probe(Path(temporary))
    sys.stdout.write(
        json.dumps({"native_question_probe": True, "separate_process_restart": True, "phases": summaries}) + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
