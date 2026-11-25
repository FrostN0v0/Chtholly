"""Native Entari reply/receipt association regression."""

from __future__ import annotations

import sys
from pathlib import Path
import subprocess

from scripts.native_probe_transport import probe_environment

ROOT = Path(__file__).resolve().parents[1]


def test_native_quote_and_individual_receipt_association(tmp_path: Path) -> None:
    environment = probe_environment(ROOT, tmp_path)
    result = subprocess.run(
        [sys.executable, str(ROOT / "tests" / "fixtures" / "channel_reply_probe.py")],
        cwd=tmp_path,
        env=environment,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
