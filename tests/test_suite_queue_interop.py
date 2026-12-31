"""suite queue --server-tree: interop runs, servers on one Lustre tree
and clients on another, cut into jobs over small clusters like any
other queue.  ltvm and the guest are not touched."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import deploy, queue_command, queue_ops, queue_plan, queue_summary
from ltvm_pkg import lustre_version as lv
from ltvm_pkg import suite_shape as ss
from tests.test_suite_plan import _script


@pytest.fixture(autouse=True)
def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))


def _lustre(path: Path, version: str, scripts: dict[str, str]) -> Path:
    tests = path / "lustre" / "tests"
    tests.mkdir(parents=True)
    for name, text in scripts.items():
        (tests / name).write_text(text)
    (path / lv.VERSION_FILE).write_text(f"LUSTRE_VERSION = {version}\n")
    return path


@pytest.fixture
def trees(tmp_path: Path) -> tuple[Path, Path]:
    """(client, server): the client's sanity has subtests 1-4, the
    server's 1-9, so a listing from the server's would show."""
    client = _lustre(
        tmp_path / "client",
        "2.15.8_22_g27828ab",
        {"sanity.sh": _script(["1", "2", "3", "4"])},
    )
    server = _lustre(
        tmp_path / "server",
        "2.17.60_181_ge5c461d",
        {"sanity.sh": _script([str(i) for i in range(1, 10)])},
    )
    return client, server


def _ltvm() -> Any:
    from tests.test_parser_coverage import ltvm

    return ltvm


def _args(client: Path, *extra: str) -> Any:
    return (
        _ltvm()
        .build_parser()
        .parse_args(
            ["suite", "queue", "--lustre-tree", str(client), "--no-ci", *extra]
        )
    )


def _dry(
    capsys: pytest.CaptureFixture[str], client: Path, *extra: str
) -> dict[str, Any]:
    args = _args(client, "--dry-run", "--json", *extra)
    assert queue_command.cmd_suite_queue(args) == 0
    out: dict[str, Any] = json.loads(capsys.readouterr().out)
    return out


class TestVersions:
    def test_release_of(self) -> None:
        assert lv.release_of("2.17.60_181_ge5c461d") == "2.17.60"
        assert lv.release_of("2.15.8") == "2.15.8"
        assert lv.release_of("v2_15_8") == "2.15.8"
        assert lv.release_of(None) is None
        assert lv.release_of("master") is None

    def test_tree_version_writes_nothing(self, tmp_path: Path) -> None:
        tree = _lustre(tmp_path / "t", "2.16.1", {})
        before = sorted(p.name for p in tree.iterdir())
        assert lv.tree_version(tree) == "2.16.1"
        assert sorted(p.name for p in tree.iterdir()) == before
        assert lv.tree_version(tmp_path / "none") is None


class TestPlan:
    def test_dry_run_plans_on_the_interop_cluster(
        self,
        trees: tuple[Path, Path],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        client, server = trees
        got = _dry(
            capsys,
            client,
            "sanity",
            "--server-tree",
            str(server),
            "--server-target",
            "rocky9",
            "--target",
            "rocky8",
            "--max-vms",
            "6",
        )
        cfg = got["config"]
        io = cfg["interop"]
        assert io["server_tree"] == str(server)
        assert io["server_target"] == "rocky9"
        assert io["server_version"] == "2.17.60_181_ge5c461d"
        assert io["client_version"] == "2.15.8_22_g27828ab"
        assert io["label"] == "s2.17.60-c2.15.8"
        assert cfg["default_shape"] == ss.INTEROP
        # Clusters take the machines --max-vms would have had.
        assert cfg["max_clusters"] == 6
        shape = cfg["shapes"][ss.INTEROP]
        assert ss.node_specs("x", shape) == [
            "mgs+mds+oss:x-srv:2:4",
            "client:x-c1",
        ]
        # Every cluster shape carries the pair, so its timings are its own.
        assert cfg["shapes"]["cluster"]["interop"] == io["label"]
        assert ss.tag(shape) == (
            "cluster:clients=1,servers=combined,interop=s2.17.60-c2.15.8"
        )
        # The subtests are the client tree's: its scripts run the suite.
        jobs = got["jobs"]
        assert {j["shape"] for j in jobs} == {ss.INTEROP}
        assert {j["kind"] for j in jobs} == {"cluster"}
        assert sorted(t for j in jobs for t in j["tests"]) == [
            "1",
            "2",
            "3",
            "4",
        ]

    def test_text_plan_names_both_sides(
        self,
        trees: tuple[Path, Path],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        client, server = trees
        args = _args(
            client, "sanity", "--dry-run", "--server-tree", str(server)
        )
        assert queue_command.cmd_suite_queue(args) == 0
        out = capsys.readouterr().out
        assert f"servers 2.17.60_181_ge5c461d from {server}" in out
        assert f"clients 2.15.8_22_g27828ab from {client}" in out
        assert "interop s2.17.60-c2.15.8" in out

    def test_a_single_vm_shape_is_refused(
        self,
        trees: tuple[Path, Path],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        client, server = trees
        args = _args(
            client, "sanity@single", "--dry-run", "--server-tree", str(server)
        )
        with pytest.raises(SystemExit):
            queue_command.cmd_suite_queue(args)
        assert "single VM" in capsys.readouterr().err
        args = _args(
            client,
            "sanity",
            "--dry-run",
            "--server-tree",
            str(server),
            "--default-shape",
            "single",
        )
        with pytest.raises(SystemExit):
            queue_command.cmd_suite_queue(args)

    def test_server_options_want_a_server_tree(
        self, trees: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
    ) -> None:
        client, _ = trees
        for extra in (["--server-target", "rocky9"], ["--server-kernel", "k"]):
            with pytest.raises(SystemExit):
                queue_command.cmd_suite_queue(
                    _args(client, "sanity", "--dry-run", *extra)
                )
            assert "--server-tree" in capsys.readouterr().err
        with pytest.raises(SystemExit):
            queue_command.cmd_suite_queue(
                _args(
                    client, "sanity", "--dry-run", "--server-tree", str(client)
                )
            )
        assert "two trees" in capsys.readouterr().err

    def test_a_splits_single_list_runs_on_the_interop_cluster(
        self,
        trees: tuple[Path, Path],
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        client, server = trees
        split = tmp_path / "split.json"
        split.write_text(
            json.dumps(
                {"sanity": {"single": ["1", "2"], "cluster": ["3", "4"]}}
            )
        )
        got = _dry(
            capsys,
            client,
            "--server-tree",
            str(server),
            "--subtests-file",
            str(split),
            "--subtests-key",
            "split",
            "--max-clusters",
            "2",
        )
        by = {j["shape"]: sorted(j["tests"]) for j in got["jobs"]}
        assert by == {ss.INTEROP: ["1", "2"], "cluster": ["3", "4"]}


class TestOps:
    def _ops(self, tmp_path: Path, **interop: Any) -> queue_ops.Ops:
        cfg: dict[str, Any] = {
            "owner": "suite-queue:/q",
            "target": "rocky8",
            "kernel": "4.18-rhel8.10",
            "lustre_tree": "/client",
            "create_wait": 60,
            "zfs": True,
            "cluster_deploy_opts": ["--configure=--disable-gss"],
            "interop": {
                "server_tree": "/server",
                "server_target": "rocky9",
                "server_kernel": None,
                "label": "s2.17.60-c2.15.8",
                **interop,
            },
        }
        cfg["shapes"] = ss.shapes_from_args(
            ["fo=cluster:failover=mds"], cfg, {ss.INTEROP}
        )
        return queue_ops.Ops(cfg, tmp_path)

    def test_create_gives_the_servers_their_target(
        self, tmp_path: Path
    ) -> None:
        ops = self._ops(tmp_path, server_kernel="5.14-rhel9.9")
        argv = ops.create_argv("q-cl1", ss.INTEROP)
        # The clients take the queue's target and kernel.
        assert argv[argv.index("--target") + 1] == "rocky8"
        assert argv[argv.index("--kernel") + 1] == "4.18-rhel8.10"
        i = argv.index("--node-target")
        assert argv[i : i + 4] == [
            "--node-target",
            "q-cl1-srv=rocky9",
            "--node-kernel",
            "q-cl1-srv=5.14-rhel9.9",
        ]
        assert argv[-2:] == ["mgs+mds+oss:q-cl1-srv:2:4", "client:q-cl1-c1"]
        # Every server node, and not the failover partner, which takes
        # its primary's.
        argv = ops.create_argv("q-cl1", "fo")
        targets = [
            argv[i + 1] for i, a in enumerate(argv) if a == "--node-target"
        ]
        assert targets == ["q-cl1-mds1=rocky9", "q-cl1-oss1=rocky9"]

    def test_no_server_target_leaves_the_clusters(self, tmp_path: Path) -> None:
        ops = self._ops(tmp_path, server_target=None)
        assert "--node-target" not in ops.create_argv("q-cl1", ss.INTEROP)

    def test_deploys_servers_then_clients(self, tmp_path: Path) -> None:
        ops = self._ops(tmp_path)
        assert ops.deploy_argvs("q-cl1", ss.INTEROP) == [
            [
                "cluster",
                "deploy",
                "q-cl1",
                "--lustre-tree",
                "/server",
                "--server-only",
                "--zfs",
                "--configure=--disable-gss",
            ],
            # ZFS is the servers' business; the client deploy takes the
            # backend the server deploy recorded.
            [
                "cluster",
                "deploy",
                "q-cl1",
                "--lustre-tree",
                "/client",
                "--client-only",
                "--configure=--disable-gss",
            ],
        ]
        calls: list[list[str]] = []

        def fake(
            name: str, args: list[str], timeout: float, env: dict[str, str]
        ) -> bool:
            calls.append(args)
            assert env == {deploy.STRIP_MODULES: "1"}
            return "--server-only" not in args

        ops._ltvm = fake  # type: ignore[method-assign]
        assert ops.deploy("q-cl1", ss.INTEROP) is False
        # A failed server deploy stops there.
        assert len(calls) == 1


def test_summary_records_both_trees(tmp_path: Path) -> None:
    state = {
        "config": {
            "lustre_tree": "/client",
            "target": "rocky8",
            "kernel": None,
            "interop": {
                "server_tree": "/server",
                "server_target": "rocky9",
                "server_kernel": None,
                "server_version": "2.17.60_181_ge5c461d",
                "client_version": "2.15.8_22_g27828ab",
                "label": "s2.17.60-c2.15.8",
            },
        },
        "jobs": [],
        "vms": [],
        "started": 1.0,
        "finished": 2.0,
    }
    out = queue_summary.summarize(tmp_path, state)
    assert out["interop"]["server_version"] == "2.17.60_181_ge5c461d"
    assert out["interop"]["client_version"] == "2.15.8_22_g27828ab"
    assert out["interop"]["client_tree"] == "/client"
    assert out["interop"]["client_target"] == "rocky8"
    assert "interop" not in queue_summary.summarize(
        tmp_path, {**state, "config": {"lustre_tree": "/client"}}
    )


class TestRoles:
    """--server-tree mds=DIR: Autotest's mdsversion, ossversion and so
    on."""

    @pytest.fixture
    def older(self, tmp_path: Path) -> Path:
        return _lustre(tmp_path / "older", "2.16.1", {})

    def _cfg(self, client: Path, *extra: str) -> dict[str, Any]:
        cfg: dict[str, Any] = queue_command.config_from_args(
            _args(client, "sanity", "--target", "rocky8", *extra)
        )
        return cfg

    def test_each_role_has_its_own_tree(
        self, trees: tuple[Path, Path], older: Path
    ) -> None:
        client, server = trees
        cfg = self._cfg(
            client,
            *("--server-tree", str(server), "--server-tree", f"oss={older}"),
            *("--server-target", "rocky9", "--server-target", "oss=rocky8"),
            *("--server-kernel", "5.14-rhel9.8"),
            *("--shape", "s=cluster:mds=2,failover=oss"),
        )
        io = cfg["interop"]
        assert io["label"] == "mds2.17.60-oss2.16.1-c2.15.8"
        assert cfg["default_shape"] == ss.CLUSTER
        ops = queue_ops.Ops(cfg, client.parent)
        argv = ops.create_argv("v", "s")
        pairs = [
            argv[i + 1] for i, a in enumerate(argv) if a.startswith("--node-")
        ]
        assert pairs == [
            "v-mds1=rocky9",
            "v-mds1=5.14-rhel9.8",
            "v-mds2=rocky9",
            "v-mds2=5.14-rhel9.8",
            "v-oss1=rocky8",
        ]
        deploys = ops.deploy_argvs("v", "s")
        assert [d[4] for d in deploys] == [str(server), str(older), str(client)]
        assert [[a for a in d if "--node" in a] for d in deploys] == [
            ["--node=v-mds1", "--node=v-mds2"],
            ["--node=v-oss1", "--node=v-oss1f"],
            ["--node=v-c1", "--node=v-c2"],
        ]
        for d in deploys:
            assert _ltvm().build_parser().parse_args(d).only_nodes
        lines = queue_plan.interop_lines(cfg)
        assert lines[0].startswith("interop: MDS 2.17.60_181_ge5c461d from ")
        assert lines[1].strip() == f"OSS 2.16.1 from {older} on rocky8"
        assert "clients 2.15.8_22_g27828ab" in lines[2]

    def test_a_role_left_out_runs_the_clients_tree(
        self, trees: tuple[Path, Path]
    ) -> None:
        client, server = trees
        cfg = self._cfg(client, "--server-tree", f"oss={server}", "--zfs")
        assert cfg["interop"]["label"] == "mds2.15.8-oss2.17.60-c2.15.8"
        ops = queue_ops.Ops(cfg, client.parent)
        first, last = ops.deploy_argvs("v", ss.CLUSTER)
        assert "--node=v-oss1" in first and "--zfs" in first
        # The MDS is deployed with the clients, so it brings ZFS too.
        assert "--node=v-mds1" in last and "--node=v-c1" in last
        assert "--zfs" in last

    def test_zfs_is_not_asked_of_clients_alone(
        self, trees: tuple[Path, Path], older: Path
    ) -> None:
        client, server = trees
        cfg = self._cfg(
            client,
            *("--server-tree", f"oss={server}", "--zfs"),
            *("--server-tree", f"mds={older}"),
        )
        ops = queue_ops.Ops(cfg, client.parent)
        got = ["--zfs" in d for d in ops.deploy_argvs("v", ss.CLUSTER)]
        assert got == [True, True, False]

    @pytest.mark.parametrize(
        "extra",
        [
            ("--server-tree", "mds={c}"),
            ("--server-tree", "mds={s}", "--server-tree", "mds={s}"),
            ("--server-tree", "{s}", "--server-tree", "oss=/no/such"),
            ("--server-target", "oss=rocky9"),
        ],
    )
    def test_refused(
        self, trees: tuple[Path, Path], extra: tuple[str, ...]
    ) -> None:
        client, server = trees
        with pytest.raises(SystemExit):
            self._cfg(client, *(e.format(c=client, s=server) for e in extra))

    @pytest.mark.parametrize(
        "suite,role",
        [("sanity@interop", "oss"), ("sanity@cluster", "mgs")],
    )
    def test_a_role_needs_its_own_host(
        self,
        trees: tuple[Path, Path],
        capsys: pytest.CaptureFixture[str],
        suite: str,
        role: str,
    ) -> None:
        client, server = trees
        args = _args(
            client, suite, "--dry-run", "--server-tree", f"{role}={server}"
        )
        with pytest.raises(SystemExit):
            queue_command.cmd_suite_queue(args)
        assert f"has no {role} of its own" in capsys.readouterr().err

    def test_headers_see_each_roles_version(
        self, trees: tuple[Path, Path]
    ) -> None:
        from ltvm_pkg import ltsh_header, ltsh_placement

        client, server = trees
        cfg = self._cfg(client, "--server-tree", f"oss={server}")
        place = ltsh_placement.Inventory(client, cfg)
        machine, _ = place.machine(
            ltsh_header.Header(client / "test_1.ltsh", {}),
            cfg["shapes"][ss.CLUSTER],
            {},
            "rocky8",
            None,
        )
        v = machine.values
        assert v["mds1_version"] == v["mgs_version"] == v["client_version"]
        assert v["ost1_version"] != v["mds1_version"]
