"""QMP memory snapshot operations with scripted replies."""

from __future__ import annotations

from collections import deque
from pathlib import Path
from threading import Barrier, Event
from typing import Any

import pytest

from ltvm_pkg import mem_snapshot_qmp as snapshot
from ltvm_pkg.vm_state import VMInfo

MULTIFD = {"capability": "multifd", "state": False}
MAPPED_RAM = {"capability": "mapped-ram", "state": False}


class ScriptedQmp:
    def __init__(self, **replies: list[tuple[str, Any]]) -> None:
        self.replies = {name: deque(script) for name, script in replies.items()}
        self.calls: list[tuple[str, str, dict[str, Any] | None, float]] = []

    def __call__(
        self,
        vm: VMInfo,
        command: str,
        arguments: dict[str, Any] | None,
        timeout: float,
    ) -> Any:
        self.calls.append((vm.name, command, arguments, timeout))
        assert self.replies[vm.name], (
            f"unexpected command on {vm.name}: {command}"
        )
        expected, reply = self.replies[vm.name].popleft()
        assert command == expected
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def drained(self) -> None:
        assert all(not remaining for remaining in self.replies.values()), (
            self.replies
        )


class FakeClock:
    now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def nodes() -> list[VMInfo]:
    return [
        VMInfo(name=name, ip="192.0.2.2") for name in ("mds", "oss", "client")
    ]


