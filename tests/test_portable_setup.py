"""Portable descriptions, including the real argument parsers for replay."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ltvm_pkg import local_sh, real_nids, vm_state
from ltvm_pkg import setup_export as export
from ltvm_pkg import setup_import as imp
from ltvm_pkg import setup_source as src
from ltvm_pkg.cli import portable
from ltvm_pkg.cli.util import release_tag_file
from ltvm_pkg.setup_schema import Record, validate
from ltvm_pkg.vm_state import ClusterInfo, VMInfo
from tests.test_parser_coverage import ltvm


@pytest.fixture
def vm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> VMInfo:
    monkeypatch.setattr(vm_state, "SOCKETS", tmp_path)
    monkeypatch.setattr(export, "qemu_build", lambda arch: "test QEMU")
    monkeypatch.setattr(export, "mounted", lambda vm: True)
    kdir = tmp_path / "kernels" / "linux-5.14"
    kdir.mkdir(parents=True)
    kernel = kdir / "vmlinuz"
    image = kdir / "base.ext4"
    kernel.write_bytes(b"kernel")
    image.write_bytes(b"image")
    vm = VMInfo(
        "co7-original",
        "10.25.12.8",
        kernel=str(kernel),
        image=str(image),
        kver="5.14",
        os_id="rocky9",
        mdt_disks=2,
        ost_disks=3,
        mem=3072,
        vcpus=4,
        creator="private-user",
    )
    vm.save()
    monkeypatch.setattr(
        imp,
        "resolve_os_artifacts",
        lambda *a: SimpleNamespace(kernel=kernel, image=image),
    )
    return vm


@pytest.fixture
def doc(vm: VMInfo) -> Record:
    return export.describe(vm.name)


def test_real_nids_come_along(
    vm: VMInfo, doc: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: the copy of a network reproducer mounted over 0@lo."""
    # An older ltvm refuses a description with a field it does not know.
    assert "real_nids" not in doc["filesystem"]
    monkeypatch.setattr(export, "is_running", lambda vm: True)
    said = subprocess.CompletedProcess([], 0, f"{real_nids.SAID}\n", "")
    monkeypatch.setattr(export, "run_ssh", lambda *a, **kw: said)
    doc = export.describe(vm.name)
    validate(doc)
    assert doc["filesystem"]["real_nids"] is True
    mount = ["llmount", "co8-new", "--real-nids"]
    assert imp.plan(doc, "co8-new").after == [mount]
    doc["kind"] = "cluster"
    assert imp.mount_command(doc, "co8-new") == ["cluster", *mount]
    said.returncode = 255
    with pytest.raises(ValueError, match="co7-original: cannot read"):
        export.describe(vm.name)
    # Nothing is mounted by the import, so nothing is asked.
    assert (
        "real_nids" not in export.describe(vm.name, mount=False)["filesystem"]
    )


def test_vm_round_trip(
    vm: VMInfo, doc: Record, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = json.dumps(doc)
    for private in (vm.name, vm.ip, vm.creator, str(tmp_path)):
        assert private not in text
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))
    pasted, directory = portable.read_description("-")
    assert pasted == doc and directory is None
    p = imp.plan(pasted, "co8-new")
    assert not p.fetch and not p.problems
    parser = ltvm.build_parser()
    args = parser.parse_args(p.create)
    assert args.require_new
    assert (args.mem, args.vcpus, args.mdt_disks, args.ost_disks) == (
        3072,
        4,
        2,
        3,
    )
    calls = []
    monkeypatch.setattr(imp, "_run", calls.append)
    imp.execute(doc, p)
    assert calls == [p.create, ["llmount", "co8-new"]]
    with pytest.raises(FileExistsError):
        imp.plan(doc, vm.name)


