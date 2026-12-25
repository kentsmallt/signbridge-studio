"""Headless Chrome CDP end-to-end test (skipped only if Chrome or websockets are unavailable,
or when SIGNBRIDGE_SKIP_E2E=1 is set by the demo recorder's evidence step)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

try:
    from cdp_driver import chrome_available
except Exception:  # pragma: no cover
    def chrome_available() -> bool:
        return False


pytestmark = pytest.mark.skipif(
    os.environ.get("SIGNBRIDGE_SKIP_E2E") == "1" or not chrome_available(),
    reason="headless Chrome unavailable or SIGNBRIDGE_SKIP_E2E=1",
)


def test_headless_chrome_full_ui_flow_has_zero_errors(tmp_path: Path) -> None:
    report = tmp_path / "e2e_report.json"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "e2e_headless.py"), "--report", str(report)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=600,
        env={**os.environ, "SIGNBRIDGE_E2E_SERVER_KEY": ""},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["passed"] == data["total"] and data["total"] >= 40
    errs = data["errors"]
    assert errs["console_errors"] == []
    assert errs["page_errors"] == []
    assert errs["failed_requests"] == []
    assert errs["http_errors"] == []
    assert errs["external_requests"] == []
