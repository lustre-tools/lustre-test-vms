"""What is made from vm_options.py's table besides the two creates.

A dry run's plan, `ltvm vm set` and the warning of a create that finds
the VM there each had a list of options of its own, and each lacked some.
So every option is tried in each of them here, through main().
"""

from __future__ import annotations

import dataclasses
import json
import re
import shlex
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ltvm_pkg import timewarp, vm_commands, vm_create, whpx_create
from ltvm_pkg.vm_options import CLUSTER_WHITEOUTS, OPTIONS, SET_OPTIONS
from ltvm_pkg.vm_state import VMInfo
from tests.test_cluster_create import nodes  # noqa: F401
from tests.test_one_start import Guest, _ltvm, guest  # noqa: F401
from tests.test_vm_options import NODES, Create, _options, create  # noqa: F401

# These are about the create, not about the VM.
OF_THE_CREATE = {
    "require_new",
    "creation_id",
    "owner_id",
    "disk_floor",
    "host",
    "dry_run",
    "no_fork",
    "wait",
}

# What each option is tried with, on a VM or nodes that have its default.
WORDS = {
    "vcpus": ["--vcpus", "4"],
    "mem": ["--mem", "4096"],
    "target": ["--target", "rocky9"],
    "arch": ["--arch", "aarch64"],
    "kernel": ["--kernel", "5.14-rhel9.3"],
    "variant": ["--variant", "mofed"],
    "disk_size": ["--disk-size", "2G"],
    "root_size": ["--root-size", "16G"],
    "mdt_disks": ["--mdt-disks", "3"],
    "ost_disks": ["--ost-disks", "5"],
    "nic": ["--nic", "tcp", "-N", "softroce"],
    "ost_pi": ["--ost-pi", "4096"],
    "nvme": ["--nvme", "2G"],
    "share_disks": ["--share-disks"],
    "disks_from": ["--disks-from", "x9"],
    "disk_floor": ["--disk-floor", "3G"],
    "disk_dir": ["--disk-dir", "/"],
    "disk_cache": ["--disk-cache", "writeback"],
    "disk_prealloc": ["--disk-prealloc"],
    "kernel_args": ["--kernel-args=page_owner=on"],
    "disable_nesting": ["--disable-nesting"],
    "nesting": ["--nesting"],
    "no_ksm": ["--no-ksm"],
    "backend": ["--backend", "whpx"],
    "numa_nodes": ["--numa-nodes", "2"],
    "numa_dist": ["--numa-dist=10,15;15,10"],
    "shmrdma": ["--shmrdma"],
    "host_node": ["--host-node", "0"],
    "pin": ["--pin"],
    "l3_bind": ["--no-l3-bind"],
    "page_reporting": ["--no-page-reporting"],
    "guest_reclaim": ["--no-guest-reclaim"],
    "init_on_free": ["--no-init-on-free"],
    "kdump": ["--kdump"],
    "p2pmem": ["--p2pmem", "64M"],
    "eth0_speed": ["--eth0-speed", "none"],
    "ip": ["--ip", "192.168.100.77"],
    "image": ["--image", "/other"],
    "timewarp": ["--timewarp"],
}
# What another option must be for it.
NEEDS = {"numa_dist": ["--numa-nodes", "2"]}
OF_THE_VM = [o for o in OPTIONS if o.fixed or o.set_help]
TABLE = {option.name: option for option in OPTIONS}


