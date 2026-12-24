"""--e2fsprogs: another e2fsprogs build on a deployed VM."""

from __future__ import annotations

import io
import json
import subprocess
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ltvm_pkg import e2fsprogs as e2

EL9 = e2.Node("rhel", "el9", "x86_64", frozenset())
_NAMES = [
    "e2fsprogs-1.47.4-wc2.el9.x86_64.rpm",
    "e2fsprogs-debuginfo-1.47.4-wc2.el9.x86_64.rpm",
    "e2fsprogs-devel-1.47.4-wc2.el9.x86_64.rpm",
    "e2fsprogs-libs-1.47.4-wc2.el9.x86_64.rpm",
    "libcom_err-1.47.4-wc2.el9.x86_64.rpm",
    "libss-1.47.4-wc2.el9.x86_64.rpm",
]


def test_check_takes_each_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for s in (
        "1.47.4-wc2",
        "v1.47.4-wc2",
        "1.47.4.wc2",
        "e2fsprogs-reviews/1612",
        "https://example.com/rpms/",
    ):
        assert e2.check(s) == s
    (tmp_path / "rpms").mkdir()
    (tmp_path / "rpms" / _NAMES[0]).touch()
    monkeypatch.chdir(tmp_path)
    assert e2.check("rpms") == str(tmp_path / "rpms")


def test_check_refuses_the_rest(tmp_path: Path) -> None:
    with pytest.raises(e2.E2fsprogsError, match="no RPMs"):
        e2.check(str(tmp_path))
    for s in ("nothing", "lustre-reviews/12", "1.47.4"):
        with pytest.raises(e2.E2fsprogsError, match="not a directory"):
            e2.check(s)


@pytest.mark.parametrize(
    "text, family, distro",
    [
        ("rhel el9\nx86_64\ne2fsprogs-devel\n", "rhel", "el9"),
        ("suse sles15sp6\nx86_64\n", "suse", "sles15sp6"),
        ("suse sles16sp0\nx86_64\n", "suse", "sles16"),
    ],
)
def test_parse_probe(text: str, family: str, distro: str) -> None:
    node = e2.parse_probe(text)
    assert (node.family, node.distro, node.arch) == (family, distro, "x86_64")
    assert ("e2fsprogs-devel" in node.wanted) == ("devel" in text)


@pytest.mark.parametrize(
    "ident, version, want",
    [
        ("opensuse-leap", "15.6", "suse sles15sp6"),
        ("sles", "15.7", "suse sles15sp7"),
        ("opensuse-leap", "16.0", "suse sles16sp0"),
        ("rocky", "9.8", "rhel el9"),
    ],
)
def test_probe_script(ident: str, version: str, want: str) -> None:
    script = e2.PROBE.replace(
        ". /etc/os-release", f"ID={ident} VERSION_ID={version}"
    )
    script = 'rpm() { [ "$1" = -qa ] || echo 9; }; ' + script
    r = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=True
    )
    assert r.stdout.splitlines()[0] == want


def test_pick() -> None:
    got = e2.pick(_NAMES, EL9)
    assert sorted(got) == ["e2fsprogs", "e2fsprogs-libs", "libcom_err", "libss"]
    assert got["e2fsprogs"] == _NAMES[0]
    with pytest.raises(e2.E2fsprogsError, match="no libss RPM"):
        e2.pick(_NAMES[:-1], EL9)
    with pytest.raises(e2.E2fsprogsError, match="more than one libss"):
        e2.pick([*_NAMES, "libss-1.47.3-wc1.el9.x86_64.rpm"], EL9)
    arm = e2.Node("rhel", "el9", "aarch64", frozenset())
    with pytest.raises(e2.E2fsprogsError, match="no e2fsprogs RPM"):
        e2.pick(_NAMES, arm)


def test_release_urls() -> None:
    page = "".join(f'<a href="{n}">' for n in _NAMES).encode()
    with patch.object(e2, "_open", return_value=page) as get:
        urls = e2._rpm_urls("v1.47.4-wc2", EL9)
    base = f"{e2.RELEASES}/1.47.4.wc2/el9/RPMS/x86_64/"
    get.assert_called_once_with(base)
    assert urls[0] == base + _NAMES[0]


def test_jenkins_urls() -> None:
    arts = [{"relativePath": f"_topdir/RPMS/x86_64/{n}"} for n in _NAMES]
    arts.append({"relativePath": "_topdir/RPMS/repodata/repomd.xml"})
    body = json.dumps({"artifacts": arts}).encode()
    with patch.object(e2, "_open", return_value=body):
        urls = e2._rpm_urls("e2fsprogs-reviews/1612", EL9)
    run = f"{e2.JENKINS}/e2fsprogs-reviews/arch=x86_64,distro=el9/1612"
    assert urls == [f"{run}/artifact/_topdir/RPMS/x86_64/{n}" for n in _NAMES]


def test_open_tries_a_server_error_again() -> None:
    err = urllib.error.HTTPError("u", 500, "x", None, None)  # type: ignore[arg-type]
    gone = urllib.error.HTTPError("u", 404, "x", None, None)  # type: ignore[arg-type]
    with (
        patch.object(e2.time, "sleep"),
        patch.object(
            e2.urllib.request, "urlopen", side_effect=[err, io.BytesIO(b"ok")]
        ),
    ):
        assert e2._open("u") == b"ok"
    with (
        patch.object(e2.urllib.request, "urlopen", side_effect=gone),
        pytest.raises(e2.E2fsprogsError, match="HTTP 404"),
    ):
        e2._open("u")


class TestInstall:
    def _install(self, tmp_path: Path, rc: int = 0) -> tuple[str, list[str]]:
        for n in _NAMES:
            (tmp_path / n).write_text(n)
        streamed: list[str] = []

        def stream(_vm: object, tree: Path) -> None:
            assert (tree.stat().st_mode & 0o777) == 0o755
            streamed.extend(sorted(p.name for p in tree.rglob("*.rpm")))

        def ssh(_ip: str, cmd: str, **_: object) -> SimpleNamespace:
            if cmd == e2.PROBE:
                return SimpleNamespace(
                    returncode=0, stdout="rhel el9\nx86_64\n", stderr=""
                )
            if cmd == e2.INSTALL:
                return SimpleNamespace(
                    returncode=rc,
                    stdout="mke2fs 1.47.4-wc2\ne2fsprogs-1.47.4-wc2.el9\n",
                    stderr="conflict",
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        vm = SimpleNamespace(name="co1-x", ssh_host="10.0.0.9")
        with (
            patch("ltvm_pkg.vm_net.run_ssh", side_effect=ssh),
            patch("ltvm_pkg.deploy._stream_tree", side_effect=stream),
        ):
            return e2.install(vm, str(tmp_path)), streamed  # type: ignore[arg-type]

    def test_from_a_directory(self, tmp_path: Path) -> None:
        now, streamed = self._install(tmp_path)
        assert now == "e2fsprogs-1.47.4-wc2.el9"
        assert len(streamed) == 4 and "e2fsprogs-devel" not in str(streamed)

    def test_failure_names_the_node(self, tmp_path: Path) -> None:
        with pytest.raises(e2.E2fsprogsError, match=r"(?s)co1-x: .*conflict"):
            self._install(tmp_path, rc=1)
