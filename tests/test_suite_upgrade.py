"""suite upgrade: chains of steps over one cluster.  ltvm and the guests
are not touched."""

from __future__ import annotations

import errno
import json
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import suite_shape as ss
from ltvm_pkg import suite_upgrade as su


def _shape(spec: str = su.DEFAULT_SHAPE) -> dict[str, Any]:
    return ss.parse(spec, {})


def _steps(chain: str, spec: str = su.DEFAULT_SHAPE) -> list[su.Step]:
    return su.parse_chain(chain, su.node_groups("u", _shape(spec)))


class TestParseChain:
    def test_clean(self) -> None:
        every = ["u-mds1", "u-oss1", "u-c1", "u-c2"]
        assert [(s.name, s.nodes, s.build) for s in _steps("clean")] == [
            ("clean-upgrade-init", every, "old"),
            ("clean-upgrade", every, "new"),
            ("clean-downgrade", every, "old"),
        ]

    def test_rolling_goes_back_in_the_opposite_order(self) -> None:
        got = [(s.name, s.nodes, s.build) for s in _steps("rolling")]
        assert got[0][0] == "rolling-upgrade-init"
        assert got[1:] == [
            ("rolling-upgrade-oss", ["u-oss1"], "new"),
            ("rolling-upgrade-mds", ["u-mds1"], "new"),
            ("rolling-upgrade-client1", ["u-c1"], "new"),
            ("rolling-upgrade-client2", ["u-c2"], "new"),
            ("rolling-downgrade-client2", ["u-c2"], "old"),
            ("rolling-downgrade-client1", ["u-c1"], "old"),
            ("rolling-downgrade-mds", ["u-mds1"], "old"),
            ("rolling-downgrade-oss", ["u-oss1"], "old"),
        ]

    def test_steps_spelled_out(self) -> None:
        got = _steps("all=old,mds+oss=new,client2=new")
        assert [(s.nodes, s.build) for s in got[1:]] == [
            (["u-mds1", "u-oss1"], "new"),
            (["u-c2"], "new"),
        ]

    def test_a_failover_partner_moves_with_its_primary(self) -> None:
        got = _steps("all=old,oss=new", "cluster:failover=mds+oss")
        assert got[1].nodes == ["u-oss1", "u-oss1f"]
        assert "u-mds1f" in got[0].nodes

    @pytest.mark.parametrize(
        "chain", ["sideways", "oss=old,all=new", "all=old,ost=new", "all=2.15"]
    )
    def test_refused(self, chain: str) -> None:
        with pytest.raises(su.ChainError):
            _steps(chain)

    def test_rolling_needs_the_servers_apart(self) -> None:
        with pytest.raises(su.ChainError, match="apart"):
            _steps("rolling", "cluster:servers=combined")


def test_parse_suite() -> None:
    assert su.parse_suite("sanity") == ("sanity", "")
    assert su.parse_suite("sanity=0a, 1 17") == ("sanity", "0a 1 17")
    with pytest.raises(su.ChainError):
        su.parse_suite("=0a")


def test_same_version() -> None:
    assert su.same_version("2.17.90_1_gabc", "2.17.90-1-gabc")
    assert not su.same_version("2.15.8", "2.17.90")


class Rig:
    """A Chain whose ltvm runs and guest commands are recorded."""

    def __init__(self, out: Path, chain: str, **kw: Any) -> None:
        new_target = kw.pop("new_target", "rocky8")
        self.builds = {
            "old": su.Build("/old", "2.15.8", "rocky8", "4.18", "x86_64"),
            "new": su.Build("/new", "2.17.90", new_target, "k-new", "x86_64"),
        }
        if new_target == "rocky8":
            self.builds["new"].kernel = "4.18"
        self.ran: list[list[str]] = []
        self.fail: dict[str, int] = {}
        self.suite: dict[str, Any] = {
            "status": {"state": "done"},
            "counts": {"PASS": 3},
        }
        shape = _shape(kw.pop("spec", su.DEFAULT_SHAPE))
        if kw.pop("zfs", False):
            ss.set_zfs(shape)
        self.chain = su.Chain(
            "u",
            su.parse_chain(chain, su.node_groups("u", shape)),
            self.builds,
            shape,
            kw.pop("suites", []),
            out,
            say=lambda _: None,
            fork=kw.pop("fork", True),
        )
        self.chain.ops.owned = lambda *a: True  # type: ignore[method-assign]
        self.chain.ops._ltvm = self._ltvm  # type: ignore[method-assign]
        self.chain.is_built = lambda build: False  # type: ignore[method-assign]
        self.chain.check_files = lambda step: None  # type: ignore[method-assign]
        self.chain.check_versions = lambda step: None  # type: ignore[method-assign]

    def _ltvm(
        self,
        name: str,
        args: list[str],
        timeout: float,
        env: Any = None,
        out: list[str] | None = None,
    ) -> bool:
        self.ran.append(args)
        if out is not None:
            out.append(json.dumps(self.suite))
        what = " ".join(args[:2])
        if what not in self.fail:
            return True
        self.fail[what] -= 1
        if self.fail[what] >= 0:
            return True
        log = self.chain.out / "vms" / f"{name}.log"
        log.parent.mkdir(exist_ok=True)
        with open(log, "a") as f:
            f.write("noise\nerror: it broke\n(rc=1)\n")
        return False

    def did(self, what: str) -> list[list[str]]:
        return [a for a in self.ran if " ".join(a[:2]) == what]

    def status(self) -> list[tuple[str, str]]:
        return [(s.name, s.status) for s in self.chain.steps]


