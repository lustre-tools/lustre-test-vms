"""Exercise offline export, inspection and restore without a system cache."""

from __future__ import annotations

import errno
import io
import json
import shutil
import tarfile
import zipfile
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pytest

from ltvm_pkg import (
    lustre_deploy,
    lustre_mount,
    setup_export,
    setup_import,
    setup_source,
    vm_cluster,
    vm_commands,
)
from ltvm_pkg import setup_archive as archive
from ltvm_pkg.cli import portable
from ltvm_pkg.cli.util import release_tag_file
from ltvm_pkg.lustre_build import staging_path
from ltvm_pkg.setup_source import deployed_id
from ltvm_pkg.vm_state import ClusterInfo, VMInfo
from tests.test_parser_coverage import ltvm
from tests.test_portable_setup import vm as vm


@pytest.fixture
def guest(vm: VMInfo) -> VMInfo:
    kernel = Path(vm.kernel).parent
    (kernel / "meta.json").write_text(json.dumps({"kernel_version": vm.kver}))
    (kernel / f"initramfs-{vm.kver}.img").write_bytes(b"initrd")
    return vm


def package(vm: VMInfo, path: Path) -> Path:
    args = ltvm.build_parser().parse_args(
        [
            "export",
            vm.name,
            "--thick",
            "-o",
            str(path),
            "--instructions",
            "Read before running.",
        ]
    )
    assert portable.cmd_export(args) == 0
    return path


