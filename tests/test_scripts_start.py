import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = sorted(
    path.name for path in (ROOT / "scripts").glob("*.py") if path.name not in ("__init__.py", "ci_failure_note.py")
)


def test_every_script_is_listed():
    assert "calibrate_verify.py" in SCRIPTS and "stress_rcq.py" in SCRIPTS and len(SCRIPTS) >= 9


@pytest.mark.parametrize("name", SCRIPTS)
def test_a_script_starts_the_way_ci_runs_it(name, tmp_path):
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / name), "--help"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    assert "usage:" in completed.stdout
