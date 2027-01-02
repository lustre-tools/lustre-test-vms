"""`ltvm deploy-lustre` and `ltvm cluster deploy` prepare, check, send and
record a Lustre the same way: each case here runs both, on a VM and on a
cluster of one such node."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from ltvm_pkg import (
    lustre_build,
    lustre_mount,
    target_config,
    vm_claim,
    vm_cluster,
)
from ltvm_pkg.deploy_options import CLUSTER_WHITEOUTS, DEPLOY_OPTIONS
from ltvm_pkg.vm_options import Option
from ltvm_pkg.vm_state import VMInfo
from tests.fake_guests import DISKS, command, install
from tests.test_cluster_deploy_steps import K9, Host
from tests.test_vm_options import _samples

Setup = Callable[[Host], object]


def _host(root: Path, mp: pytest.MonkeyPatch) -> Host:
    """One with the VM "v", and "one-a", the only node of cluster "one"."""
    root.mkdir(exist_ok=True)
    host = Host(root, mp)
    guests = install(mp, root / "sockets")
    for name in ("v", "one-a"):
        mdts, osts = DISKS[name]
        ip = guests.ips[name]
        host.vm(name, ip=ip, mdt_disks=mdts, ost_disks=osts)
    mp.setattr(vm_cluster, "plan_ost_files", MagicMock())
    mp.setattr(lustre_mount, "mount", MagicMock())
    mp.chdir(root)
    return host


def _fetch(host: Host, kernel: str = K9) -> Path:
    """Leave what `ltvm fetch` unpacks for *kernel*."""
    kdir = target_config.TargetConfig("rocky9").kernel_output_dir(kernel)
    snap = kdir / "lustre-artifacts"
    snap.mkdir(parents=True)
    (snap / ".ltvm-snapshot.json").write_text(json.dumps({"kernel": kernel}))
    (kdir / "build-tree").mkdir()
    (kdir / "build-tree" / "Module.symvers").write_text("0x1 printk")
    return snap


def _fetched(host: Host) -> None:
    host.fetched = _fetch(host)
    symvers = host.fetched.parent / "build-tree" / "Module.symvers"
    host.meta["module_symvers_sha256"] = lustre_build._hash_file(symvers)


def _fetched_by_an_old_ltvm(host: Host) -> None:
    """Its record does not say which build of the kernel it is for."""
    host.fetched = _fetch(host)


def _fetched_for_another_build(host: Host) -> None:
    """The kernel's directory keeps its name when it is built again."""
    host.fetched = _fetch(host)
    host.meta["module_symvers_sha256"] = "of the kernel before"


def _fetched_without_a_build_tree(host: Host) -> None:
    _fetched_for_another_build(host)
    assert host.fetched
    (host.fetched.parent / "build-tree" / "Module.symvers").unlink()


def _staged(host: Host) -> None:
    host.fresh = True
    staging = host.staging("rocky9", K9)
    staging.mkdir(parents=True, exist_ok=True)
    (staging / ".ltvm-staging-stamp").touch()


def _staged_with_zfs(host: Host) -> None:
    _staged(host)
    host.meta["zfs_version"] = "2.4.4"


def _fails(event: str, fault: Any = 1) -> Setup:
    return lambda host: host.fails.update({event: fault})


def _script_fault(host: Host) -> None:
    host.refresh_error = "no such script"


def _as_it_is(host: Host) -> None:
    pass


