"""Characterization goldens for the QMP side of ltvm: the memory
snapshots, the failover faults, the disk snapshot's stop and start, and
the NMI.

Each case sets up VMs on the simulated host (tests/golden_host.py), then
records in order the QMP commands with their arguments and the other
steps a guest or its disks would notice: signals, qemu-img and cp runs,
QEMU launches, ssh commands.  Work the product spreads over threads runs
one node after another here, so a golden pins the phases, not a race.

Regenerate like the launch goldens, with ``LTVM_UPDATE_GOLDENS=1``.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import queue_ops
from tests.golden_host import (
    GOLDENS,
    LINUX,
    MACOS,
    Host,
    HostKind,
    check_golden,
    check_no_strays,
    make_host,
)

DIR = GOLDENS / "qmp"
VM = ("create", "co1-vm", "rocky9", "--owner", "golden")
CLUSTER = (
    "cluster",
    "create",
    "co2",
    "rocky9",
    "mgs+mds:co2-mds:1",
    "oss:co2-oss:2",
    "client:co2-c1",
    "--failover",
    "co2-mds-fo=co2-mds",
    "--owner",
    "golden",
)
SAVE = ("vm", "snapshot", "co1-vm", "t1", "--memory")
RESTORE = ("vm", "restore", "co1-vm", "t1", "--memory")
FAILOVER = ("cluster", "failover", "co2", "co2-mds")
FAILBACK = ("cluster", "failback", "co2", "co2-mds")


class Facets:
    """failover-facets.sh on the client: which node holds which facet."""

    def __init__(self, host: Host) -> None:
        self.host = host
        self.held: dict[str, tuple[str, str]] = {}
        # Whether MMP lets the partner take the targets.
        self.refuse_move = False

    def run(
        self, pair: Any, action: str, facets: list[str], timeout: int
    ) -> subprocess.CompletedProcess[str]:
        self.host.note(
            f"facets {pair.client.name} {action} {shlex.join(facets)}"
        )
        out = ""
        rc = 0
        home = (pair.primary.name, "mounted")
        for facet in facets:
            node, state = self.held.setdefault(facet, home)
            if action == "active":
                out += f"{facet} {node} {state}\n"
            elif action == "stop":
                self.held[facet] = (node, "unmounted")
            elif action == "start":
                self.held[facet] = (node, "mounted")
            elif action == "move" and self.refuse_move:
                rc = 1
            elif action == "move":
                here = node == pair.primary.name
                to = pair.partner if here else pair.primary
                self.held[facet] = (to.name, "mounted")
        return subprocess.CompletedProcess([], rc, out, "")


@dataclass(frozen=True)
class Case:
    name: str
    setup: tuple[tuple[str, ...], ...]
    steps: tuple[tuple[str, ...], ...]
    kind: HostKind = LINUX
    arrange: Callable[[Host, Facets], None] | None = None
    # Whether *arrange* holds during the setup too.
    from_start: bool = False


def _refuse_move(host: Host, facets: Facets) -> None:
    facets.refuse_move = True


def _no_signals(host: Host, facets: Facets) -> None:
    host.no_signals = True


def _no_mapped_ram(host: Host, facets: Facets) -> None:
    def answer(vm: str, command: str, args: Any) -> Any:
        if command == "query-migrate-capabilities":
            return [{"capability": "multifd", "state": False}]
        return None

    host.qmp_responders.append(answer)


def _fails(
    command: str, error: Exception, on: str = ""
) -> Callable[[Host, Facets], None]:
    """QMP *command* fails with *error*, on the VM *on* or on any."""

    def arrange(host: Host, facets: Facets) -> None:
        def answer(vm: str, asked: str, args: Any) -> Any:
            if asked == command and on in ("", vm):
                raise error
            return None

        host.qmp_responders.append(answer)

    return arrange


CASES = [
    Case("vm-save", (VM,), (SAVE,)),
    Case(
        "vm-save-delete",
        (VM, SAVE),
        (("vm", "snapshot", "co1-vm", "--memory", "--delete", "t1"),),
    ),
    Case("vm-save-no-mapped-ram", (VM,), (SAVE,), arrange=_no_mapped_ram),
    Case(
        "vm-save-pause-fails",
        (VM,),
        (SAVE,),
        arrange=_fails("stop", RuntimeError("refused")),
    ),
    Case(
        "vm-save-migrate-fails",
        (VM,),
        (SAVE,),
        arrange=_fails("migrate", RuntimeError("refused")),
    ),
    Case(
        "vm-save-migrate-times-out",
        (VM,),
        (SAVE,),
        arrange=_fails("migrate", TimeoutError("no answer")),
    ),
    Case("vm-restore", (VM, SAVE), (RESTORE,)),
    Case(
        "vm-restore-stopped",
        ((*VM, "--nic", "tcp", "--disk-prealloc"), SAVE, ("stop", "co1-vm")),
        (RESTORE,),
    ),
    Case(
        "vm-restore-no-mapped-ram",
        (VM, SAVE),
        (RESTORE,),
        arrange=_no_mapped_ram,
        from_start=True,
    ),
    Case(
        "vm-restore-load-fails",
        (VM, SAVE),
        (RESTORE,),
        arrange=_fails("migrate-incoming", RuntimeError("refused")),
    ),
    # QEMU 11.1 and later can save an NVMe disk, if it has no namespace
    # device of its own.
    Case("vm-save-nvme", ((*VM, "--nvme", "1G"),), (SAVE,)),
    Case("vm-restore-nvme", ((*VM, "--nvme", "1G"), SAVE), (RESTORE,)),
    Case("vm-save-ost-pi", ((*VM, "--ost-pi", "512"),), (SAVE,)),
    # There a hold keeps the host's network going around the pause.
    Case("vm-save-macos", ((*VM, "--nic", "tcp"),), (SAVE,), kind=MACOS),
    Case(
        "vm-save-pause-fails-macos",
        (VM,),
        (SAVE,),
        kind=MACOS,
        arrange=_fails("stop", RuntimeError("refused")),
    ),
    Case(
        "vm-save-hold-fails-macos",
        (VM,),
        (SAVE,),
        kind=MACOS,
        arrange=_fails("object-add", RuntimeError("refused")),
    ),
    Case("vm-save-nesting-macos", ((*VM, "--nesting"),), (SAVE,), kind=MACOS),
    Case(
        "vm-restore-macos",
        ((*VM, "--nic", "tcp"), SAVE),
        (RESTORE,),
        kind=MACOS,
    ),
    Case(
        "vm-save-shmrdma",
        ((*VM, "--shmrdma"),),
        (SAVE,),
    ),
    Case("cluster-save", (CLUSTER,), (("cluster", "snapshot", "co2", "t1"),)),
    Case(
        "cluster-save-one-pause-fails",
        (CLUSTER,),
        (("cluster", "snapshot", "co2", "t1"),),
        arrange=_fails("stop", RuntimeError("refused"), on="co2-oss"),
    ),
    Case(
        "cluster-restore",
        (CLUSTER, ("cluster", "snapshot", "co2", "t1")),
        (("cluster", "restore", "co2", "t1"),),
    ),
    Case(
        "cluster-restore-macos",
        (CLUSTER, ("cluster", "snapshot", "co2", "t1")),
        (("cluster", "restore", "co2", "t1"),),
        kind=MACOS,
    ),
    # The disk snapshot has no QMP: it stops QEMU and starts it again.
    Case("disk-snapshot", (VM,), (("vm", "snapshot", "co1-vm", "d1"),)),
    Case(
        "disk-restore",
        (VM, ("vm", "snapshot", "co1-vm", "d1")),
        (("vm", "restore", "co1-vm", "d1"),),
    ),
    Case("nmi", (VM,), (("vm", "nmi", "co1-vm"),)),
    *(
        Case(
            f"failover-{how}", (CLUSTER,), ((*FAILOVER, "--how", how), FAILBACK)
        )
        for how in ("umount", "kill", "panic", "freeze")
    ),
    Case(
        "failover-freeze-hold",
        (CLUSTER,),
        ((*FAILOVER, "--how", "freeze", "--hold"), FAILBACK),
    ),
    Case(
        "failover-freeze-link-fails",
        (CLUSTER,),
        ((*FAILOVER, "--how", "freeze"),),
        arrange=_fails("set_link", RuntimeError("refused")),
    ),
    Case(
        "failover-freeze-signal-fails",
        (CLUSTER,),
        ((*FAILOVER, "--how", "freeze"),),
        arrange=_no_signals,
    ),
    Case(
        "failover-split-brain",
        (CLUSTER,),
        ((*FAILOVER, "--how", "split-brain"),),
        arrange=_refuse_move,
    ),
    Case(
        "failover-freeze-macos",
        (CLUSTER,),
        ((*FAILOVER, "--how", "freeze"),),
        kind=MACOS,
    ),
    Case(
        "failover-kill-macos",
        (CLUSTER,),
        ((*FAILOVER, "--how", "kill"), FAILBACK),
        kind=MACOS,
    ),
]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_qmp_golden(
    case: Case,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ltvm_pkg import cluster_failover

    host = make_host(case.kind, tmp_path / "host", monkeypatch)
    facets = Facets(host)
    monkeypatch.setattr(
        cluster_failover._Pair,
        "facets_cmd",
        lambda pair, *a: facets.run(pair, *a),
    )
    lines = [f"# host: {case.kind.name}"]
    if case.arrange is not None and case.from_start:
        case.arrange(host, facets)
    for step in case.setup:
        rc = host.ltvm(*step)
        assert rc == 0, capsys.readouterr().err
        lines.append(f"# after: ltvm {shlex.join(step)}")
    host.take()
    capsys.readouterr()
    if case.arrange is not None and not case.from_start:
        case.arrange(host, facets)
    for step in case.steps:
        lines += host.play(step, capsys)
    check_golden(DIR / f"{case.name}.txt", "\n".join(lines) + "\n")


# Each fixture's shape and create options.  A QEMU with ltvm's vnet-hdr
# option gets a network that uses it (its socket is "v").
FORK_SHAPES = {
    "single": (LINUX, "single", []),
    "single-numa": (LINUX, "single", ["--numa-nodes=2"]),
    "single-shmrdma": (LINUX, "single", ["--shmrdma", "--nic=shmnet:net=tcp1"]),
    "cluster": (LINUX, "cluster", []),
    "cluster-vnet-hdr": (LINUX, "cluster", []),
    "cluster-shmrdma": (
        LINUX,
        "cluster",
        ["--shmrdma", "--nic=shmnet:net=tcp1"],
    ),
    "single-macos": (MACOS, "single", []),
    "cluster-macos": (MACOS, "cluster", []),
    "cluster-shmrdma-macos": (
        MACOS,
        "cluster",
        ["--shmrdma", "--nic=shmnet:net=tcp1"],
    ),
}


@pytest.mark.parametrize("name", FORK_SHAPES)
def test_fork_golden(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A suite queue's fork template and a worker started from it: the
    queue's own create, vm_fork.freeze and Template.launch.  The deploy
    and mount between them are guest work, which launches nothing."""
    from ltvm_pkg import vm_fork
    from ltvm_pkg.vm_state import ClusterInfo, VMInfo

    kind, shape, opts = FORK_SHAPES[name]
    host = make_host(kind, tmp_path / "host", monkeypatch)
    lines = [f"# host: {kind.name}, shape: {' '.join([shape, *opts])}"]

    def record(what: str) -> None:
        err = capsys.readouterr().err
        assert "error" not in err and "warning" not in err, err
        lines.extend([f"> {what}", *host.take()])

    cache = host.root / "forks"
    partial = cache / ".new"
    ops = queue_ops.Ops(
        {
            "target": "rocky9",
            "owner": "golden",
            "create_opts": opts,
            "cluster_create_opts": opts,
        },
        host.root / "queue",
    )
    nodes = ops.nodes("tpl", shape)
    clustered = ops.is_cluster(shape)
    config = {}
    # The addresses are those Forks.build_template gives.
    for i, node in enumerate(nodes, 100):
        (partial / node).mkdir(parents=True)
        config[node] = {
            "ram": str(partial / node / vm_fork.RAM),
            "ip": f"10.77.0.{i if clustered else 15}",
        }
    lan = "v" if name.endswith("vnet-hdr") else "s"
    network = str(host.sockets / ".fn-tpl" / lan) if clustered else ""
    source = partial / "source.json"
    source.write_text(json.dumps({"network": network, "nodes": config}))
    assert ops.create("tpl", shape, source), capsys.readouterr().err
    source.unlink()
    record("create the template")
    if name == "single-numa":
        # QEMU makes a missing file as big as the first node alone.
        ram = partial / "tpl" / vm_fork.RAM
        assert ram.stat().st_size == VMInfo.load("tpl").mem << 20
    for node in nodes:  # which QEMU makes
        (partial / node / vm_fork.RAM).touch()

    template = vm_fork.freeze(
        [VMInfo.load(node) for node in nodes],
        partial,
        cache / "template",
        {"deploy": []},
        "",
        0.0,
        ClusterInfo.load("tpl") if clustered else None,
        {},
    )
    record("freeze the template")

    template.launch("wrk", "golden", 0)
    record("launch a worker")
    check_golden(DIR / f"fork-{name}.txt", "\n".join(lines) + "\n")


def test_every_golden_has_a_case() -> None:
    names = [c.name for c in CASES] + [f"fork-{s}" for s in FORK_SHAPES]
    check_no_strays(DIR, {f"{name}.txt" for name in names})
