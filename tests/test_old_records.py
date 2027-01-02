"""The VMs and clusters an earlier ltvm made go on working.

tests/fixtures/records holds what ltvm wrote on a real host on
2027-01-01 (commit fe1dbd3e), with names, addresses and paths changed:

- old1, a plain VM that was never deployed to
- old2, one with two more NICs, deployed with --ost-count 2 and --fstype
  ldiskfs
- oldc, a cluster that was never deployed
- oldf, a deployed one with a failover pair, and --ost-count 2

A .local.sh is what the deploy left in the cfg/local.sh of the guest that
mounts.

Never write these again with a newer ltvm.  When the records change, add
the new form beside them.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from ltvm_pkg import (
    cluster_failover,
    deploy,
    local_sh,
    mount_check,
)
from ltvm_pkg.vm_state import ClusterInfo, VMInfo
from tests.golden_host import LINUX, Host, make_host
from tests.test_qmp_goldens import Facets

RECORDS = Path(__file__).parent / "fixtures" / "records"
VMS = sorted(p.stem for p in RECORDS.glob("*.info"))
CLUSTERS = sorted(p.stem for p in RECORDS.glob("*.cluster"))
NODES = {
    "old1": ["old1"],
    "old2": ["old2"],
    "oldc": ["oldc-mds", "oldc-oss"],
    "oldf": ["oldf-mds", "oldf-o1", "oldf-c1", "oldf-o2"],
}


class _Answer(subprocess.CompletedProcess[str]):
    """A guest command that ended, for a run() and for a Popen()."""

    def __enter__(self) -> _Answer:
        return self

    def __exit__(self, *_a: object) -> None:
        pass

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode

    poll = wait


def _guest(argv: list[str]) -> _Answer | None:
    """What the guest of an old record answers, where a command needs it."""
    at = next((a for a in argv if a.startswith("root@")), None)
    if at is None:
        return None
    vm = next(v for v in map(VMInfo.load, VMS) if f"root@{v.ip}" == at)
    command, out = argv[-1], ""
    kept = RECORDS / f"{vm.name[:4]}.local.sh"
    text = kept.read_text() if kept.exists() else ""
    if "|| echo cluster" in command:
        # What a mount asks first, here of the file that is kept.
        counts = (
            re.findall(rf"^{name}=.*:-(\d+)}}", text, re.M) or [default]
            for name, default in (("MDSCOUNT", "1"), ("OSTCOUNT", "2"))
        )
        out = f"targets {' '.join(c[-1] for c in counts)}\n"
        if local_sh.BLOCKS[local_sh.CLUSTER] in text:
            out += "cluster\n"
        out += f"{deploy._FILE_ASKED}\n{text}\n"
    if "ip -o addr show" in command:
        ips = [vm.ip, *filter(None, vm.nic_ips)]
        out += f"{deploy._LNET_ASKED}\n--\n" + "".join(
            f"{i + 2}: eth{i}    inet {ip}/24 scope global eth{i}\n"
            for i, ip in enumerate(ips)
        )
    elif command.startswith("cat ") and "cfg/local.sh" in command:
        out = text
    elif mount_check.DONE in command:
        out = f"mounts {vm.mdt_disks + vm.ost_disks} 1\n{mount_check.DONE}\n"
    return _Answer(argv, 0, out, "")


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    """A host with all of them, stopped."""
    h = make_host(LINUX, tmp_path / "host", monkeypatch)
    h.responders.append(_guest)
    facets = Facets(h)
    monkeypatch.setattr(
        cluster_failover._Pair,
        "facets_cmd",
        lambda pair, *a: facets.run(pair, *a),
    )
    for name, text in _as_written(h).items():
        (h.sockets / name).write_bytes(text)
    for name in VMS:
        vm = VMInfo.load(name)
        for path, stamp in ((vm.image, vm.image_id), (vm.kernel, vm.kernel_id)):
            # A start refuses a base image that is not the one it had.
            size, mtime = map(int, stamp.split(":"))
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).touch()
            os.truncate(path, size)
            os.utime(path, ns=(mtime, mtime))
        vm.overlay_path.touch()
        for disk in range(1, vm.mdt_disks + vm.ost_disks + 1):
            (h.overlays / f"{name}-disk{disk}.img").touch()
    return h


def _as_written(host: Host) -> dict[str, bytes]:
    """The records as the earlier ltvm left them, with this host's paths."""
    return {
        p.name: p.read_bytes().replace(b"/srv/ltvm", bytes(host.root))
        for p in (*RECORDS.glob("*.info"), *RECORDS.glob("*.cluster"))
    }