TREE = ["--lustre-tree", "TREE"]
OK, REFUSED = 0, 1
CASES: dict[str, tuple[int, Setup, list[str]]] = {
    "a tree": (OK, _as_it_is, TREE),
    "a staging that will do": (OK, _staged, TREE),
    "one built with ZFS": (OK, _staged_with_zfs, TREE),
    "ZFS": (OK, _as_it_is, [*TREE, "--zfs"]),
    "a release of ZFS": (OK, _as_it_is, [*TREE, "--zfs-version", "2.4.4"]),
    "ZFS and its cache": (
        OK,
        _as_it_is,
        [*TREE, "--fstype", "zfs", "--zfs-arc-max", "1G"],
    ),
    "DKMS": (OK, _as_it_is, [*TREE, "--dkms"]),
    "configure": (OK, _staged, [*TREE, "--configure=--enable-crypto"]),
    "LNDs": (OK, _staged, [*TREE, "--lnds", "kfi"]),
    "the kernel it boots": (OK, _as_it_is, [*TREE, "--kernel", K9]),
    "its short name": (OK, _as_it_is, [*TREE, "--kernel", "5.14"]),
    "another kernel": (REFUSED, _as_it_is, [*TREE, "--kernel", "6.12"]),
    "a tree of another release": (OK, _as_it_is, [*TREE, "--force-compat"]),
    "e2fsprogs": (OK, _as_it_is, [*TREE, "--e2fsprogs", "1.47.4-wc2"]),
    "OSTs": (OK, _as_it_is, [*TREE, "--ost-count", "4"]),
    "a mount": (OK, _as_it_is, [*TREE, "--mount"]),
    "a quick mount": (OK, _staged, [*TREE, "--quick-mount"]),
    "a quick mount of wbcfs": (
        REFUSED,
        _as_it_is,
        [*TREE, "--quick-mount", "--fstype", "wbcfs"],
    ),
    "userspace": (OK, _staged, [*TREE, "--userspace-only"]),
    "userspace never staged": (REFUSED, _as_it_is, [*TREE, "--userspace-only"]),
    "userspace and ZFS": (
        REFUSED,
        _staged,
        [*TREE, "--userspace-only", "--zfs"],
    ),
    "userspace on ZFS": (
        OK,
        _staged,
        [*TREE, "--userspace-only", "--fstype", "zfs"],
    ),
    "two sources of ZFS": (
        REFUSED,
        _as_it_is,
        [*TREE, "--zfs-version", "2.4.4", "--zfs-source", "."],
    ),
    "MDTs on ZFS": (OK, _as_it_is, [*TREE, "--mdt-fstype", "zfs"]),
    "OSTs on ZFS, in userspace": (
        OK,
        _staged,
        [*TREE, "--userspace-only", "--ost-fstype", "zfs"],
    ),
    "the MGT of MDT0": (REFUSED, _as_it_is, [*TREE, "--mgt-fstype", "zfs"]),
    "OSTs in memory": (OK, _as_it_is, [*TREE, "--ram-osts", "2"]),
    "OSTs in two places": (
        REFUSED,
        _as_it_is,
        [*TREE, "--ram-osts", "2", "--ost-count", "2"],
    ),
    "no OSTs in memory": (REFUSED, _as_it_is, [*TREE, "--ram-osts", "-1"]),
    "no such cache": (REFUSED, _as_it_is, [*TREE, "--zfs-arc-max", "most"]),
    "no such e2fsprogs": (REFUSED, _as_it_is, [*TREE, "--e2fsprogs", "x"]),
    "no such OSTs": (REFUSED, _as_it_is, [*TREE, "--ost-count", "-1"]),
    "not a tree": (REFUSED, _as_it_is, ["--lustre-tree", "."]),
    "no such tree": (REFUSED, _as_it_is, ["--lustre-tree", "nowhere"]),
    "nothing to deploy": (REFUSED, _as_it_is, []),
    "a fetched Lustre": (OK, _fetched, []),
    "its userspace": (OK, _fetched_for_another_build, ["--userspace-only"]),
    "one with no record": (OK, _fetched_by_an_old_ltvm, []),
    "a kernel with no build tree": (OK, _fetched_without_a_build_tree, []),
    "one for another build of the kernel": (
        REFUSED,
        _fetched_for_another_build,
        [],
    ),
    "a fetched Lustre, with ZFS": (REFUSED, _fetched, ["--zfs"]),
    "a fetched Lustre, for another kernel": (
        REFUSED,
        lambda host: _fetch(host, "5.14-rhel9.9"),
        [],
    ),
    "the tree is refused": (
        REFUSED,
        _fails("gate rocky9", RuntimeError("old")),
        TREE,
    ),
    "the build fails": (REFUSED, _fails("build rocky9"), TREE),
    "a script cannot be staged": (REFUSED, _script_fault, TREE),
}


def _same_names(text: str, root: Path) -> str:
    text = text.replace(str(root), "ROOT").replace("'one'", "'v'")
    return re.sub(r"\bone-a\b", "v", text)


