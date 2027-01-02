"""--dkms: Lustre's modules built from its DKMS packages."""

from __future__ import annotations

import json
import platform
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ltvm_pkg import dkms_build, module_build
from ltvm_pkg.cli.deploy import dkms_note

_KVER = "4.18.0-553.el8_10_lustre"


def _tree(tmp_path: Path) -> Path:
    tree = tmp_path / "lustre"
    (tree / "lustre").mkdir(parents=True)
    (tree / "configure.ac").write_text("")
    return tree


def _build(tmp_path: Path, rc: int = 0, **kw: object) -> tuple[dict, list]:
    """dkms_build.build with the container stubbed: result and command."""
    staging = tmp_path / "stage" / "kver"
    staging.mkdir(parents=True)
    seen: list[list[str]] = []

    def fake(cmd: list[str], **_: object) -> SimpleNamespace:
        seen.append(cmd)
        src = next(a for a in cmd if a.endswith(":/lustre-src"))
        assert (Path(src.split(":")[0]) / "configure.ac").is_file()
        (staging / dkms_build.RESULT).write_text(
            "dkms=3.4.4\npackage=lustre-all-dkms-2.17.90\n"
            "zfs=zfs-dkms-2.3.4\nmodules=lnet lustre zfs\n"
        )
        return SimpleNamespace(returncode=rc, cleanup_eof=False)

    args: dict = {
        "container_tag": "ltvm-build-rocky8",
        "kver": _KVER,
        "enable_server": True,
        "zfs_src": tmp_path / "zfs",
        "jobs": 4,
    }
    args.update(kw)
    with patch.object(
        module_build, "run_podman_with_cleanup", side_effect=fake
    ):
        out = dkms_build.build(
            _tree(tmp_path), tmp_path / "kernel", staging, **args
        )
    # The copy of the sources and the script's record are gone.
    assert [p.name for p in staging.parent.iterdir()] == ["kver"]
    assert list(staging.iterdir()) == []
    return out, seen[0]


def test_server_build_uses_lustre_all(tmp_path: Path) -> None:
    out, cmd = _build(tmp_path)
    assert out["package"] == "lustre-all-dkms-2.17.90"
    assert out["modules"] == ["lnet", "lustre", "zfs"]
    assert "MODULE=lustre-all" in cmd
    assert f"KVER={_KVER}" in cmd
    assert f"{tmp_path / 'zfs'}:/zfs:ro" in cmd


def test_client_build_uses_lustre_client(tmp_path: Path) -> None:
    _, cmd = _build(tmp_path, enable_server=False, zfs_src=None)
    assert "MODULE=lustre-client" in cmd
    assert not [a for a in cmd if a.endswith(":/zfs:ro")]


def test_server_build_needs_zfs(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="needs --zfs"):
        _build(tmp_path, zfs_src=None)


def test_failure_raises_and_cleans_up(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match=r"DKMS build failed \(rc=1\)"):
        _build(tmp_path, rc=1)
    assert list((tmp_path / "stage" / "kver").iterdir()) == []
    assert [p.name for p in (tmp_path / "stage").iterdir()] == ["kver"]


@pytest.mark.parametrize("at_configure", [True, False])
def test_failure_in_configure_shows_its_log(
    tmp_path: Path, at_configure: bool
) -> None:
    """configure only names config.log, which goes with the container."""
    text = dkms_build.INNER_SCRIPT.read_text()
    start = text.index("dkms_build() {")
    function = text[start : text.index("\n}\n", start) + 3]
    built = tmp_path / "lustre-all" / "2.17.90" / "build"
    built.mkdir(parents=True)
    said = "Consult config.log for details." if at_configure else "ld: no"
    (built / "make.log").write_text(f"{said}\n")
    (built / "config.log").write_text(
        "configure:1: checking\nERROR: modpost: 'x' exported twice\n"
    )
    r = subprocess.run(
        ["bash", "-euo", "pipefail", "-c"]
        + [
            "dkms() { [[ $1 != build ]]; }\nKVER=k ARCH=a\n"
            + function.replace("/var/lib/dkms", str(tmp_path))
            + "dkms_build lustre-all 2.17.90\n"
        ],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 1
    assert said in r.stderr
    assert ("exported twice" in r.stderr) is at_configure
    assert "checking" not in r.stderr


def test_problem() -> None:
    host = platform.machine()
    other = "aarch64" if host == "x86_64" else "x86_64"
    assert dkms_build.problem("rhel", host) is None
    assert "RHEL family" in (dkms_build.problem("debian", host) or "")
    assert "cannot build" in (dkms_build.problem("rhel", other) or "")


def test_note_names_the_packages() -> None:
    meta = json.loads(
        '{"dkms": {"zfs": "zfs-dkms-2.3.4", "package": "lustre-all-dkms-2.17"}}'
    )
    assert (dkms_note(meta) or "").endswith(
        "zfs-dkms-2.3.4, lustre-all-dkms-2.17"
    )
    assert dkms_note({"zfs_version": "2.3.4"}) is None
    assert dkms_note(None) is None


def test_client_only_build_does_not_pull_in_zfs() -> None:
    from ltvm_pkg.cli.build import _resolve_zfs
    from ltvm_pkg.target_config import LustreMode

    tc = SimpleNamespace(lustre_mode=LustreMode.SERVER_LDISKFS, name="rocky8")
    args = SimpleNamespace(dkms=True, disable_server=True)
    assert _resolve_zfs(tc, args, None, True) == (None, None, None)
    tc.lustre_mode = LustreMode.CLIENT
    args.disable_server = False
    assert _resolve_zfs(tc, args, None, True) == (None, None, None)


def test_deploys_pass_it_to_the_build() -> None:
    for f in ("ltvm_pkg/cli/deploy.py", "ltvm_pkg/vm_cluster.py"):
        assert 'build_cmd += ["--dkms"]' in Path(f).read_text()