def _records(host: Host) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in host.sockets.iterdir()}


def _ltvm(name: str, command: str, *args: str) -> list[str]:
    """`ltvm COMMAND NAME`, for a VM or for a cluster."""
    if name in CLUSTERS:
        return ["cluster", command, name, *args]
    if command in ("status", "snapshot", "restore"):
        return ["vm", command, name, *args]
    return [command, name, *args]


def test_the_set_is_whole() -> None:
    assert sorted(sum(NODES.values(), [])) == VMS
    assert sorted(set(NODES) - set(VMS)) == CLUSTERS


def test_what_they_say(host: Host) -> None:
    old2 = VMInfo.load("old2")
    assert [n.type for n in old2.nics] == ["tcp", "tcp"]
    assert (old2.mdt_disks, old2.ost_disks) == (1, 3)
    oldf = ClusterInfo.load("oldf")
    assert (oldf.ip_family, oldf.ost_count, oldf.fstype) == (
        "ipv4",
        2,
        "ldiskfs",
    )
    assert [n.failover_for for n in oldf.get_nodes()] == ["", "", "", "oldf-o1"]
    oldc = ClusterInfo.load("oldc")
    assert (oldc.ip_family, oldc.ost_count, oldc.fstype) == ("", 0, "")


def test_reading_writes_nothing(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    def files() -> dict[str, int]:
        return {p.name: p.stat().st_ino for p in host.sockets.iterdir()}

    before = files()
    for argv in (
        ["list"],
        ["list", "--json"],
        ["cluster", "list"],
        *(["vm", "record", name] for name in VMS),
        *(["cluster", "status", name] for name in CLUSTERS),
        *(_ltvm(name, "snapshot", "--list", "--memory") for name in VMS),
        *(_ltvm(name, "snapshot", "--list") for name in CLUSTERS),
    ):
        assert host.ltvm(*argv) == 0, (argv, capsys.readouterr().err)
    assert _records(host) == _as_written(host)
    assert files() == before  # each is replaced when it is saved


@pytest.mark.parametrize("name", NODES)
def test_it_works_from_start_to_destroy(
    name: str, host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    nodes = NODES[name]
    others = {k: v for k, v in _as_written(host).items() if k[:4] != name}

    def run(*argv: str) -> str:
        rc = host.ltvm(*argv)
        out, err = capsys.readouterr()
        assert rc == 0, (argv, err)
        return out

    def running() -> list[str]:
        return [n for n in nodes if host.qemu_of(n)]

    run(*_ltvm(name, "start"))
    assert running() == nodes
    if name == "oldc":
        assert host.ltvm("cluster", "llmount", name) == 1
        assert "ltvm cluster deploy oldc" in capsys.readouterr().err
    else:
        run(*_ltvm(name, "llmount"))
    memory = [] if name in CLUSTERS else ["--memory"]
    run(*_ltvm(name, "snapshot", "t1", *memory))
    run(*_ltvm(name, "restore", "t1", *memory))
    assert running() == nodes
    for node in nodes:
        run("vm", "snapshot", node, "d1")
        run("vm", "restore", node, "d1")
    assert running() == nodes
    run(*_ltvm(name, "stop"))
    assert running() == []
    if name not in CLUSTERS:
        last = run("create", name, "--json").splitlines()[-1]
        assert json.loads(last)["action"] == "started"
    run(*_ltvm(name, "destroy"))
    assert running() == []
    assert _records(host) == others