def _of(host: Host, argv: list[str], node: str, capsys: Any) -> dict[str, Any]:
    """What a deploy does to the host and sends *node*, and what it says."""
    tree = str(host.tree)
    rc = command(*[tree if word == "TREE" else word for word in argv])
    said = capsys.readouterr().err
    vm = VMInfo.load(node)
    shipped = {
        # A VM's own settings; a cluster's are in the block that
        # _configure_cluster() writes, which has tests of its own.
        k: _same_names(str(v), host.root)
        for k, v in host.shipped.get(node, {}).items()
        if k not in BLOCKS
    }
    source = json.loads(vm.setup_source) if vm.setup_source else {}
    steps = [e for e in host.events() if not re.match(NEXT, e)]
    mounts = lustre_mount.mount.call_args_list  # type: ignore[attr-defined]
    return {
        "rc": rc,
        "builds": [
            [_same_names(word, host.root) for word in b] for b in host.builds
        ],
        "steps": [_same_names(e, host.root) for e in steps],
        "shipped": shipped,
        "deployed": (
            vm.last_deploy > 0,
            _same_names(vm.build_path, host.root),
            vm.kver,
        ),
        "source": {k: v for k, v in source.items() if k not in OF_A_VM},
        "mounts": [call.args[1:] for call in mounts],
        "err": _same_names(said, host.root),
        "left": host.held() + sorted(vm_claim._held),
    }


BLOCKS = {
    "fstype",
    "fstypes",
    "ip_family",
    "ost_count",
    "ram_osts",
    "ram_ost_size_gb",
    "ram_mdt",
    "lnet",
    "lnet_required",
}
OF_A_VM = {"backend", "ost_count"}  # A cluster's own record has them.
NEXT = "probe|hosts|local.sh|record"  # What makes the nodes a cluster.


@pytest.mark.parametrize("case", CASES)
def test_a_deploy_is_the_same_for_both(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    want, setup, words = CASES[case]
    seen = []
    for i, (argv, node) in enumerate(
        [(["deploy-lustre", "v"], "v"), (["cluster", "deploy", "one"], "one-a")]
    ):
        with monkeypatch.context() as mp:
            host = _host(tmp_path / str(i), mp)
            setup(host)
            seen.append(_of(host, [*argv, *words], node, capsys))
    vm, cluster = seen
    assert vm == cluster
    assert vm["rc"] == want
    assert vm["deployed"][0] is (want == OK)
    asked = want == OK and {"--mount", "--quick-mount"} & {*words}
    assert [o.quick_mount for o, _ in vm["mounts"]] == (
        ["--quick-mount" in words] if asked else []
    )
    assert bool(vm["err"]) is (want != OK)
    assert not vm["left"]


@pytest.mark.parametrize(
    "argv", [("deploy-lustre", "v"), ("cluster", "deploy", "one")]
)
def test_the_current_directory_or_a_fetched_lustre(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: tuple[str, ...]
) -> None:
    """With no tree named and both there."""
    host = _host(tmp_path, monkeypatch)
    _fetched(host)
    assert command(*argv) == 0
    assert not host.builds
    host.fetched = None
    monkeypatch.chdir(host.tree)
    assert command(*argv) == 0
    assert host.builds


# -- --image-lustre -------------------------------------------------------

# What `cluster deploy --image-lustre` does as it is asked.
WITH_IMAGE = {
    "image_lustre",
    "mount",
    "quick_mount",
    "mount_timeout",
    "real_nids",
    "ost_count",
    "ram_osts",
    "ram_ost_size",
    "ram_mdt",
    "ip_family",
    "mdt_placement",
}


@pytest.mark.parametrize(
    "option",
    [
        o
        for o in DEPLOY_OPTIONS
        if o.name not in WITH_IMAGE | CLUSTER_WHITEOUTS.keys()
    ],
    ids=lambda o: o.name,
)
def test_an_images_lustre_ignores_no_option(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    option: Option,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One that it cannot follow is refused, before anything is done."""
    host = _host(tmp_path, monkeypatch)
    before = host.events()
    for value in _samples(option):
        if value == "ldiskfs":
            continue  # What it runs on.
        words = option.words(value)
        assert command("cluster", "deploy", "one", "--image-lustre", *words)
        assert "error: --image-lustre " in capsys.readouterr().err
    assert host.events() == before
