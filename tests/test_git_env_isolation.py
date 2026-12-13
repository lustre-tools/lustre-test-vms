"""The suite must not touch the repository git ran it from.

Under `git rebase -x 'make test-fast'` in a worktree, or from a hook,
git exports GIT_DIR and friends, and git obeys them over `-C`.  The
tests that build throwaway repos then reinitialised, configured and
tagged the real checkout.  tests/conftest.py scrubs the environment;
this runs the tests that did the damage under a GIT_DIR pointing at a
scratch repo and checks that repo afterwards.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None, reason="needs git on PATH"
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _state(repo: Path) -> tuple[str, str, str]:
    git_dir = repo / ".git"
    return (
        (git_dir / "config").read_text(),
        _git(repo, "for-each-ref"),
        (git_dir / "HEAD").read_text(),
    )


def test_conftest_scrubs_repo_variables() -> None:
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX"):
        assert var not in os.environ
    assert os.environ["GIT_CONFIG_GLOBAL"] == os.devnull


def test_git_dir_from_the_caller_is_left_alone(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    _git(tmp_path, "init", "-q", str(scratch))
    _git(scratch, "commit", "-q", "--allow-empty", "-m", "base")
    before = _state(scratch)

    env = {
        **os.environ,
        "GIT_DIR": str(scratch / ".git"),
        "GIT_WORK_TREE": str(scratch),
        "GIT_INDEX_FILE": str(scratch / ".git" / "index"),
        "GIT_PREFIX": "",
        "GIT_CONFIG_PARAMETERS": "'user.name'='caller'",
    }
    for var in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM"):
        env.pop(var, None)
    r = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:xdist",
            "-p",
            "no:cacheprovider",
            "--no-cov",
            "-q",
            f"--basetemp={tmp_path / 'inner'}",
            # These init a repo, set user.name and tag v2_17_0: what
            # one run did to the real checkout.
            "tests/test_release_build.py::TestTrees::test_dirty_tree_refused",
            "tests/test_version_update.py::TestVersionFromTag::test_real_repo",
        ],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert _state(scratch) == before