def test_a_vms_last_deploy_comes_along(
    vm: VMInfo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """From the record, or the guest, or what an older ltvm's deploy left."""
    now = {"ip_family": "ipv4", "fstype": "ldiskfs", "ost_count": 5}
    vm.update_deploy(42, "/b", vm.kver, "", now)
    fs = export.describe(vm.name)["filesystem"]
    assert (fs["backend"], fs["ost_count"]) == ("ldiskfs", 5)
    # An older ltvm refuses a VM's description with either of these.
    assert not {"backends", "ip_family"} & fs.keys()

    vm.update_deploy(
        42,
        "/b",
        vm.kver,
        "",
        {**now, "fstypes": {"mdt": "zfs"}, "ip_family": "ipv6"},
    )
    command = imp.plan(export.describe(vm.name), "co9-new").after[0]
    args = ltvm.build_parser().parse_args(command)
    assert (args.ost_count, args.fstype, args.mdt_fstype, args.ip_family) == (
        5,
        "ldiskfs",
        "zfs",
        "ipv6",
    )

    source = json.loads(vm.setup_source or "{}")
    lustre = {"kind": "build", "source": src.ATTACHMENT}
    source |= {"lustre": lustre, "backend": "zfs", "ost_count": 4}
    vm._update_fields({"LAST_DEPLOY": 43, "SETUP_SOURCE": json.dumps(source)})
    fs = export.describe(vm.name)["filesystem"]
    assert (fs["backend"], fs["ost_count"]) == ("zfs", 4)
    assert "backends" not in fs
    # Which may not be all of them, or those of another root disk.
    assert "warning: co7-original: its backends" in capsys.readouterr().err
    monkeypatch.setattr(export, "is_running", lambda vm: True)
    text = local_sh.fstype_block("ldiskfs", {"ost": "zfs"})
    monkeypatch.setattr(export, "read_local_sh", lambda *a: text)
    fs = export.describe(vm.name, mount=False)["filesystem"]
    assert (fs["backend"], fs["ost_count"]) == ("ldiskfs", 0)
    assert fs["backends"] == {"ost": "zfs"}
    assert not capsys.readouterr().err


def test_osts_in_ram_do_not_come_along(vm: VMInfo) -> None:
    """Regression: an import of a cluster on its image's Lustre had them on
    the disks."""
    node = {
        "name": vm.name,
        "roles": ["mgs", "mds", "oss", "client"],
        "mdt_disks": vm.mdt_disks,
        "ost_disks": vm.ost_disks,
    }
    c = ClusterInfo("co7", [node], fstype="ldiskfs", ost_count=5, ram=True)
    c.save()
    with pytest.raises(ValueError, match="co7: its OSTs are in RAM"):
        export.describe("co7")
    c.ram = False
    c.save()
    assert export.describe("co7")["filesystem"]["ost_count"] == 5


def test_paste_ends_at_close_brace(monkeypatch: pytest.MonkeyPatch) -> None:
    data = {"quote": 'a } " {', "array": [1, 2]}
    stream = io.StringIO(json.dumps(data, indent=2) + "\nco9-new\n")
    monkeypatch.setattr(stream, "isatty", lambda: True)
    monkeypatch.setattr(sys, "stdin", stream)
    assert portable.read_description("-") == (data, None)
    assert stream.readline() == "co9-new\n"


def test_file_and_duplicate_keys(tmp_path: Path, vm: VMInfo) -> None:
    path = tmp_path / "setup.json"
    args = ltvm.build_parser().parse_args(
        ["export", vm.name, "--thin", "-o", str(path)]
    )
    assert portable.cmd_export(args) == 0
    assert portable.read_description(str(path)) == (
        export.describe(vm.name),
        tmp_path,
    )
    assert portable.cmd_export(args) != 0
    path.write_text('{"kind":"vm","kind":"cluster"}')
    with pytest.raises(ValueError, match="duplicate"):
        portable.read_description(str(path))


def test_release_and_verify_after_fetch(
    vm: VMInfo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = release_tag_file(tmp_path, "5.14")
    marker.parent.mkdir()
    marker.write_text("artifacts-v1\n")
    doc = export.describe(vm.name)

    def missing(*args: object) -> None:
        raise FileNotFoundError

    resolver = imp.resolve_os_artifacts
    monkeypatch.setattr(imp, "resolve_os_artifacts", missing)
    p = imp.plan(doc, "co9-new")
    assert not p.problems
    assert "/artifacts-v1/manifest-rocky9-x86_64-5.14.json" in p.fetch[0][-1]
    ltvm.build_parser().parse_args(p.fetch[0])
    calls = []
    monkeypatch.setattr(imp, "_run", calls.append)
    monkeypatch.setattr(imp, "resolve_os_artifacts", resolver)
    Path(vm.image).write_bytes(b"wrong")
    with pytest.raises(ValueError, match="image_sha256"):
        imp.execute(doc, p)
    assert calls == p.fetch


def test_cluster(vm: VMInfo, tmp_path: Path) -> None:
    nodes = []
    for suffix, roles in [("srv", ["mgs", "mds", "oss"]), ("c", ["client"])]:
        vm.name = "co8-" + suffix
        if suffix == "c":
            vm.mdt_disks = vm.ost_disks = 0
            vm.setup_source = json.dumps(
                {"lustre": {"kind": "build", "source": src.ATTACHMENT}}
            )
        vm.save()
        nodes.append(
            dict(
                name=vm.name,
                roles=roles,
                mdt_disks=vm.mdt_disks,
                ost_disks=vm.ost_disks,
            )
        )
    ClusterInfo(
        "co8",
        nodes,
        fstype="ldiskfs",
        ip_family="ipv6",
        mdt_placement="consecutive",
    ).save()
    doc = export.describe("co8")
    assert doc["nodes"][1]["build"] == "b2"
    doc["nodes"][1]["count"] = 2
    doc["nodes"].append(
        dict(id="backup", roles=["failover"], failover_for="srv")
    )
    assert imp.plan(doc, "co9").problems
    (tmp_path / "configure.ac").touch()
    (tmp_path / "lnet").mkdir()
    (tmp_path / "lustre").mkdir()
    p = imp.plan(doc, "co9", lustre_tree=[f"b2={tmp_path}"])
    assert not p.problems
    assert "mgs+mds+oss:co9-srv:2:3" in p.create
    assert "co9-backup=co9-srv" in p.create
    parser = ltvm.build_parser()
    parser.parse_args(p.create)
    deploy = parser.parse_args(p.after[0])
    assert deploy.only_nodes == ["co9-c1", "co9-c2"]
    assert deploy.ip_family == "ipv6" and deploy.mdt_placement == "consecutive"
    assert p.after[1] == ["cluster", "llmount", "co9"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema", "ltvm-setup/2"),
        ("kind", "disk"),
        ("unknown", True),
        ("nodes", []),
        ("nodes", [dict(id="../x", roles=[])]),
        ("nodes", [dict(id="vm", roles=[], count=2)]),
        ("nodes", [dict(id="vm", roles=[], build="missing")]),
        ("nodes", [dict(id="vm", roles=[], osts=True)]),
        ("reproducer", "run me"),
    ],
)
def test_invalid(doc: Record, field: str, value: object) -> None:
    with pytest.raises(ValueError):
        validate({**doc, field: value})


def test_no_create_on_missing_source(
    vm: VMInfo, monkeypatch: pytest.MonkeyPatch
) -> None:
    vm.update_deploy(42, "/private/local", vm.kver)
    doc = export.describe(vm.name)
    assert "/private/local" not in json.dumps(doc)
    p = imp.plan(doc, "co9-new")
    monkeypatch.setattr(imp, "_run", lambda cmd: pytest.fail(str(cmd)))
    with pytest.raises(ValueError, match="--source b1"):
        imp.execute(doc, p)


def test_source_identification_and_attachment(
    vm: VMInfo, tmp_path: Path
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tree), *args], check=True)

    git("init", "-q")
    (tree / "configure.ac").write_text("source")
    git("add", "configure.ac")
    git(
        "-c",
        "user.email=test@example.org",
        "-c",
        "user.name=Test",
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "-qm",
        "base",
    )
    git("remote", "add", "origin", src.UPSTREAM)
    assert src.identify(tree)["kind"] == "attachment"
    git("update-ref", "refs/remotes/origin/master", "HEAD")
    pinned = src.identify(tree)
    assert pinned["kind"] == "git" and len(pinned["commit"]) == 40
    (tree / "local").write_text("change")
    dirty = src.identify(tree)
    assert dirty["kind"] == "attachment"
    old = src.deployment(tree, {"setup_source": pinned})
    assert json.loads(old)["lustre"]["source"] == src.ATTACHMENT
    provenance = src.deployment(
        tree, {"setup_source": dirty}, configure="--enable-debug"
    )
    vm.update_deploy(42, str(tree), vm.kver, provenance)
    paths = {}
    doc = export.describe(vm.name, sources=paths)
    export.attach_sources(doc, paths, tmp_path)
    p = imp.plan(doc, "co9-copy", directory=tmp_path)
    assert not p.problems and "b1" in p.attachments
    ltvm.build_parser().parse_args(p.after[0])
    dest = tmp_path / "copy"
    dest.mkdir()
    src.unpack_source(p.attachments["b1"], dest, dirty["tree_sha256"])
    assert (dest / "local").read_text() == "change"
    assert not (dest / ".git").exists()
    (tree / "local").write_text("later edits")
    with pytest.raises(ValueError, match="verify"):
        export.attach_sources(doc, paths, tmp_path / "other")


