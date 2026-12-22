"""conftest's guard against a unit test reaching the real GitHub.

Were the guard gone, nothing here would reach it either: PATH holds no
curl or gh, and the URL is a closed local port.
"""

from __future__ import annotations

import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

from ltvm_pkg.cli import fetch

REACHED = pytest.raises(pytest.fail.Exception, match="real GitHub")


@pytest.fixture(autouse=True)
def _no_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))


def test_the_api_called_by_another_name() -> None:
    """Tests patch `_gh_api` on ltvm_pkg.cli; moved code may not call it
    there."""
    with REACHED:
        fetch._gh_api("releases")


def test_gh() -> None:
    with REACHED:
        fetch._gh_release_delete("v0-no-such-release")


def test_urllib() -> None:
    with REACHED:
        urllib.request.urlopen("http://127.0.0.1:9/github", timeout=1)


def test_other_commands_run() -> None:
    subprocess.run([sys.executable, "-c", ""], check=True)


def test_a_stand_in_gh_a_test_wrote_runs(tmp_path: Path) -> None:
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\nexit 0\n")
    gh.chmod(0o755)
    subprocess.run(["gh", "release", "list"], check=True)
