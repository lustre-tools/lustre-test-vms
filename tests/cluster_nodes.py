"""`ltvm cluster create` without its VMs, for tests of what it asks of
them and of what it does around them."""

from __future__ import annotations

import argparse
import contextlib
import io
import subprocess
from collections.abc import Iterator, Sequence
from typing import Any

import pytest

from ltvm_pkg import remote_host, vm_cluster
from ltvm_pkg.vm_options import VMOptions
from ltvm_pkg.vm_state import ClusterNode, VMInfo


def node_argv(
    node: ClusterNode, *, nvme: Sequence[int] = (), **common: Any
) -> list[str]:
    """What the VM of *node* is made with, as options of `ltvm create`, in a
    cluster made with *common*.  *nvme*: the sizes of its NVMe disks."""
    options = VMOptions(**common)
    none: dict[str, str | None] = {node.name: None}
    made = vm_cluster._node_vm(
        node,
        options,
        vm_cluster._NodeOptions(
            target=options.target,
            arch=options.arch,
            kernel=options.kernel,
            variant=options.variant,
            own_targets=none,
            own_kernels=none,
            own_variants=none,
            nvme={node.name: list(nvme)},
        ),
        vm_cluster._Placement({}, {}, {}, {}),
        {node.name} if options.share_disks else set(),
        "ID",
    )
    return made.argv()


class FakeNodes:
    """vm_create.create_nodes, whose VMs are up at once and are no more than
    their records."""

    def __init__(self) -> None:
        self.specs: dict[str, argparse.Namespace] = {}
        self.wait = 0

    def argv(self, name: str) -> list[str]:
        return VMOptions.from_args(self.specs[name]).argv()

    @contextlib.contextmanager
    def __call__(
        self,
        specs: Sequence[argparse.Namespace],
        wait: int = 0,
        *,
        cluster: str = "",
        fork: bool = False,
    ) -> Iterator[list[VMInfo]]:
        self.wait = wait
        vms = []
        for n, args in enumerate(specs, 30):
            self.specs[args.name] = args
            ip = f"192.0.2.{n}"
            vm = VMInfo(
                name=args.name,
                ip=remote_host.join(ip, args.host) if args.host else ip,
                remote_host=args.host,
                owner_id=args.owner_id,
                creation_id=str(args.creation_id),
            )
            vm.save()
            vms.append(vm)
        yield vms


class OtherHost:
    """h1 and the ltvm there, as vm_create asks it for a cluster's nodes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.vms: dict[str, str] = {}  # their creation ids
        self.created: list[list[str]] = []
        self.says = ""  # in a create that fails
        self.fault: Exception | None = None  # of copying a record
        monkeypatch.setattr(vm_cluster, "_preflight_hosts", lambda *_a: None)
        monkeypatch.setattr(remote_host, "start_create", self._create)
        monkeypatch.setattr(remote_host, "run_host_ltvm", self._run)
        monkeypatch.setattr(remote_host, "mirror_record", self._mirror)

    def _create(self, _host: str, argv: list[str], **_kw: Any) -> Any:
        self.created.append(argv)
        self.vms[argv[1]] = argv[argv.index("--creation-id") + 1]
        return argparse.Namespace(
            stdin=io.StringIO(),
            stdout=io.StringIO("creating\n" + self.says),
            wait=lambda timeout=None: 1 if self.says else 0,
        )

    def _run(
        self, _host: str, argv: list[str], **_kw: Any
    ) -> subprocess.CompletedProcess[str]:
        command, name, flag, creation_id = argv
        assert (command, flag) == ("destroy", "--if-creation-id")
        if self.vms.get(name) == creation_id:
            del self.vms[name]
        return subprocess.CompletedProcess(argv, 0, "", "")

    def _mirror(self, host: str, name: str) -> None:
        if self.fault:
            raise self.fault
        VMInfo(
            name=name,
            ip=remote_host.join(
                f"192.0.2.{40 + [*self.vms].index(name)}", host
            ),
            remote_host=host,
            creation_id=self.vms[name],
        ).save()
