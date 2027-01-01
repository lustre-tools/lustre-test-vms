"""Stand-ins for the guests of one VM and of two clusters, for the tests
of what a mount sends them."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import deploy, lustre_mount, mount_check, real_nids, vm_state
from ltvm_pkg.cli.util import run_handler
from ltvm_pkg.vm_state import ClusterInfo, VMInfo
from tests.test_parser_coverage import ltvm

# A cluster of one node, which has everything the VM has.
ALL_ROLES = ["mgs", "mds", "oss", "client"]
NODES: dict[str, list[dict[str, Any]]] = {
    "one": [{"name": "one-a", "roles": ALL_ROLES}],
    "co1": [
        {"name": "co1-mds", "roles": ["mgs", "mds"]},
        {"name": "co1-oss", "roles": ["oss"]},
        {"name": "co1-cli", "roles": ["client"]},
        {"name": "co1-cli2", "roles": ["client"]},
    ],
}
# The MDTs and OSTs of each node, the VM "v" included.
DISKS = {
    "v": (1, 2),
    "one-a": (1, 2),
    "co1-mds": (1, 0),
    "co1-oss": (0, 2),
    "co1-cli": (0, 0),
    "co1-cli2": (0, 0),
}


class Guests:
    """Answers every ssh the mount code makes, and keeps what was sent."""

    def __init__(self) -> None:
        # (node, command, limit) in order.
        self.sent: list[tuple[str, str, float]] = []
        # Those of them that are the test framework's or the quick mount's,
        # by script.
        self.ran: list[tuple[str, str, str, float]] = []
        self.up: set[str] = set()
        self.block = True
        self.counts = "targets 1 2\nbackends ldiskfs"
        # A node's targets and clients, once llmount.sh has run.
        self.mounted = {
            name: f"{sum(disks)} {int('cli' in name or name in ('v', 'one-a'))}"
            for name, disks in DISKS.items()
        }
        self.status = {
            "llmount.sh": 0,
            "llmountcleanup.sh": 0,
            lustre_mount.QUICK: 0,
        }
        # The nodes with real NIDs on, those that loaded LNet so, and
        # whether the Lustre on them has LU-21736.
        self.real_nids: set[str] = set()
        self.loaded: set[str] = set()
        self.lu_21736 = True
        # The nodes whose setting cannot be changed.
        self.read_only: set[str] = set()
        # An answer to put in place of the usual one, or None for that.
        self.instead: Callable[[str, str], Any] = lambda name, command: None
        self.ips = {n: f"10.0.0.{i}" for i, n in enumerate(DISKS, 10)}
        self.names = {ip: n for n, ip in self.ips.items()}

    def ssh(
        self, ip: str, command: str, timeout: float = 120, **kw: Any
    ) -> subprocess.CompletedProcess[str]:
        name = self.names[ip]
        self.sent.append((name, command, timeout))
        r = self.instead(name, command)
        self._write(name, command)
        if isinstance(r, BaseException):
            raise r
        if r is not None:
            return r  # type: ignore[no-any-return]
        if self._changes(command) is not None and name in self.read_only:
            return subprocess.CompletedProcess(
                [], real_nids.CANNOT_WRITE, "", "Read-only file system"
            )
        out = ""
        if "echo up" in command:
            out = "up\n" if name in self.up else ""
            if name in self.real_nids:
                out += f"{real_nids.SAID}\n"
            if "cfg/local.sh" in command:
                out += "cluster\n" if self.block and name != "v" else ""
                out += self.counts + "\n"
        elif mount_check.DONE in command:
            out = self.checked(name, real=mount_check.script(True) in command)
        elif command == real_nids.READ and name in self.real_nids:
            out = f"{real_nids.SAID}\n"
        return subprocess.CompletedProcess([], 0, out, "")

    def checked(self, name: str, real: bool) -> str:
        """What mount_check.script() prints."""
        out = f"mounts {self.mounted[name]}\n"
        if real and name not in self.loaded:
            out += f"{mount_check.PROBLEM} LNet loaded without it\n"
        elif real and not self.lu_21736:
            out += f"{mount_check.PROBLEM} 0@lo: {real_nids.NEEDS}\n"
        return f"{out}{mount_check.DONE}\n"

    @staticmethod
    def _changes(command: str) -> bool | None:
        """What *command* sets real NIDs to, if it does."""
        for on in (True, False):
            if real_nids.write_command(on) in command:
                return on
        return None

    def _write(self, name: str, command: str) -> None:
        on = self._changes(command)
        if on is None or name in self.read_only:
            return
        (self.real_nids.add if on else self.real_nids.discard)(name)

    def watched(
        self,
        watch: lustre_mount._NodeWatch,
        node: str,
        command: str,
        script: str,
        *,
        quiet: bool = False,
    ) -> int:
        timeout = watch.limit
        self.sent.append((node, command, timeout))
        self.ran.append((script, node, command, timeout))
        self._write(node, command)
        if self._changes(command) is not None and node in self.read_only:
            return real_nids.CANNOT_WRITE
        if script == "llmount.sh":
            self.loaded = set(self.real_nids)
        return self.status[script]

    def watched_all(
        self,
        watch: lustre_mount._NodeWatch,
        commands: dict[str, str],
        script: str,
    ) -> dict[str, int]:
        """A status of -1 is a command that does not end."""
        ended = {
            node: self.watched(watch, node, command, script)
            for node, command in commands.items()
        }
        if -1 in ended.values():
            raise subprocess.TimeoutExpired(script, watch.limit)
        self.loaded |= self.real_nids & commands.keys()
        return ended

    def scripts(self) -> list[tuple[str, str]]:
        """The scripts that ran for a mount or unmount, and where."""
        return [(script, node) for script, node, _, _ in self.ran]

    def last(self) -> str:
        return self.ran[-1][2]

    def limit(self) -> float:
        return self.ran[-1][3]


def install(monkeypatch: pytest.MonkeyPatch, sockets: Path) -> Guests:
    """Save the records and put the guests behind them."""
    guests = Guests()
    monkeypatch.setattr(vm_state, "SOCKETS", sockets)
    for name, (mdts, osts) in DISKS.items():
        VMInfo(
            name,
            guests.ips[name],
            mdt_disks=mdts,
            ost_disks=osts,
            os_id="rocky9",
        ).save()
    for name, nodes in NODES.items():
        full = [
            {**n, "mdt_disks": DISKS[n["name"]][0]}
            | {"ost_disks": DISKS[n["name"]][1]}
            for n in nodes
        ]
        ClusterInfo(name, full).save()
    monkeypatch.setattr(lustre_mount, "run_ssh", guests.ssh)
    monkeypatch.setattr(deploy, "run_ssh", guests.ssh)
    monkeypatch.setattr(
        lustre_mount._NodeWatch,
        "run",
        lambda watch, *a, **kw: guests.watched(watch, *a, **kw),
    )
    monkeypatch.setattr(
        lustre_mount._NodeWatch,
        "run_all",
        lambda watch, *a, **kw: guests.watched_all(watch, *a, **kw),
    )
    monkeypatch.setattr(lustre_mount, "is_running", lambda vm: True)
    return guests


def command(*argv: str) -> int:
    """Run ltvm's own command line, as its main() does."""
    args = ltvm.build_parser().parse_args(argv)
    return run_handler(args.func, args, args.json)
