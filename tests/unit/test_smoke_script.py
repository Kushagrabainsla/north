"""The nightly smoke script runs the live tests, and nothing that CI already runs."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
# Stands in for the venv's python and ruff: it writes down how it was called.
_RECORDER = '#!/usr/bin/env bash\necho "$(basename "$0") $*" >> "$(dirname "$0")/../../calls"\n'


@pytest.fixture
def copy(tmp_path: Path) -> Path:
    (tmp_path / "scripts").mkdir()
    shutil.copy(_REPO / "scripts" / "smoke.sh", tmp_path / "scripts" / "smoke.sh")
    bin_folder = tmp_path / ".venv" / "bin"
    bin_folder.mkdir(parents=True)
    for name in ("python", "ruff"):
        (bin_folder / name).write_text(_RECORDER, encoding="utf-8")
        (bin_folder / name).chmod(0o755)
    return tmp_path


def test_it_runs_the_live_tests_and_not_the_lint_or_the_suite_that_ci_runs(copy: Path) -> None:
    """From Nov 28 the suite failed 25 tests in every nightly run, for a cause in the check, and hid a real one."""
    report = copy / "home" / "smoke" / "r.log"
    # Its own report, whatever run this test is part of.
    env = {**os.environ, "NORTH_HOME": str(copy / "home"), "SMOKE_REPORT": str(report), "PATH": "/usr/bin:/bin"}

    subprocess.run(["bash", str(copy / "scripts" / "smoke.sh")], env=env, check=True, capture_output=True)

    [call] = (copy / "calls").read_text().splitlines()
    assert call.startswith("python -m pytest tests/live ")
    assert report.read_text().splitlines()[-1] == "VERDICT: passed"
