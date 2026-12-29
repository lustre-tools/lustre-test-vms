"""`ltvm cluster failover/failback`."""

from __future__ import annotations

import json
import subprocess
from typing import Any
from unittest.mock import Mock, call, patch

import pytest

from ltvm_pkg import cluster_failover, whpx_failover
from ltvm_pkg.vm_state import ClusterInfo


def _cluster(*nodes: tuple[Any, ...]) -> ClusterInfo:
    """(name, roles, mdt, ost, ip[, failover_for]) tuples."""
    return ClusterInfo(
        name="g",
        nodes=[
            {
                "name": n[0],
                "roles": list(n[1]),
                "mdt_disks": n[2],
                "ost_disks": n[3],
                "ip": n[4],
                **({"failover_for": n[5]} if len(n) > 5 else {}),
            }
            for n in nodes
        ],
    )


class TestNodeFacets:
    def test_combined_mgs_moves_with_mds1(self) -> None:
        c = _cluster(
            ("g-mds1", ["mgs", "mds"], 1, 0, "10.0.0.10"),
            ("g-oss1", ["oss"], 0, 2, "10.0.0.11"),
            ("g-c", ["client"], 0, 0, "10.0.0.12"),
        )
        assert cluster_failover.node_facets(c) == {
            "g-mds1": ["mds1"],
            "g-oss1": ["ost1", "ost2"],
        }

    def test_separate_mgs_is_its_own_facet(self) -> None:
        c = _cluster(
            ("g-mgs", ["mgs"], 0, 0, "10.0.0.9"),
            ("g-mds1", ["mds"], 1, 0, "10.0.0.10"),
            ("g-oss1", ["oss"], 0, 1, "10.0.0.11"),
        )
        assert cluster_failover.node_facets(c)["g-mgs"] == ["mgs"]

    def test_indexes_follow_node_order(self) -> None:
        c = _cluster(
            ("g-mds1", ["mgs", "mds"], 2, 0, "10.0.0.10"),
            ("g-oss1", ["oss"], 0, 2, "10.0.0.11"),
            ("g-oss2", ["oss"], 0, 1, "10.0.0.12"),
        )
        f = cluster_failover.node_facets(c)
        assert f["g-mds1"] == ["mds1", "mds2"]
        assert f["g-oss2"] == ["ost3"]

    def test_mdt_facets_follow_the_recorded_placement(self) -> None:
        """A failover moves the facets deploy put on the node."""
        c = _cluster(
            ("g-mds1", ["mgs", "mds"], 2, 0, "10.0.0.10"),
            ("g-mds2", ["mds"], 2, 0, "10.0.0.11"),
        )
        f = cluster_failover.node_facets(c)
        assert (f["g-mds1"], f["g-mds2"]) == (
            ["mds1", "mds3"],
            ["mds2", "mds4"],
        )
        c.mdt_placement = "consecutive"
        f = cluster_failover.node_facets(c)
        assert (f["g-mds1"], f["g-mds2"]) == (
            ["mds1", "mds2"],
            ["mds3", "mds4"],
        )