def test_optional_reproducer(
    vm: VMInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ltvm_pkg import setup_reproducer

    parser = ltvm.build_parser()
    host = tmp_path / "input.bin"
    host.write_bytes(b"\0\xff")
    manifest = tmp_path / "case.json"

    def ssh(ip: str, command: str, **kwargs: object) -> SimpleNamespace:
        assert ip == vm.ip and "/tmp/repro.sh" in command
        return SimpleNamespace(returncode=0, stdout="ZXhpdCAxCg==\n")

    monkeypatch.setattr(setup_reproducer, "run_ssh", ssh)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            f"{host}\n{vm.name}:/tmp/repro.sh\n\nRun on client.\nExpect EIO.\n.\n"
        ),
    )
    args = parser.parse_args(
        ["export", vm.name, "--reproducer", "-o", str(manifest)]
    )
    assert portable.cmd_export(args) == 0
    doc = json.loads(manifest.read_text())
    assert str(tmp_path) not in manifest.read_text()
    notes = doc.pop("reproducer")
    assert notes["instructions"] == "Run on client.\nExpect EIO."
    assert doc == export.describe(vm.name)
    dest = tmp_path / "received"
    monkeypatch.setattr(
        imp, "plan", lambda *a, **kw: pytest.fail("unexpected VM creation")
    )
    args = parser.parse_args(
        ["import", str(manifest), "--extract-reproducer", str(dest)]
    )
    assert portable.cmd_import(args) == 0
    assert (dest / "input.bin").read_bytes() == host.read_bytes()
    assert (dest / "README").read_text() == notes["instructions"]
    script = dest / "repro.sh"
    assert script.read_bytes() == b"exit 1\n" and not (
        script.stat().st_mode & 0o111
    )
    assert portable.cmd_import(args) != 0
    assert "exists" in capsys.readouterr().err