def test_offline(
    guest: VMInfo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parser = ltvm.build_parser()
    tag = release_tag_file(Path(guest.kernel).parents[2], guest.kver)
    tag.parent.mkdir()
    tag.write_text("release-tag")
    path = package(guest, tmp_path / "case.ltvm")
    Path(guest.kernel).unlink()
    Path(guest.image).unlink()

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("tried to fetch or rebuild")

    monkeypatch.setattr(setup_import, "_artifacts", forbidden)
    monkeypatch.setattr(setup_import, "checkout", forbidden)
    monkeypatch.setattr(setup_import, "execute", forbidden)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    calls = Mock()
    monkeypatch.setattr(setup_import, "_run", calls)
    args = parser.parse_args(
        ["import", str(path), "--dry-run", "--name", "co8-new"]
    )
    assert portable.cmd_import(args) == 0
    assert not calls.called and not (tmp_path / "cache").exists()
    args.dry_run = False
    assert portable.cmd_import(args) == 0
    create, mount = calls.call_args_list
    assert create.args[0][:3] == ["create", "co8-new", "rocky9"]
    root = create.kwargs["artifacts"] / "rocky9" / "x86_64"
    kernel = root / "kernels" / "linux-5.14"
    assert (
        release_tag_file(root, guest.kver).read_text().strip() == "release-tag"
    )
    assert (kernel / "vmlinuz").read_bytes() == b"kernel"
    assert (kernel / "initramfs-5.14.img").read_bytes() == b"initrd"
    assert (
        root / "images" / "linux-5.14" / "base.ext4"
    ).read_bytes() == b"image"
    assert mount.args[0] == ["llmount", "co8-new"]
    assert (
        portable.cmd_import(
            parser.parse_args(
                [
                    "import",
                    str(path),
                    "--extract-reproducer",
                    str(tmp_path / "read"),
                ]
            )
        )
        == 0
    )
    assert (tmp_path / "read" / "README").read_text() == "Read before running."


@pytest.mark.parametrize("value", [True, False, None])
def test_init_on_free_goes_along(guest: VMInfo, value: bool | None) -> None:
    """Only where the VM asked: unset is for the importing host."""
    guest.init_on_free = value
    assert setup_export.settings(guest).get("init_on_free") is value


def test_cluster_deduplicates(guest: VMInfo, tmp_path: Path) -> None:
    other = VMInfo.load(guest.name)
    other.name = "co7-client"
    other.save()
    ClusterInfo(
        "co7",
        [
            dict(
                name=guest.name,
                roles=["mgs", "mds", "oss"],
                mdt_disks=1,
                ost_disks=2,
            ),
            dict(name=other.name, roles=["client"]),
        ],
        fstype="ldiskfs",
    ).save()
    vms = {}
    doc = setup_export.describe("co7", vms=vms)
    assert len(doc["builds"]) == 1
    path = tmp_path / "cluster.ltvm"
    archive.write_archive(path, doc, vms)
    with zipfile.ZipFile(path) as z:
        result, index = archive.inspect(z)
        assert result == doc and len(z.infolist()) == 5
        assert list(index["builds"]) == ["b1"]
    with pytest.raises(FileExistsError):
        archive.write_archive(path, doc, vms)


@pytest.mark.parametrize("fault", ["corrupt", "missing", "manifest", "extra"])
def test_refuse_before_create(
    guest: VMInfo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    orig = package(guest, tmp_path / "orig.ltvm")
    path = tmp_path / "bad.ltvm"
    with zipfile.ZipFile(orig) as src, zipfile.ZipFile(path, "w") as dest:
        for name in src.namelist():
            data = src.read(name)
            if data == b"kernel":
                if fault == "missing":
                    continue
                if fault == "corrupt":
                    data = b"broken"
            if fault == "manifest" and name == "setup.json":
                data += b" "
            dest.writestr(name, data)
        if fault == "extra":
            dest.writestr("../oops", b"x")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    calls = Mock()
    monkeypatch.setattr(setup_import, "_run", calls)
    args = ltvm.build_parser().parse_args(
        ["import", str(path), "--name", "co9-test"]
    )
    assert portable.cmd_import(args) != 0
    assert not calls.called and not list(
        (tmp_path / "cache" / "ltvm" / "imports").glob("*")
    )


@pytest.mark.parametrize("zfs", [True, False])
def test_staged_source(
    guest: VMInfo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, zfs: bool
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "configure.ac").write_bytes(b"Lustre")
    (tree / "LUSTRE-VERSION-FILE").write_text("LUSTRE_VERSION = test")
    stage = staging_path(tree, "rocky9", kernel="linux-5.14")
    stage.mkdir(parents=True)
    (stage / ".ltvm-staging-meta.json").write_text(
        json.dumps({"kernel_vmlinux_id": "abc", "build_path": "/private/path"})
    )
    module = stage / "test.ko"
    module.write_bytes(b"module")
    (stage / "test-tool").write_text("binary")
    (stage / "test-tool").chmod(0o755)
    src = dict(
        setup_source.ATTACHMENT,
        tree_sha256=setup_source.tree_hash(
            tree, setup_source.source_files(tree)
        ),
    )
    monkeypatch.setattr(archive, "identify", lambda p: src)
    lustre = dict(kind="build", source=src)
    zstage = tmp_path / "zfs"
    if zfs:
        from ltvm_pkg import zfs_build

        zstage.mkdir()
        (zstage / "zfs.ko").write_bytes(b"zfs")
        handler = "usr/libexec/zfs/zed.d/all-syslog.sh"
        (zstage / handler).parent.mkdir(parents=True)
        (zstage / handler).write_bytes(b"handler")
        link = zstage / "etc/zfs/zed.d/all-syslog.sh"
        link.parent.mkdir(parents=True)
        link.symlink_to("/" + handler)
        lustre["zfs_version"] = "2.2.0"
        monkeypatch.setattr(
            zfs_build, "find_zfs_staging", lambda *a, **k: zstage
        )
    guest.update_deploy(
        42,
        str(tree),
        guest.kver,
        json.dumps(
            dict(
                lustre=lustre,
                zfs_id=deployed_id(zstage) if zfs else "",
                stage_id=deployed_id(stage),
            )
        ),
    )
    # Replacing the staging with an identical copy must not invalidate it.
    original = tmp_path / "original-stage"
    stage.rename(original)
    shutil.copytree(original, stage)
    path = package(guest, tmp_path / "test.ltvm")
    with zipfile.ZipFile(path) as z:
        doc, index = archive.inspect(z)
        dest = tmp_path / "restored"
        dest.mkdir()
        archive.materialize(z, doc, index, dest)
    new = dest / "builds" / "b1" / "source"
    assert (new / "configure.ac").read_bytes() == b"Lustre"
    staging = staging_path(new, "rocky9", kernel="linux-5.14")
    assert (staging / "test.ko").read_bytes() == b"module"
    assert (staging / "test-tool").stat().st_mode & 0o100
    assert archive.read_staging_meta(staging) == {"kernel_vmlinux_id": "abc"}
    restored = VMInfo.load(guest.name)
    restored.name = "co7-restored"
    restored.save()
    stream = Mock(return_value={})
    monkeypatch.setattr(lustre_deploy, "deploy_to_vm", stream)
    monkeypatch.setattr(
        lustre_mount, "working_on", lambda c, doing: nullcontext()
    )
    monkeypatch.setattr(vm_commands, "_os_family_for_vm", lambda vm: "rhel")
    archive._deploy(
        doc, dest, restored.name, archive.validate(doc), {"vm": restored.name}
    )
    assert stream.call_args.args[1] == staging
    assert setup_export.describe(restored.name)["builds"] == doc["builds"]
    if zfs:
        assert (
            stream.call_args.kwargs["zfs_staging"] / "zfs.ko"
        ).read_bytes() == b"zfs"
        restored_stage = stream.call_args.kwargs["zfs_staging"]
        restored_link = restored_stage / link.relative_to(zstage)
        assert restored_link.is_symlink()
        assert restored_link.samefile(restored_stage / handler)
        assert restored_link.read_bytes() == b"handler"
        (zstage / "zfs.ko").write_bytes(b"later")
    else:
        module.write_bytes(b"later")
    vms = {}
    data = setup_export.describe(guest.name, vms=vms)
    with pytest.raises(ValueError, match="changed"):
        archive.write_archive(tmp_path / "later.ltvm", data, vms)
    assert not (tmp_path / "later.ltvm").exists()


def test_bad_tree(tmp_path: Path) -> None:
    path = tmp_path / "bad.tar"
    with tarfile.open(path, "w") as f:
        m = tarfile.TarInfo("../escaped")
        m.size = 1
        f.addfile(m, io.BytesIO(b"x"))
    with pytest.raises(ValueError, match="path"):
        archive._extract_tree(path, tmp_path / "safe")
    assert not (tmp_path / "escaped").exists()


@pytest.mark.parametrize("thick", [True, False])
def test_https(
    guest: VMInfo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, thick: bool
) -> None:
    url = "https://example.org/setup"
    data = (
        package(guest, tmp_path / "case.ltvm").read_bytes()
        if thick
        else json.dumps(setup_export.describe(guest.name)).encode()
    )
    stream = io.BytesIO(data)
    monkeypatch.setattr(stream, "geturl", lambda: url, raising=False)
    monkeypatch.setattr(
        portable.urllib.request, "urlopen", lambda *a, **k: stream
    )
    args = ltvm.build_parser().parse_args(
        ["import", url, "--name", "co7-url", "--dry-run"]
    )
    assert portable.cmd_import(args) == 0
    assert stream.closed


def test_no_thick_overrides(guest: VMInfo, tmp_path: Path) -> None:
    parser = ltvm.build_parser()
    assert (
        portable.cmd_export(
            parser.parse_args(["export", guest.name, "--thick"])
        )
        == 1
    )
    path = package(guest, tmp_path / "test.ltvm")
    args = parser.parse_args(
        ["import", str(path), "--lustre-tree", str(tmp_path), "--dry-run"]
    )
    assert portable.cmd_import(args) != 0


def test_read_only_records(
    guest: VMInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    doc = setup_export.describe(guest.name)
    doc["kind"] = "cluster"
    doc["nodes"][0]["roles"] = ["mgs", "mds", "oss"]
    doc["builds"]["b1"]["lustre"] = dict(
        kind="build", source=setup_source.ATTACHMENT
    )
    cluster = ClusterInfo(
        "co7",
        [
            dict(
                name=guest.name,
                roles=["mgs", "mds", "oss"],
                mdt_disks=2,
                ost_disks=3,
            )
        ],
    )
    cluster.save()
    configure = Mock()
    monkeypatch.setattr(
        lustre_mount, "working_on", lambda c, doing: nullcontext()
    )
    monkeypatch.setattr(vm_cluster, "_configure_cluster", configure)
    monkeypatch.setattr(vm_cluster, "probe_mgs_lnet", Mock())
    monkeypatch.setattr(vm_commands, "_os_family_for_vm", lambda vm: "rhel")
    monkeypatch.setattr(lustre_deploy, "deploy_to_vm", Mock())
    monkeypatch.setattr(
        VMInfo, "update_deploy", Mock(side_effect=PermissionError)
    )
    archive._deploy(
        doc, tmp_path, "co7", archive.validate(doc), {"vm": guest.name}
    )
    configure.assert_called_once()
    assert "not recorded for co7-original" in capsys.readouterr().err


def test_output_without_links(
    guest: VMInfo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        archive.os,
        "link",
        Mock(side_effect=OSError(errno.EOPNOTSUPP, "no links")),
    )
    path = package(guest, tmp_path / "portable.ltvm")
    with zipfile.ZipFile(path) as z:
        archive.inspect(z)
    vms = {}
    doc = setup_export.describe(guest.name, vms=vms)
    with pytest.raises(FileExistsError):
        archive.write_archive(path, doc, vms)


@pytest.mark.parametrize(
    "zfs, target", [(False, "/usr/bin/test"), (True, "../outside")]
)
def test_reject_external_links(tmp_path: Path, zfs: bool, target: str) -> None:
    path = tmp_path / "links.tar"
    with tarfile.open(path, "w") as f:
        link = tarfile.TarInfo("link")
        link.type = tarfile.SYMTYPE
        link.linkname = target
        f.addfile(link)
    with pytest.raises(tarfile.FilterError):
        archive._extract_tree(path, tmp_path / "safe", zfs=zfs)