@pytest.fixture(autouse=True)
def able_host(
    guest: Guest,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host and an image that can do all of it, and x9 to share with."""

    def resolve(args: Any, _nics: Any) -> tuple[Any, ...]:
        image, kernel = args.image or "/i", args.kernel or "6.1"
        target, variant = args.target or "rocky8", args.variant or "base"
        args.mem = args.mem or 2048
        arts = SimpleNamespace(arch=args.arch or "x86_64")
        return arts, image, f"/{kernel}/vmlinuz", kernel, target, variant

    def nothing(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(vm_create, "_resolve_os_and_kernel", resolve)
    for name in (
        "_check_shmrdma_socket",
        "_check_shmrdma_image",
        "host_node_problem",
    ):
        monkeypatch.setattr(vm_commands, name, nothing)
    monkeypatch.setattr(vm_commands.shmrdma, "image_has_p2pmem", nothing)
    monkeypatch.setattr(vm_commands, "is_macos", lambda: False)
    monkeypatch.setattr(vm_create, "is_macos", lambda: False)
    monkeypatch.setattr(whpx_create, "check_platform", nothing)
    monkeypatch.setattr(timewarp, "check_platform", nothing)
    VMInfo(name="x9", ip="192.0.2.9", mdt_disks=1, share_disks=True).save()


def test_every_option_is_settable_or_fixed_or_of_the_create() -> None:
    assert {o.name for o in OPTIONS if not (o.fixed or o.set_help)} == (
        OF_THE_CREATE
    )
    assert not [o.name for o in OPTIONS if o.fixed and o.set_help]
    # A new one is to be tried here as well.
    assert WORDS.keys() | {"numa_dist_file"} == (
        {o.name for o in OF_THE_VM} | {"disk_floor"}
    )


@pytest.mark.parametrize("name", WORDS)
def test_the_plan_of_a_vm_shows_it(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def plan(*words: str) -> str:
        argv = ["create", "x2", "--dry-run", *NEEDS.get(name, []), *words]
        assert _ltvm(monkeypatch, argv) == 0
        return capsys.readouterr().out

    assert plan() != plan(*WORDS[name])
    was, now = (
        json.loads(plan("--json", *words)) for words in ([], WORDS[name])
    )
    assert was.keys() == now.keys()
    assert was != now


@pytest.mark.parametrize(
    "name", [name for name in WORDS if name not in CLUSTER_WHITEOUTS]
)
def test_the_plan_of_a_cluster_shows_it(
    name: str,
    create: Create,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    def plan(*words: str) -> str:
        create(*NODES, "--dry-run", *NEEDS.get(name, []), *words)
        return capsys.readouterr().out

    assert plan() != plan(*WORDS[name])


@pytest.mark.parametrize("name", [o.name for o in OF_THE_VM if o.name in WORDS])
def test_create_says_how_to_change_it_on_a_vm_that_is_there(
    name: str,
    guest: Guest,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """It told the user to destroy the VM for some that `vm set` changes,
    and dropped others without a word."""
    vm = VMInfo.load("x1")
    vm.mdt_disks, vm.ost_disks = 1, 2
    vm.image, vm.kernel = "/i", "/6.1/vmlinuz"
    if name == "numa_dist":
        vm.numa_nodes = 2
    vm.save()
    if name == "ost_pi":  # it refuses that instead
        assert _ltvm(monkeypatch, ["create", "x1", *WORDS[name]]) == 1
        assert "different OST PI layout" in capsys.readouterr().err
        return

    assert _ltvm(monkeypatch, ["create", "x1", *WORDS[name]]) == 0
    err = capsys.readouterr().err
    assert f"  {TABLE[name].flags[-1]}: " in err
    advice = re.search(r"`ltvm (vm set x1 .*)` makes", err)
    if name in ("target", "kernel"):
        target = "rocky9" if name == "target" else "rocky8"
        words = f"--target {target}"
        words += " --kernel 5.14-rhel9.3" if name == "kernel" else ""
        assert f"`ltvm vm reimage x1 {words}` gives it" in err
        assert "destroy" not in err
        return
    if TABLE[name].fixed:
        assert "`ltvm destroy x1` first" in err
        assert not advice
        return
    assert "destroy" not in err
    assert advice

    # The advice works, and then there is nothing to say.
    guest.state = ""
    assert _ltvm(monkeypatch, shlex.split(advice[1])) == 0
    assert VMInfo.load("x1") != vm
    capsys.readouterr()
    assert _ltvm(monkeypatch, ["create", "x1", *WORDS[name]]) == 0
    assert "ignored" not in capsys.readouterr().err

    # `vm set --live` takes none but --mem.
    if name != "mem":
        live = [*shlex.split(advice[1]), "--live", "--mem", "512"]
        assert _ltvm(monkeypatch, live) == 1
        assert "accepts no other changes" in capsys.readouterr().err

    # And the word for the default brings that back.
    option = TABLE[name]
    if option.unset or option.spelling == "tristate":
        guest.state = ""
        back = ["vm", "set", "x1", option.set_flag, option.unset or "default"]
        assert _ltvm(monkeypatch, back) == 0
        now = VMInfo.load("x1")
        assert dataclasses.replace(now, last_boot=vm.last_boot) == vm


def test_create_has_nothing_to_say_about_what_the_vm_has(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    vm = VMInfo.load("x1")
    vm.mem, vm.eth0_speed, vm.image = 2048, None, "/i"
    vm.kernel = "/a/5.14-rhel9.3-5.14.0-1.el9/vmlinuz"
    vm.save()
    words = (
        "rocky8 --arch x86_64 --variant base --kernel 5.14-rhel9.3 "
        "--mem 2048 --vcpus 2 --root-size 8G --disk-size 500M "
        "--backend native --image /i --ip 192.0.2.1 --eth0-speed 100000 "
        "--disk-floor 3G --wait 3"
    )
    assert _ltvm(monkeypatch, ["create", "x1", *words.split()]) == 0
    assert capsys.readouterr().err == ""


def test_a_target_without_its_flag_is_told_too(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _ltvm(monkeypatch, ["create", "x1", "rocky9"]) == 0
    err = capsys.readouterr().err
    assert "--target: requested rocky9, VM has rocky8" in err


def test_a_distance_table_from_a_file_is_told_as_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    table = tmp_path / "numactl"
    table.write_text(
        "node distances:\nnode   0   1\n  0:  10  15\n  1:  15  10\n"
    )
    argv = ["create", "x1", "--numa-dist-file", str(table)]
    assert _ltvm(monkeypatch, argv) == 0
    err = capsys.readouterr().err
    assert "--numa-dist: requested 10,15;15,10, VM has default" in err
    assert "`ltvm vm set x1 --numa-dist '10,15;15,10'`" in err


def test_an_old_record_is_not_guessed_at(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One that does not say which target, kernel or image it has."""
    VMInfo(name="x1", ip="192.0.2.1", created=1).save()
    argv = "create x1 --target rocky9 --kernel 5.14 --image /i".split()
    assert _ltvm(monkeypatch, argv) == 0
    assert capsys.readouterr().err == ""


def test_several_are_told_apart(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = "create x1 --vcpus 4 --root-size 16G --no-ksm --no-pin".split()
    assert _ltvm(monkeypatch, argv) == 0
    assert capsys.readouterr().err.splitlines() == [
        "warning: x1 already exists; these flags were ignored:",
        "  --vcpus: requested 4, VM has 2",
        "  --root-size: requested 16G, VM has 8G",
        "  --no-ksm: VM has ksm on",
        "  --pin: requested off, VM has default",
        "  `ltvm vm set x1 --vcpus 4 --ksm off --pin off` makes the change "
        "on a stopped VM",
        "  --root-size: fixed at create time; `ltvm destroy x1` first to "
        "change",
    ]


def test_vm_set_takes_what_the_table_says() -> None:
    others = {"help", "json", "verbose", "no_update", "arch"}
    others |= {"live", "current_kernel"}
    names = {option.set_name for option in SET_OPTIONS}
    assert _options("vm", "set").keys() == names | others


def test_vm_set_without_options_names_them(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _ltvm(monkeypatch, ["vm", "set", "x1"]) == 1
    err = capsys.readouterr().err
    assert not [o.set_flag for o in SET_OPTIONS if o.set_flag not in err]