def test_notes_only(vm: VMInfo, capsys: pytest.CaptureFixture[str]) -> None:
    args = ltvm.build_parser().parse_args(
        ["export", vm.name, "--instructions", "Try this"]
    )
    assert portable.cmd_export(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["reproducer"] == {"instructions": "Try this"}
    assert imp.plan(doc, "co8-notes").after == [["llmount", "co8-notes"]]


@pytest.mark.parametrize(
    "name,data", [("../x", ""), ("README", ""), ("x", "!"), ("a/b", "")]
)
def test_invalid_reproducer(doc: Record, name: str, data: str) -> None:
    doc["reproducer"] = {"files": [dict(name=name, base64=data)]}
    with pytest.raises(ValueError):
        validate(doc)


@pytest.mark.parametrize("kind", ["vm", "cluster"])
@pytest.mark.parametrize("named", [True, False])
def test_a_fetched_lustre_is_not_taken_for_the_current_directory(
    monkeypatch: pytest.MonkeyPatch, kind: str, named: bool
) -> None:
    """A deploy that names no tree builds the one that it is run in."""
    doc = {
        "kind": kind,
        "filesystem": {"backend": "ldiskfs", "mounted": False},
        "builds": {"b": {"lustre": {"kind": "bundled"}}},
    }
    trees = {"b": Path("/t")} if named else {}
    (cmd,) = imp.deploy_commands(doc, [], "x", {}, trees)
    ran = []
    monkeypatch.setattr(
        subprocess, "run", lambda argv, **kw: ran.append(kw["cwd"])
    )
    imp._run(cmd)
    imp._run(["create", "x"])
    assert ran == [None if named else "/", None]


def test_includes_are_bounded_and_scoped(vm: VMInfo, tmp_path: Path) -> None:
    parser = ltvm.build_parser()
    large = tmp_path / "large"
    large.write_bytes(b"x" * (1024 * 1024 + 1))
    for spec in ("unrelated:/tmp/file", str(large)):
        args = parser.parse_args(["export", vm.name, "--include", spec])
        assert portable.cmd_export(args) != 0