def test_default_qmp(
    nodes: list[VMInfo], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from ltvm_pkg import vm_commands, vm_state

    monkeypatch.setattr(vm_state, "SOCKETS", tmp_path)

    def execute(
        socket: Path,
        command: str,
        arguments: dict[str, Any] | None,
        timeout: float,
    ) -> object:
        assert (socket, command, arguments, timeout) == (
            tmp_path / "mds.qmp",
            "test-command",
            {"option": 1},
            5.0,
        )
        return answer

    answer = object()
    monkeypatch.setattr(vm_commands, "qmp_execute", execute)
    assert (
        snapshot.default_qmp(nodes[0], "test-command", {"option": 1}) is answer
    )


@pytest.mark.parametrize("resume_error", [None, OSError("lost socket")])
def test_pause_all_rolls_back(
    nodes: list[VMInfo], resume_error: OSError | None
) -> None:
    together = Barrier(len(nodes), timeout=5)
    script = ScriptedQmp(
        mds=[("stop", {}), ("cont", {})],
        # A stop that failed may still have paused the node (a lost
        # reply), so it is resumed too.
        oss=[("stop", RuntimeError("stop failed")), ("cont", {})],
        client=[("stop", {}), ("cont", resume_error)],
    )

    def qmp(
        vm: VMInfo,
        command: str,
        arguments: dict[str, Any] | None,
        timeout: float,
    ) -> Any:
        if command == "stop":
            together.wait()
        return script(vm, command, arguments, timeout)

    with pytest.raises(snapshot.SnapshotQmpError) as caught:
        snapshot.pause_all(iter(nodes), qmp=qmp)
    expected = {"oss": "stop failed"}
    if resume_error:
        expected["client"] = "resume after failed pause: lost socket"
    assert caught.value.failures == expected
    assert all(name in str(caught.value) for name in expected)
    assert [command for _, command, _, _ in script.calls] == ["stop"] * 3 + [
        "cont"
    ] * 3
    script.drained()


def test_resume_all_collects_failures(nodes: list[VMInfo]) -> None:
    qmp = ScriptedQmp(
        mds=[("cont", OSError("lost socket"))],
        oss=[("cont", {})],
        client=[("cont", RuntimeError("disk not available"))],
    )
    with pytest.raises(snapshot.SnapshotQmpError) as caught:
        snapshot.resume_all(nodes, qmp=qmp)
    assert caught.value.failures == {
        "mds": "lost socket",
        "client": "disk not available",
    }
    assert "mds" in str(caught.value)
    assert "client" in str(caught.value)
    qmp.drained()


def test_run_parallel_wait_timeout(nodes: list[VMInfo]) -> None:
    release = Event()
    done = Event()

    def work(vm: VMInfo) -> None:
        try:
            assert vm is nodes[0]
            assert release.wait(5)
        finally:
            done.set()

    try:
        result = snapshot.run_parallel(nodes[:1], work, timeout=0)
        assert isinstance(result["mds"], TimeoutError)
    finally:
        release.set()
        assert done.wait(5)


def test_root_snapshots(nodes: list[VMInfo]) -> None:
    create = "blockdev-snapshot-internal-sync"
    delete = "blockdev-snapshot-delete-internal-sync"
    qmp = ScriptedQmp(
        mds=[
            (create, {}),
            (delete, {"name": "ltvm-mem.ready"}),
            (
                delete,
                RuntimeError(
                    "Snapshot with id 'null' and name 'ltvm-mem.ready' "
                    "does not exist on device 'rootfs'"
                ),
            ),
            (
                delete,
                RuntimeError(
                    "Cannot find device='rootfs' nor node-name='rootfs'"
                ),
            ),
        ]
    )
    vm = nodes[0]
    snapshot.root_snapshot_create(vm, "ready", qmp=qmp)
    snapshot.root_snapshot_delete(vm, "ready", qmp=qmp)
    snapshot.root_snapshot_delete(vm, "ready", qmp=qmp)
    with pytest.raises(RuntimeError, match="Cannot find device"):
        snapshot.root_snapshot_delete(vm, "ready", qmp=qmp, timeout=7)
    assert qmp.calls == [
        ("mds", cmd, {"device": "rootfs", "name": "ltvm-mem.ready"}, timeout)
        for cmd, timeout in (
            (create, 60),
            (delete, 60),
            (delete, 60),
            (delete, 7),
        )
    ]
    qmp.drained()


@pytest.mark.parametrize("supported", [True, False])
def test_mapped_ram_supported(nodes: list[VMInfo], supported: bool) -> None:
    caps = [MULTIFD, MAPPED_RAM] if supported else [MULTIFD]
    qmp = ScriptedQmp(mds=[("query-migrate-capabilities", caps)])
    assert snapshot.mapped_ram_supported(nodes[0], qmp=qmp) is supported
    qmp.drained()


def test_whpx_file_migration(nodes: list[VMInfo]) -> None:
    vm = nodes[0]
    vm.backend = "whpx"
    qmp = ScriptedQmp(
        mds=[
            ("migrate-set-capabilities", {}),
            ("migrate-incoming", {}),
            ("query-status", {"status": "paused"}),
        ]
    )
    assert not snapshot.mapped_ram_supported(vm, qmp=qmp)
    snapshot.load_ram(
        vm,
        Path("/mnt/c/guest RAM,mounted.ram"),
        mapped_ram=False,
        timeout=20,
        alive=lambda: True,
        qmp=qmp,
    )
    assert qmp.calls[0][2] == {
        "capabilities": [{"capability": "multifd", "state": False}]
    }
    assert qmp.calls[1][2] == {
        "channels": [
            {
                "channel-type": "main",
                "addr": {
                    "transport": "file",
                    "filename": "C:/guest RAM,mounted.ram",
                    "offset": 0,
                },
            }
        ]
    }
    qmp.drained()


@pytest.mark.parametrize(
    ("mapped", "available"), [(True, True), (False, True), (False, False)]
)
def test_save_ram(
    nodes: list[VMInfo], tmp_path: Path, mapped: bool, available: bool
) -> None:
    path = tmp_path / "guest ram"
    path.write_bytes(b"RAM")
    calls: list[tuple[str, Any]] = [("migrate-set-parameters", {})]
    if not mapped:
        caps = [MULTIFD, MAPPED_RAM] if available else [MULTIFD]
        calls.append(("query-migrate-capabilities", caps))
    qmp = ScriptedQmp(
        mds=calls
        + [
            ("migrate-set-capabilities", {}),
            ("migrate", {}),
            ("query-migrate", {"status": "active"}),
            ("query-migrate", {"status": "completed"}),
        ]
    )
    clock = FakeClock()
    assert (
        snapshot.save_ram(
            nodes[0],
            path,
            mapped_ram=mapped,
            timeout=20,
            qmp=qmp,
            clock=clock,
            sleep=clock.sleep,
        )
        == 3
    )
    assert clock.now == 0.05
    requests = {command: args for _, command, args, _ in qmp.calls}
    parameters = requests["migrate-set-parameters"]
    assert parameters is not None
    assert parameters["max-bandwidth"] >= 1024**3
    if mapped:
        assert parameters["multifd-channels"] == 4
    cap_names = ["multifd", "mapped-ram"] if available else ["multifd"]
    assert requests["migrate-set-capabilities"] == {
        "capabilities": [
            {"capability": cap, "state": mapped} for cap in cap_names
        ]
    }
    assert requests["migrate"] == {"uri": f"file:{path}"}
    qmp.drained()


@pytest.mark.parametrize("state", ["failed", "cancelled"])
def test_save_ram_migration_error(
    nodes: list[VMInfo], tmp_path: Path, state: str
) -> None:
    qmp = ScriptedQmp(
        mds=[
            ("migrate-set-parameters", {}),
            ("migrate-set-capabilities", {}),
            ("migrate", {}),
            (
                "query-migrate",
                {"status": state, "error-desc": "QEMU error detail"},
            ),
        ]
    )
    clock = FakeClock()
    with pytest.raises(RuntimeError, match=f"{state}: QEMU error detail"):
        snapshot.save_ram(
            nodes[0],
            tmp_path / "guest.ram",
            mapped_ram=True,
            timeout=20,
            qmp=qmp,
            clock=clock,
            sleep=clock.sleep,
        )
    qmp.drained()


def test_save_ram_timeout_cancels(nodes: list[VMInfo], tmp_path: Path) -> None:
    qmp = ScriptedQmp(
        mds=[
            ("migrate-set-parameters", {}),
            ("migrate-set-capabilities", {}),
            ("migrate", {}),
            ("query-migrate", {"status": "active"}),
            ("query-migrate", {"status": "active"}),
            ("migrate_cancel", {}),
            # The guest is not resumed until the cancel has finished.
            ("query-migrate", {"status": "cancelling"}),
            ("query-migrate", {"status": "cancelled"}),
        ]
    )
    clock = FakeClock()
    with pytest.raises(TimeoutError, match="RAM save timed out"):
        snapshot.save_ram(
            nodes[0],
            tmp_path / "guest.ram",
            mapped_ram=True,
            timeout=0.08,
            qmp=qmp,
            clock=clock,
            sleep=clock.sleep,
        )
    assert clock.now == pytest.approx(0.13)
    assert qmp.calls[-4][3] == pytest.approx(0.03)
    assert qmp.calls[-3][1] == "migrate_cancel"
    qmp.drained()


def test_save_ram_timeout_reports_cancel_error(
    nodes: list[VMInfo], tmp_path: Path
) -> None:
    qmp = ScriptedQmp(
        mds=[
            ("migrate-set-parameters", {}),
            ("migrate-set-capabilities", {}),
            ("migrate", TimeoutError()),
            ("migrate_cancel", OSError("lost socket")),
        ]
    )
    clock = FakeClock()
    with pytest.raises(
        TimeoutError, match="migrate_cancel failed: lost socket"
    ):
        snapshot.save_ram(
            nodes[0],
            tmp_path / "guest.ram",
            mapped_ram=True,
            timeout=20,
            qmp=qmp,
            clock=clock,
            sleep=clock.sleep,
        )
    qmp.drained()


def test_load_ram_waits_for_paused(nodes: list[VMInfo], tmp_path: Path) -> None:
    qmp = ScriptedQmp(
        mds=[
            ("migrate-set-parameters", {}),
            ("migrate-set-capabilities", {}),
            ("migrate-incoming", {}),
            ("query-status", {"status": "inmigrate"}),
            ("query-status", {"status": "paused"}),
        ]
    )
    clock = FakeClock()
    path = tmp_path / "guest.ram"
    snapshot.load_ram(
        nodes[0],
        path,
        mapped_ram=True,
        timeout=20,
        alive=lambda: True,
        qmp=qmp,
        clock=clock,
        sleep=clock.sleep,
    )
    assert clock.now == 0.05
    assert qmp.calls[:3] == [
        ("mds", "migrate-set-parameters", {"multifd-channels": 4}, 5.0),
        (
            "mds",
            "migrate-set-capabilities",
            {
                "capabilities": [
                    dict(MULTIFD, state=True),
                    dict(MAPPED_RAM, state=True),
                ]
            },
            5.0,
        ),
        ("mds", "migrate-incoming", {"uri": f"file:{path}"}, 20),
    ]
    qmp.drained()


def test_load_ram_qemu_died(nodes: list[VMInfo], tmp_path: Path) -> None:
    qmp = ScriptedQmp(
        mds=[
            ("query-migrate-capabilities", [MULTIFD]),
            ("migrate-set-capabilities", {}),
            ("migrate-incoming", {}),
            ("query-status", ConnectionResetError("QMP reset")),
        ]
    )
    clock = FakeClock()
    # The broken QMP transport can precede the process exit.
    with pytest.raises(RuntimeError, match="QEMU exited while loading RAM"):
        snapshot.load_ram(
            nodes[0],
            tmp_path / "corrupt.ram",
            mapped_ram=False,
            timeout=20,
            alive=lambda: clock.now == 0,
            qmp=qmp,
            clock=clock,
            sleep=clock.sleep,
        )
    assert qmp.calls[1][2] == {"capabilities": [MULTIFD]}
    qmp.drained()


@pytest.mark.parametrize("state", ["running", "internal-error", "io-error"])
def test_load_ram_unexpected_state(
    nodes: list[VMInfo], tmp_path: Path, state: str
) -> None:
    qmp = ScriptedQmp(
        mds=[
            ("query-migrate-capabilities", [MULTIFD, MAPPED_RAM]),
            ("migrate-set-capabilities", {}),
            ("migrate-incoming", {}),
            ("query-status", {"status": state}),
        ]
    )
    clock = FakeClock()
    with pytest.raises(RuntimeError, match=f"unexpected state '{state}'"):
        snapshot.load_ram(
            nodes[0],
            tmp_path / "guest.ram",
            mapped_ram=False,
            timeout=20,
            alive=lambda: True,
            qmp=qmp,
            clock=clock,
            sleep=clock.sleep,
        )
    assert qmp.calls[1][2] == {"capabilities": [MULTIFD, MAPPED_RAM]}
    qmp.drained()


def test_load_ram_timeout(nodes: list[VMInfo], tmp_path: Path) -> None:
    qmp = ScriptedQmp(
        mds=[
            ("query-migrate-capabilities", [MULTIFD]),
            ("migrate-set-capabilities", {}),
            ("migrate-incoming", {}),
            ("query-status", {"status": "inmigrate"}),
        ]
    )
    clock = FakeClock()
    with pytest.raises(TimeoutError, match="RAM load timed out"):
        snapshot.load_ram(
            nodes[0],
            tmp_path / "guest.ram",
            mapped_ram=False,
            timeout=0.04,
            alive=lambda: True,
            qmp=qmp,
            clock=clock,
            sleep=clock.sleep,
        )
    assert clock.now == 0.04
    qmp.drained()


def test_save_all_paths_and_sizes(nodes: list[VMInfo], tmp_path: Path) -> None:
    paths = {vm.name: tmp_path / f"{vm.name}.ram" for vm in nodes}
    sizes = {
        vm.name: paths[vm.name].write_bytes(b"x" * i)
        for i, vm in enumerate(nodes, 1)
    }
    qmp = ScriptedQmp(
        **{
            vm.name: [
                ("migrate-set-parameters", {}),
                ("migrate-set-capabilities", {}),
                ("migrate", {}),
                ("query-migrate", {"status": "completed"}),
            ]
            for vm in nodes
        }
    )
    assert (
        snapshot.save_all(nodes, paths, mapped_ram=True, timeout=20, qmp=qmp)
        == sizes
    )
    assert {
        name: args
        for name, command, args, _ in qmp.calls
        if command == "migrate"
    } == {name: {"uri": f"file:{path}"} for name, path in paths.items()}
    qmp.drained()


@pytest.mark.parametrize("loading", [True, False])
def test_ram_wrappers_collect_failures(
    nodes: list[VMInfo], tmp_path: Path, loading: bool
) -> None:
    command = "migrate-incoming" if loading else "migrate"
    setup: list[tuple[str, Any]] = [
        ("migrate-set-parameters", {}),
        ("migrate-set-capabilities", {}),
    ]
    qmp = ScriptedQmp(
        mds=setup + [(command, RuntimeError("cannot open mds file"))],
        oss=setup + [(command, OSError("lost oss socket"))],
    )
    with pytest.raises(snapshot.SnapshotQmpError) as caught:
        paths = {vm.name: tmp_path / f"{vm.name}.ram" for vm in nodes}
        if loading:
            snapshot.load_all(
                nodes,
                paths,
                mapped_ram=True,
                timeout=20,
                alive=lambda vm: vm.name != "client",
                qmp=qmp,
            )
        else:
            paths.pop("client")
            snapshot.save_all(
                nodes, paths, mapped_ram=True, timeout=20, qmp=qmp
            )
    assert caught.value.failures["mds"] == "cannot open mds file"
    assert caught.value.failures["oss"] == "lost oss socket"
    expected_client = "QEMU exited while loading RAM" if loading else "'client'"
    assert expected_client in caught.value.failures["client"]
    assert all(vm.name in str(caught.value) for vm in nodes)
    qmp.drained()