class TestRun:
    def test_independent_boot(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, "clean", fork=False)
        assert rig.chain.run()
        assert "--no-fork" in rig.did("cluster create")[0]

    def test_a_full_disk_costs_the_report_alone(
        self, tmp_path: Path, no_room: set[str]
    ) -> None:
        rig = Rig(tmp_path, "clean")
        said: list[str] = []
        rig.chain.say = said.append
        no_room.add(su.STATE)
        assert not rig.chain.run()
        assert {s for _, s in rig.status()} == {su.PASSED}
        path = tmp_path / su.STATE
        assert said[-1] == f"cannot write {path}: No space left on device"
        assert not list(tmp_path.glob(".*"))

    def test_no_room_for_what_a_step_wrote_ends_the_chain(
        self, tmp_path: Path
    ) -> None:
        rig = Rig(tmp_path, "clean")

        def full(step: su.Step) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        rig.chain.check_files = full  # type: ignore[method-assign]
        assert not rig.chain.run()
        first, *rest = rig.chain.steps
        assert "No space left on device" in first.reason
        assert all(
            s.reason == f"{first.name} failed: " + first.reason for s in rest
        )

    def test_only_the_first_step_formats(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, "clean")
        assert rig.chain.run()
        mounts = rig.did("cluster llmount")
        assert ["--no-format" in m for m in mounts] == [False, True, True]
        assert len(rig.did("cluster create")) == 1
        assert "--no-fork" not in rig.did("cluster create")[0]
        assert not rig.did("vm reimage")
        deploys = rig.did("cluster deploy")
        assert [d[d.index("--lustre-tree") + 1] for d in deploys] == [
            "/old",
            "/new",
            "/old",
        ]
        # Both trees are built before there is a VM.
        assert [" ".join(a[:2]) for a in rig.ran[:3]] == [
            "build lustre",
            "build lustre",
            "cluster create",
        ]

    @pytest.fixture(autouse=True)
    def _guests(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.hostid = "AQIDBA==\n"
        self.wrote: list[tuple[str, str]] = []

        def ssh(node: str, cmd: str, stdin: str = "", **kw: Any) -> Any:
            if "base64 -d" in cmd:
                self.wrote.append((node, stdin))
            return type("R", (), {"returncode": 0, "stdout": self.hostid})

        monkeypatch.setattr(su, "_ssh", ssh)

    def test_a_new_root_disk_gets_the_hostid_back(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, "all=old,oss=new", new_target="rocky9")
        assert rig.chain.run()
        assert self.wrote == [("u-oss1", self.hostid)]

    def test_no_hostid_is_none_to_keep(self, tmp_path: Path) -> None:
        self.hostid = ""
        rig = Rig(tmp_path, "all=old,oss=new", new_target="rocky9")
        assert rig.chain.run()
        assert not self.wrote

    def test_a_step_deploys_to_its_nodes(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, "rolling", new_target="rocky9", zfs=True)
        assert rig.chain.run()
        first, oss, *_ = rig.did("cluster deploy")
        assert "--zfs" in first and "--zfs" not in oss
        assert [oss[i + 1] for i, a in enumerate(oss) if a == "--node"] == [
            "u-oss1"
        ]
        moved = [
            (a[2], a[a.index("--target") + 1]) for a in rig.did("vm reimage")
        ]
        up = ["u-oss1", "u-mds1", "u-c1", "u-c2"]
        assert moved == [(n, "rocky9") for n in up] + [
            (n, "rocky8") for n in reversed(up)
        ]

    def test_a_failed_mount_ends_the_chain(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, "clean")
        rig.fail["cluster llmount"] = 1
        assert not rig.chain.run()
        assert rig.status() == [
            ("clean-upgrade-init", "passed"),
            ("clean-upgrade", "failed"),
            ("clean-downgrade", "not run"),
        ]
        why = rig.chain.steps[1].reason
        assert "ltvm cluster llmount: error: it broke" in why
        assert rig.chain.steps[2].reason == f"clean-upgrade failed: {why}"
        saved = json.loads((tmp_path / su.STATE).read_text())
        assert [s["status"] for s in saved["steps"]] == [
            "passed",
            "failed",
            "not run",
        ]

    def test_a_tree_that_does_not_build_makes_no_vm(
        self, tmp_path: Path
    ) -> None:
        rig = Rig(tmp_path, "clean")
        rig.fail["build lustre"] = 1
        assert not rig.chain.run()
        assert {s for _, s in rig.status()} == {"not run"}
        assert not rig.did("cluster create")

    def test_a_failed_subtest_does_not(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, "clean", suites=[("sanity", "0a 1")])
        rig.fail["suite run"] = 1
        rig.suite["failures"] = [
            {"name": "test_1", "status": "FAIL", "error": "no"}
        ]
        assert not rig.chain.run()
        assert [s for _, s in rig.status()] == ["passed", "failed", "failed"]
        assert rig.chain.steps[1].reason == "sanity: test_1"
        argv = rig.did("suite run")[0]
        assert "--no-reformat" in argv
        assert argv[argv.index("--only") + 1] == "0a 1"

    def test_a_suite_that_ran_nothing_fails(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, "all=old", suites=[("sanity", "999")])
        rig.suite["counts"] = {"SKIP": 1}
        assert not rig.chain.run()
        assert rig.chain.steps[0].reason == "sanity: no subtest passed"

    def test_a_suite_still_running_ends_the_chain(self, tmp_path: Path) -> None:
        rig = Rig(tmp_path, "clean", suites=[("sanity", "")])
        rig.fail["suite run"] = 0
        rig.suite = {}
        rig.chain.run()
        assert [s for _, s in rig.status()] == ["failed", "not run", "not run"]

    def test_so_does_one_whose_wait_was_cut_short(self, tmp_path: Path) -> None:
        """It has a result, but goes on in the guest."""
        rig = Rig(tmp_path, "clean", suites=[("sanity", "")])
        rig.fail["suite run"] = 0
        rig.suite["status"] = {"state": "timeout"}
        rig.suite["cut_short"] = "sanity test 1 has run for 30m"
        rig.chain.run()
        assert [s for _, s in rig.status()] == ["failed", "not run", "not run"]


class TestChecks:
    @pytest.fixture
    def rig(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
        rig = Rig(tmp_path, "clean")
        del rig.chain.check_files
        del rig.chain.check_versions

        class Cluster:
            def client_nodes(self) -> list[Any]:
                return [type("N", (), {"name": n}) for n in ("u-c1", "u-c2")]

        monkeypatch.setattr(su.ClusterInfo, "load", lambda name: Cluster())
        return rig

    def test_each_client_reads_every_earlier_set(self, rig: Any) -> None:
        calls = []

        def script(
            node: str, action: str, name: str, record: str = ""
        ) -> tuple[bool, str, str]:
            calls.append((node, action, name, record))
            return (node, action) != ("u-c2", "verify"), f"of {name}", ""

        rig.chain.files_script = script
        one, two, _ = rig.chain.steps
        rig.chain.check_files(one)
        assert [c[1] for c in calls] == ["create", "create"]
        two.status = "passed"
        rig.chain.check_files(two)
        verified = [c for c in calls if c[1] == "verify"]
        a, b = "clean-upgrade-init.u-c1", "clean-upgrade-init.u-c2"
        assert verified == [
            ("u-c1", "verify", a, f"of {a}"),
            ("u-c1", "verify", b, f"of {b}"),
            ("u-c2", "verify", a, f"of {a}"),
            ("u-c2", "verify", b, f"of {b}"),
        ]
        assert two.status == "failed"
        assert f"files differ: {a} on u-c2, {b} on u-c2 (" in two.reason
        assert len(rig.chain.records) == 4

    def test_a_node_on_the_wrong_lustre_is_an_error(
        self, rig: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class R:
            returncode = 0
            stdout = "2.15.8\n"

        monkeypatch.setattr(su, "_ssh", lambda *a, **k: R())
        step = rig.chain.steps[1]
        rig.chain.on = {"u-c1": "old", "u-c2": "new"}
        with pytest.raises(su.StepFailed, match="u-c2 runs Lustre 2.15.8"):
            rig.chain.check_versions(step)
        assert step.versions == {"u-c1": "2.15.8", "u-c2": "2.15.8"}


class TestCommand:
    def _run(self, tmp_path: Path, *extra: str) -> Any:
        from tests.test_parser_coverage import ltvm

        for name, version in (("old", "2.15.8"), ("new", "2.17.90")):
            (tmp_path / name / "lustre").mkdir(parents=True, exist_ok=True)
            (tmp_path / name / "LUSTRE-VERSION-FILE").write_text(
                f"LUSTRE_VERSION = {version}\n"
            )
        args = ltvm.build_parser().parse_args(
            ["suite", "upgrade", *extra, "--old", str(tmp_path / "old")]
            + ["--new", str(tmp_path / "new"), "--dir", str(tmp_path / "out")]
        )
        return su.command(args)

    @pytest.fixture(autouse=True)
    def _chain(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.made: list[su.Chain] = []
        self.destroyed: list[str] = []

        def artifacts(target: str, arch: str, kernel: str | None) -> Any:
            path = Path(f"/a/{kernel or 'default-' + target}/vmlinuz")
            return type("A", (), {"kernel": path})

        def run(chain: su.Chain) -> bool:
            self.made.append(chain)
            return True

        monkeypatch.setattr(su, "resolve_os_artifacts", artifacts)
        monkeypatch.setattr(su.Chain, "run", run)
        monkeypatch.setattr(su.Ops, "exists", lambda *a: False)
        monkeypatch.setattr(su.Ops, "owned", lambda *a: True)
        monkeypatch.setattr(
            su.Ops,
            "destroy",
            lambda ops, name, shape: self.destroyed.append(name) is None,
        )

    def test_defaults(self, tmp_path: Path) -> None:
        assert self._run(tmp_path, "rolling", "--old-target", "rocky8") == 0
        chain = self.made[0]
        assert chain.suites == [("sanity", "")]
        assert chain.builds["old"].os == chain.builds["new"].os
        assert chain.builds["new"].version == "2.17.90"
        assert self.destroyed == ["ltvmu"]

    def test_the_same_target_keeps_the_kernel(self, tmp_path: Path) -> None:
        self._run(tmp_path, "clean", "--old-kernel", "5.14-rhel9.4", "--keep")
        assert self.made[0].builds["new"].kernel == "5.14-rhel9.4"
        assert self.made[0].suites == []
        assert not self.destroyed

    def test_another_target_takes_its_own_kernel(self, tmp_path: Path) -> None:
        self._run(
            tmp_path,
            "clean",
            *("--old-kernel", "4.18-rhel8.10", "--new-target", "rocky10"),
        )
        assert self.made[0].builds["new"].kernel == "default-rocky10"

    def test_refused_before_anything_is_made(self, tmp_path: Path) -> None:
        for extra in (
            ["sideways"],
            ["clean", "--shape", "single"],
            ["clean", "--shape", "cluster:ssk=1"],
            ["clean", "--shape", "cluster:server_target=rocky9"],
            ["clean", "--shape", "cluster:run_from=mds1"],
        ):
            with pytest.raises(SystemExit):
                self._run(tmp_path, *extra)
        assert not self.made and not (tmp_path / "out").exists()


def test_the_record_leaves_out_what_clients_present_differently() -> None:
    """2.15 and 2.17 clients return the same layout with 0 and -1 in the
    layout generation of each lov_mds_md."""
    import re
    import subprocess

    text = su.FILES_SCRIPT.read_text()
    sed = re.search(r"sed -E '([^']+)'", text)
    assert sed
    plain = "0xd00bd10b01000000f803000000000000010400000200000000001000"
    inner = plain[2:].replace("d10b", "d30b")
    lines = [
        f"{plain}0100{gen}9500" + f"00aa{inner}0200{gen}77"
        for gen in ("0000", "ffff")
    ]
    out = subprocess.run(
        ["sed", "-E", sed[1]],
        input="\n".join([*lines, lines[0].replace("0100", "0200", 1)]),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert out[0] == out[1]
    assert out[2] != out[0]


def test_a_shape_with_the_carried_settings_is_taken() -> None:
    spec = "cluster:mds=2,mdts=2,mgs=separate,failover=oss,mem=2048,nics=2"
    assert su.parse_shape(spec, True)["zfs"]
    assert su.parse_shape("cluster:servers=combined,clients=1", False)


@pytest.mark.parametrize(
    "said,why",
    [
        ('{"run": "r1"}\n{\n  "error": "no such suite"\n}\n', "no such suite"),
        ("error: VM 'n1' not found\n", "VM 'n1' not found"),
    ],
)
def test_the_error_of_a_command_with_and_without_json(
    said: str, why: str, tmp_path: Path
) -> None:
    log = tmp_path / "n1.log"
    log.write_text("of the command before\n" + said)
    got = su.Chain._why(log, len("of the command before\n"))
    assert got == f"error: {why} (see {log})"