class TestPair:
    def _c(self) -> ClusterInfo:
        return _cluster(
            ("g-mds1", ["mgs", "mds"], 1, 0, "10.0.0.10"),
            ("g-oss1", ["oss"], 0, 2, "10.0.0.11"),
            ("g-c", ["client"], 0, 0, "10.0.0.12"),
            ("g-oss2", ["failover"], 0, 0, "10.0.0.13", "g-oss1"),
        )

    def test_a_node_without_partner_is_refused(self) -> None:
        with pytest.raises(SystemExit):
            cluster_failover._Pair(self._c(), "g-mds1")

    def test_the_partner_name_points_at_the_primary(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            cluster_failover._Pair(self._c(), "g-oss2")
        assert "failover g g-oss1" in capsys.readouterr().err


def test_active_reads_host_and_mount_state() -> None:
    pair = object.__new__(cluster_failover._Pair)
    pair.facets = ["ost1", "ost2"]
    out = "ost1 g-oss2 mounted\nost2 g-oss1 unreachable\nnoise\n"
    with patch.object(
        cluster_failover._Pair,
        "facets_cmd",
        return_value=cluster_failover.subprocess.CompletedProcess(
            "", 0, out, ""
        ),
    ):
        assert pair.active() == {
            "ost1": ("g-oss2", "mounted"),
            "ost2": ("g-oss1", "unreachable"),
        }


def test_freeze_is_refused_on_macos(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse

    args = argparse.Namespace(
        name="g", node="g-oss1", how="freeze", hold=False, timeout=60
    )
    with (
        patch.object(cluster_failover.sys, "platform", "darwin"),
        pytest.raises(SystemExit),
    ):
        cluster_failover.cmd_cluster_failover(args)
    assert "needs a Linux host" in capsys.readouterr().err


def _pair_with_primary() -> Any:
    pair = object.__new__(cluster_failover._Pair)
    pair.primary = cluster_failover.VMInfo(name="g-oss1", ip="10.0.0.11")
    pair.facets = ["ost1"]
    return pair


def test_freeze_is_refused_for_windows_tcg(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse

    args = argparse.Namespace(name="g", node="g-oss1", how="freeze")
    pair = _pair_with_primary()
    pair.primary.backend = "whpx"
    pair.primary.arch = "aarch64"
    pair.client = pair.partner = pair.primary
    with (
        patch.object(cluster_failover.sys, "platform", "linux"),
        patch.object(
            cluster_failover.ClusterInfo, "load", return_value=_cluster()
        ),
        patch.object(cluster_failover, "_require"),
        patch.object(cluster_failover, "_Pair", return_value=pair),
        pytest.raises(SystemExit),
    ):
        cluster_failover.cmd_cluster_failover(args)
    assert "needs WHPX acceleration" in capsys.readouterr().err


def test_a_kill_that_cannot_signal_stops_before_the_move() -> None:
    with (
        patch.object(cluster_failover, "_signal_qemu", return_value=False),
        pytest.raises(SystemExit),
    ):
        cluster_failover._fault(_pair_with_primary(), "kill", 60)


def test_a_failed_sigstop_gives_the_link_back() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    with (
        patch.object(
            cluster_failover,
            "_qmp",
            side_effect=lambda vm, c, **a: calls.append((c, a)),
        ),
        patch.object(cluster_failover, "_signal_qemu", return_value=False),
        pytest.raises(SystemExit),
    ):
        cluster_failover._fault(_pair_with_primary(), "freeze", 60)
    assert [a["up"] for _, a in calls] == [False, True]


@pytest.mark.parametrize("stop_fails", [False, True])
def test_whpx_freeze_restores_the_link_only_if_stop_fails(
    stop_fails: bool,
) -> None:
    pair = _pair_with_primary()
    pair.primary.backend = "whpx"
    calls: list[tuple[str, dict[str, Any]]] = []

    def qmp(vm: Any, cmd: str, **args: Any) -> None:
        calls.append((cmd, args))
        if stop_fails and cmd == "x-stop-keep-clock-running":
            raise RuntimeError("stop refused")

    with (
        patch.object(cluster_failover, "_qmp", side_effect=qmp),
        patch.object(whpx_failover, "_qmp", side_effect=qmp),
    ):
        if stop_fails:
            with pytest.raises(SystemExit):
                cluster_failover._fault(pair, "freeze", 60)
        else:
            cluster_failover._fault(pair, "freeze", 60)

    assert calls[:2] == [
        ("set_link", {"name": "net0", "up": False}),
        ("x-stop-keep-clock-running", {"timeout": 60}),
    ]
    expected = [("cont", {}), ("set_link", {"name": "net0", "up": True})]
    assert calls[2:] == (expected if stop_fails else [])


def test_whpx_failback_resets_a_held_guest_without_a_new_allocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vm = _pair_with_primary().primary
    vm.backend = "whpx"
    states = iter(("paused", "paused", "prelaunch"))
    calls = []

    def qmp(_vm: object, command: str, **kwargs: Any) -> dict[str, str]:
        calls.append(command)
        if command == "query-status":
            return {"status": next(states)}
        return {}

    def unexpected(*_args: object, **_kwargs: object) -> None:
        pytest.fail("reset should not require a new QEMU process")

    monkeypatch.setattr(cluster_failover, "is_running", lambda _: True)
    monkeypatch.setattr(whpx_failover, "_qmp", qmp)
    monkeypatch.setattr(whpx_failover, "kill_qemu", unexpected)
    monkeypatch.setattr(cluster_failover.subprocess, "run", unexpected)
    monkeypatch.setattr(whpx_failover.time, "sleep", lambda _: None)
    monkeypatch.setattr(
        cluster_failover, "_wait_ssh", lambda *_: calls.append("ssh")
    )
    cluster_failover._unfault(vm, 60)

    assert calls == [
        "query-status",
        "system_reset",
        "query-status",
        "query-status",
        "cont",
        "set_link",
        "ssh",
    ]


@pytest.mark.parametrize(
    "failing_command", ["query-status", "system_reset", "cont"]
)
def test_whpx_failback_waits_for_admission_when_reset_fails(
    monkeypatch: pytest.MonkeyPatch,
    failing_command: str,
) -> None:
    vm = _pair_with_primary().primary
    vm.backend = "whpx"
    calls = []

    def qmp(_vm: object, command: str, **_kwargs: Any) -> dict[str, str]:
        if command == failing_command:
            raise TimeoutError(f"{command} timed out")
        assert command == "query-status"
        return {
            "status": "prelaunch" if failing_command == "cont" else "paused"
        }

    def start(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess:
        calls.append(argv[-4:])
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(cluster_failover, "is_running", lambda _: True)
    monkeypatch.setattr(whpx_failover, "_qmp", qmp)
    monkeypatch.setattr(
        whpx_failover, "kill_qemu", lambda _: calls.append("kill")
    )
    monkeypatch.setattr(cluster_failover.subprocess, "run", start)
    monkeypatch.setattr(
        cluster_failover, "_wait_ssh", lambda *_: calls.append("ssh")
    )
    cluster_failover._unfault(vm, 60, frozen=True)

    assert calls == ["kill", ["start", vm.name, "--wait", "60"], "ssh"]


def test_whpx_failback_continues_a_completed_reset_on_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vm = _pair_with_primary().primary
    vm.backend = "whpx"
    commands = Mock(side_effect=[{"status": "prelaunch"}, {}, {}])
    monkeypatch.setattr(cluster_failover, "is_running", lambda _: True)
    monkeypatch.setattr(whpx_failover, "_qmp", commands)
    monkeypatch.setattr(cluster_failover, "_wait_ssh", Mock())
    cluster_failover._unfault(vm, 60)

    assert commands.call_args_list == [
        call(vm, "query-status"),
        call(vm, "cont"),
        call(vm, "set_link", name="net0", up=True),
    ]


@pytest.mark.parametrize(
    ("arch", "message"),
    [
        ("aarch64", "needs WHPX acceleration"),
        ("x86_64", "needs the first client on a node"),
    ],
)
def test_whpx_freeze_checks_requirements_before_faulting(
    arch: str, message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse

    pair = _pair_with_primary()
    pair.primary.backend = "whpx"
    pair.primary.arch = arch
    pair.client = pair.primary
    args = argparse.Namespace(name="g", node="g-oss1", how="freeze")
    with (
        patch.object(cluster_failover.sys, "platform", "linux"),
        patch.object(ClusterInfo, "load"),
        patch.object(cluster_failover, "_require"),
        patch.object(cluster_failover, "_Pair", return_value=pair),
        patch.object(cluster_failover, "_fault") as fault,
        pytest.raises(SystemExit),
    ):
        cluster_failover.cmd_cluster_failover(args)
    fault.assert_not_called()
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("split", "text"),
    [([], "refused by MMP"), (["ost1"], "SPLIT BRAIN: ost1")],
)
def test_split_brain_report(
    capsys: pytest.CaptureFixture[str], split: list[str], text: str
) -> None:
    cluster_failover._report(
        {
            "action": "failover",
            "from": "g-oss1",
            "to": "g-oss2",
            "facets": ["ost1"],
            "rc": 1 if split else 0,
            "mount_secs": 12.0,
            "split_brain": split,
            "output": "",
        },
        use_json=False,
    )
    assert text in capsys.readouterr().out


class TestMovedFacets:
    def _c(self) -> ClusterInfo:
        return _cluster(
            ("g-mds1", ["mgs", "mds"], 1, 0, "10.0.0.10"),
            ("g-oss1", ["oss"], 0, 2, "10.0.0.11"),
            ("g-c", ["client"], 0, 0, "10.0.0.12"),
            ("g-oss2", ["failover"], 0, 0, "10.0.0.13", "g-oss1"),
        )

    def _moved(self, active: dict[str, tuple[str, str]]) -> Any:
        with (
            patch.object(cluster_failover.VMInfo, "load"),
            patch.object(cluster_failover, "lustre_libdir", return_value="/l"),
            patch(
                "ltvm_pkg.vm_commands._os_family_for_vm", return_value="rhel"
            ),
            patch.object(cluster_failover._Pair, "active", return_value=active),
        ):
            return cluster_failover.moved_facets(self._c())

    def test_a_mounted_or_silent_partner_counts(self) -> None:
        assert self._moved(
            {
                "ost1": ("g-oss2", "mounted"),
                "ost2": ("g-oss2", "unreachable"),
            }
        ) == {"g-oss1": ["ost1", "ost2"]}

    def test_a_stale_record_does_not_count(self) -> None:
        assert (
            self._moved(
                {"ost1": ("g-oss2", "unmounted"), "ost2": ("g-oss1", "mounted")}
            )
            == {}
        )

    def test_no_partner_needs_no_probe(self) -> None:
        c = _cluster(("g-mds1", ["mgs", "mds"], 1, 0, "10.0.0.10"))
        with patch.object(cluster_failover._Pair, "active") as active:
            assert cluster_failover.moved_facets(c) == {}
        active.assert_not_called()

    def test_the_refusal_names_the_failback(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with (
            patch.object(
                cluster_failover,
                "moved_facets",
                return_value={"g-oss1": ["ost1"]},
            ),
            pytest.raises(SystemExit),
        ):
            cluster_failover.require_no_moved_facets(self._c(), "start a suite")
        assert "ltvm cluster failback g g-oss1" in capsys.readouterr().err


class TestFailbackFailure:
    """A failback whose mount fails names the way on (fb-46a5ae8c6b1c)."""

    def _run(self, after: dict[str, tuple[str, str]], capsys: Any) -> str:
        import argparse

        pair = object.__new__(cluster_failover._Pair)
        pair.primary = cluster_failover.VMInfo(name="g-mds1", ip="10.0.0.10")
        pair.partner = cluster_failover.VMInfo(name="g-mds2", ip="10.0.0.13")
        pair.client = cluster_failover.VMInfo(name="g-c", ip="10.0.0.12")
        pair.facets = ["mds1", "mds2"]
        before = {f: ("g-mds2", "mounted") for f in pair.facets}
        ok = cluster_failover.subprocess.CompletedProcess("", 0, "", "")
        failed = cluster_failover.subprocess.CompletedProcess(
            "", 1, "mount of mds1 failed; it is mounted nowhere\n", ""
        )

        def facets_cmd(action: str, facets: list[str], timeout: int) -> Any:
            return failed if action == "move" else ok

        args = argparse.Namespace(name="g", node="g-mds1", timeout=60)
        with (
            patch.object(cluster_failover.ClusterInfo, "load"),
            patch.object(cluster_failover, "_require"),
            patch.object(cluster_failover, "_Pair", return_value=pair),
            patch.object(cluster_failover, "is_running", return_value=True),
            patch.object(cluster_failover, "_unfault"),
            patch.object(pair, "active", side_effect=[before, after]),
            patch.object(pair, "facets_cmd", side_effect=facets_cmd),
            pytest.raises(SystemExit),
        ):
            cluster_failover.cmd_cluster_failback(args)
        err: str = capsys.readouterr().err
        return err

    def test_mounted_nowhere_names_the_retry_and_llmount(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        after = {f: ("g-mds1", "unmounted") for f in ("mds1", "mds2")}
        err = self._run(after, capsys)
        assert "mds1, mds2 mounted nowhere" in err
        assert "ltvm cluster failback" in err
        assert "ltvm cluster llmount" in err

    def test_targets_left_on_the_partner_get_no_hint(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        after = {f: ("g-mds2", "mounted") for f in ("mds1", "mds2")}
        assert "mounted nowhere" not in self._run(after, capsys)


class TestFailbackJson:
    """`cluster failback --json` prints JSON, whatever comes of it."""

    def _run(self, running: bool = True) -> int:
        import argparse

        from ltvm_pkg.cli import cluster

        pair = object.__new__(cluster_failover._Pair)
        pair.primary = cluster_failover.VMInfo(name="g-mds1", ip="10.0.0.10")
        pair.partner = cluster_failover.VMInfo(name="g-mds2", ip="10.0.0.13")
        pair.client = cluster_failover.VMInfo(name="g-c", ip="10.0.0.12")
        pair.facets = ["mds1"]
        args = argparse.Namespace(
            name="g", node="g-mds1", timeout=60, json=True
        )
        info = argparse.Namespace(name="g")
        with (
            patch.object(
                cluster_failover.ClusterInfo, "load", return_value=info
            ),
            patch.object(cluster_failover, "_require"),
            patch.object(cluster_failover, "_Pair", return_value=pair),
            patch.object(cluster_failover, "is_running", return_value=running),
            patch.object(cluster_failover, "_unfault"),
            patch.object(
                pair, "active", return_value={"mds1": ("g-mds1", "mounted")}
            ),
        ):
            return cluster.cmd_cluster_failback(args)

    def test_nothing_to_move(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert self._run() == 0
        assert json.loads(capsys.readouterr().out) == {
            "cluster": "g",
            "action": "failback",
            "from": "g-mds2",
            "to": "g-mds1",
            "facets": [],
            "rc": 0,
            "mount_secs": 0.0,
            "output": "every target of g-mds1 is mounted on it",
        }

    def test_error(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert self._run(running=False) == 1
        out, err = capsys.readouterr()
        assert out == ""
        assert json.loads(err) == {"error": "g-mds2 is not running"}


def test_failback_gives_a_powered_off_primary_its_power(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A suite that ended between POWER_DOWN and POWER_UP leaves it off."""
    vm = _pair_with_primary().primary
    on = Mock()
    monkeypatch.setattr(cluster_failover, "is_running", lambda _: True)
    monkeypatch.setattr(cluster_failover, "_resume", Mock())
    monkeypatch.setattr(cluster_failover, "_wait_ssh", Mock())
    monkeypatch.setattr(cluster_failover.vm_power, "is_off", lambda _: True)
    monkeypatch.setattr(cluster_failover.vm_power, "on", on)
    cluster_failover._unfault(vm, 60)
    on.assert_called_once_with(vm)

    on.side_effect = cluster_failover.vm_power.PowerError("no answer")
    with pytest.raises(SystemExit):
        cluster_failover._unfault(vm, 60)
