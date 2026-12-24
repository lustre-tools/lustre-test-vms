"""A `gh` that never answers must not hang publish, promote or delete."""

from __future__ import annotations

import argparse
import os
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import ltvm_pkg.cli.fetch as fetch
from ltvm_pkg import cli as cli_mod
from ltvm_pkg.cli import EXIT_ERROR, cmd_delete

HANG_SECONDS = 5


@pytest.fixture
def gh_hangs_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str], None]:
    """A `gh` on PATH that hangs in one `gh release` command and
    answers the others as for a release that is absent."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(fetch, "_GH_TIMEOUT", 0.3, raising=False)
    monkeypatch.setattr(
        fetch, "_upload_timeout", lambda asset: 0.3, raising=False
    )

    def arm(command: str) -> None:
        gh = bindir / "gh"
        gh.write_text(
            "#!/bin/sh\n"
            f'[ "$2" = {command} ] && exec sleep {HANG_SECONDS}\n'
            '[ "$2" = view ] && { echo "release not found" >&2; exit 1; }\n'
            "exit 0\n"
        )
        gh.chmod(0o755)
        # macOS checks a new executable the first time it runs, which can
        # take longer than the limits above.
        subprocess.run([str(gh), "release", "none"], check=True)

    return arm


@pytest.fixture(autouse=True)
def _is_quick() -> Iterator[None]:
    start = time.monotonic()
    yield
    assert time.monotonic() - start < HANG_SECONDS


@pytest.mark.parametrize("command", ["create", "upload", "edit"])
def test_upload_gives_up(
    tmp_path: Path, gh_hangs_in: Callable[[str], None], command: str
) -> None:
    asset = tmp_path / "kernel.tar.zst"
    asset.write_bytes(b"x")
    gh_hangs_in(command)
    rc, err = fetch._gh_release_upload("t", [asset], "n", use_json=True)
    assert rc == EXIT_ERROR
    assert err is not None
    assert "no answer from gh" in err
    assert "may have taken effect" in err
    # The edit that publishes may have got through before the silence.
    assert ("left a draft" in err) == (command == "upload")
    assert ("check release t" in err) == (command == "edit")


def test_a_replacement_that_may_have_begun_says_so(
    tmp_path: Path,
    gh_hangs_in: Callable[[str], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    info = {"state": "published", "body": "", "assets": []}
    monkeypatch.setattr(cli_mod, "_gh_release_info", lambda tag: info)
    gh_hangs_in("edit")
    _, err = fetch._gh_release_upload("t", [tmp_path / "a"], "n", use_json=True)
    assert err is not None
    assert "no asset was changed, but it may be a draft now" in err
    assert "nothing was changed" not in err


def test_view_that_hangs_does_not_read_as_absent(
    gh_hangs_in: Callable[[str], None],
) -> None:
    gh_hangs_in("view")
    assert fetch._gh_release_info("t") is None


def test_delete_publish_and_list_give_up(
    gh_hangs_in: Callable[[str], None], capsys: pytest.CaptureFixture[str]
) -> None:
    unsure = "no answer from gh in 0 s, and it may have taken effect"
    gh_hangs_in("delete")
    assert unsure in (fetch._gh_release_delete("t") or "")
    gh_hangs_in("edit")
    assert unsure in (fetch._gh_release_publish("t", "n") or "")
    gh_hangs_in("list")
    with pytest.raises(RuntimeError, match="no answer from gh in 0 s$"):
        fetch._gh_draft_releases()

    gh_hangs_in("delete")
    args = argparse.Namespace(
        json=True, target="rocky9", remote=True, tag="t", yes=True
    )
    assert cmd_delete(args) == EXIT_ERROR
    assert unsure in capsys.readouterr().err


def test_an_upload_gets_time_for_its_size(tmp_path: Path) -> None:
    asset = tmp_path / "container.tar.zst"
    asset.touch()
    os.truncate(asset, 2 << 30)
    # GitHub's largest asset, at 2 Mbit/s.
    assert fetch._upload_timeout(asset) > (2 << 30) / (2_000_000 / 8)
