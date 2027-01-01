"""The one way that files are downloaded: ltvm_pkg/download.py."""

from __future__ import annotations

import ast
import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from ltvm_pkg import download
from tests.fake_curl import fake_curl
from tests.test_module_build import _functions

URL = "https://x/file.tar.gz"

# What asks a server by itself, and why.
ON_ITS_OWN = {
    "download.to_file": "the one",
    "cli.fetch._gh_curl": "asks GitHub's API",
    "cli.portable._open_input": "reads a few bytes to tell what it is",
    "e2fsprogs._open": "pages and small packages, kept in memory",
    "host_setup._fetch_prebuilt_qemu": "the host's QEMU, unpacked at once",
    "host_setup.install_qemu_macos_vhost": "the host's QEMU",
    "kernel_build._probe_latest_rocky_srpm": "reads a page",
    "kernel_build._url_returns_404": "asks only if it is there",
    "telemetry._post": "sends",
    "upstream_kernel.fetch_releases": "reads a list",
    "whpx._fetch_qemu": "the host's QEMU",
    "zfs_build.expected_sha256": "reads a list",
}


def test_files_are_downloaded_in_one_way() -> None:
    """Another way would have limits, retries and a mode of its own, or
    none."""
    on_its_own = {
        name
        for name, fn in _functions()
        if "urlopen(" in ast.unparse(fn) or "['curl'" in ast.unparse(fn)
    }
    assert on_its_own == set(ON_ITS_OWN)


def _flag(cmd: list[str], name: str) -> str:
    return cmd[cmd.index(name) + 1]


def test_a_server_that_sends_nothing_is_given_up(tmp_path: Path) -> None:
    with fake_curl(b"x") as cmds:
        download.to_cache([URL], tmp_path / "f")
    (cmd,) = cmds
    assert _flag(cmd, "--connect-timeout") == "15"
    assert _flag(cmd, "--speed-limit") == "1"
    assert _flag(cmd, "--speed-time") == str(download._STALLED_SECONDS)
    assert int(_flag(cmd, "--max-time")) < download._DOWNLOAD_TIMEOUT
    assert _flag(cmd, "--retry") == "3"


def test_the_first_url_that_has_it(tmp_path: Path) -> None:
    dest = tmp_path / "cache" / "f"
    with fake_curl({"https://b": b"b", "https://c": b"c"}) as cmds:
        got = download.to_cache(["https://a", "https://b", "https://c"], dest)
    assert got == dest
    assert dest.read_bytes() == b"b"
    assert [cmd[-1] for cmd in cmds] == ["https://a", "https://b"]


@pytest.mark.parametrize("urls", [[URL], ["https://gone", URL]])
def test_another_user_can_read_it(tmp_path: Path, urls: list[str]) -> None:
    """The cache is shared."""
    os.umask(0o077)
    with fake_curl({URL: b"x"}):
        got = download.to_cache(urls, tmp_path / "f")
    assert got.stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("urls", [[URL], [URL, "https://vault/file"]])
def test_a_404_is_tried_again_only_where_the_file_must_be(
    tmp_path: Path, urls: list[str]
) -> None:
    """curl waits 5 seconds before each retry."""
    with fake_curl({}) as cmds, pytest.raises(download.DownloadError):
        download.to_cache(urls, tmp_path / "f")
    assert len(cmds) == len(urls)
    for cmd in cmds:
        assert ("--retry-all-errors" in cmd) is (len(urls) == 1)


@pytest.mark.parametrize(
    "content,sha256,why",
    [
        ({}, None, "rc=22"),
        (b"", None, "empty"),
        (b"other", hashlib.sha256(b"file").hexdigest(), "sha256"),
    ],
)
def test_a_failed_download_leaves_what_was_there(
    tmp_path: Path, content: bytes, sha256: str | None, why: str
) -> None:
    dest = tmp_path / "f"
    dest.write_bytes(b"" if sha256 is None else b"old")
    before = dest.read_bytes()
    with (
        fake_curl(content),
        pytest.raises(download.DownloadError, match=why),
    ):
        download.to_cache([URL], dest, sha256)
    assert [p.name for p in tmp_path.iterdir()] == ["f"]
    assert dest.read_bytes() == before


def test_a_download_at_its_limit_is_a_failed_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def to_file(url: str, dest: Path, **kw: object) -> None:
        raise subprocess.TimeoutExpired("curl", 1850)

    monkeypatch.setattr(download, "to_file", to_file)
    with pytest.raises(download.DownloadError, match="1850 seconds"):
        download.to_cache([URL], tmp_path / "f")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("sha256", [None, hashlib.sha256(b"x").hexdigest()])
def test_a_cached_file_is_used(tmp_path: Path, sha256: str | None) -> None:
    dest = tmp_path / "f"
    dest.write_bytes(b"x")
    with fake_curl(b"new") as cmds:
        assert download.to_cache([URL], dest, sha256) == dest
    assert cmds == []
    assert dest.read_bytes() == b"x"
