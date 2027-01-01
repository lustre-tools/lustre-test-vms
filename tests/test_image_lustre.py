"""--image-lustre: clusters, records and queues that run the Lustre the
images were built with, with no tree, build or deploy.  ssh, the cluster
record and the image store are replaced."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import (
    lustre_mount,
    queue_base,
    queue_command,
    queue_ops,
    queue_plan,
    vm_cluster,
)
from ltvm_pkg import run_record as rr
from ltvm_pkg import suite_queue as sq
from ltvm_pkg import suite_shape as ss
from ltvm_pkg.cli import EXIT_OK
from ltvm_pkg.vm_state import ClusterInfo, VMInfo
from tests.test_cluster_cli import _ns, cmd_cluster
from tests.test_run_record import _dest, _probe_result, _target, no_topology

__all__ = ["no_topology"]

VERSION = "2.17.63_173_gbf782e1"


def _cluster() -> ClusterInfo:
    return ClusterInfo(
        name="co9",
        nodes=[
            {"name": "co9-mds", "roles": ["mgs", "mds"], "mdt_disks": 1},
            {"name": "co9-oss", "roles": ["oss"], "ost_disks": 2},
            {"name": "co9-c", "roles": ["client"]},
        ],
    )


# ── the command line ─────────────────────────────────────


class TestCli:
    def test_deploy_passes_image_lustre(self) -> None:
        with patch("ltvm_pkg.vm_cluster.cmd_cluster_deploy") as h:
            rc = cmd_cluster(_ns("deploy", "co9", "--image-lustre", "--mount"))
        assert rc == EXIT_OK
        ns = h.call_args.args[0]
        assert ns.image_lustre is True
        assert ns.mount is True
        assert ns.lustre_source is None

    def test_create_mount_needs_image_lustre(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with patch("ltvm_pkg.vm_cluster.cmd_cluster_create") as h:
            rc = cmd_cluster(
                _ns("create", "co9", "mgs+mds:co9-mds:1", "--mount")
            )
        assert rc != EXIT_OK
        assert not h.called
        assert "--mount goes with --image-lustre" in capsys.readouterr().err

    def test_create_passes_image_lustre_and_mount(self) -> None:
        with (
            patch("ltvm_pkg.vm_cluster.cmd_cluster_create") as h,
            patch(
                "ltvm_pkg.cli.cluster._cluster_privileges", return_value=None
            ),
        ):
            rc = cmd_cluster(
                _ns(
                    "create",
                    "co9",
                    "mgs+mds:co9-mds:1",
                    "--image-lustre",
                    "--mount",
                )
            )
        assert rc == EXIT_OK
        ns = h.call_args.args[0]
        assert ns.image_lustre is True
        assert ns.mount is True


# ── cluster deploy --image-lustre ────────────────────────


def _deploy_ns(**kw: Any) -> argparse.Namespace:
    base: dict[str, Any] = {
        "name": "co9",
        "image_lustre": True,
        "mount": False,
        "lustre_source": None,
    }
    base.update(kw)
    return argparse.Namespace(**base)


class TestDeploy:
    def test_routes_to_image_path(self) -> None:
        with patch.object(vm_cluster, "_deploy_image_lustre") as img:
            vm_cluster.cmd_cluster_deploy(_deploy_ns())
        assert img.called

    @pytest.mark.parametrize(
        "kw,flag",
        [
            ({"lustre_source": "/t"}, "--build"),
            ({"userspace_only": True}, "--userspace-only"),
            ({"client_only": True}, "--client-only"),
            ({"zfs": True}, "--zfs"),
            ({"configure": "--enable-x"}, "--configure"),
        ],
    )
    def test_refuses_what_builds_or_ships(
        self, kw: dict[str, Any], flag: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            vm_cluster._deploy_image_lustre(_deploy_ns(**kw))
        assert f"drop {flag}" in capsys.readouterr().err

    def test_refuses_zfs_backend(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            vm_cluster._deploy_image_lustre(_deploy_ns(fstype="zfs"))
        assert "ldiskfs" in capsys.readouterr().err

    @pytest.mark.parametrize("size", ["1G", "auto", ""])
    def test_refuses_an_arc_size(
        self, capsys: pytest.CaptureFixture[str], size: str
    ) -> None:
        """Regression: the size was dropped with no message."""
        with (
            patch.object(
                vm_cluster.ClusterInfo, "load", side_effect=AssertionError
            ),
            pytest.raises(SystemExit),
        ):
            vm_cluster._deploy_image_lustre(_deploy_ns(zfs_arc_max=size))
        err = capsys.readouterr().err
        assert "no ZFS" in err
        assert "drop --zfs-arc-max" in err

    @pytest.mark.parametrize("fork_ram", ["", "/private/ram"])
    def test_configures_without_building(
        self, capsys: pytest.CaptureFixture[str], fork_ram: str
    ) -> None:
        cluster = _cluster()
        vm = VMInfo("co9", "10.0.0.1", fork_ram=fork_ram)
        with (
            patch.object(vm_cluster.ClusterInfo, "load", return_value=cluster),
            patch.object(vm_cluster.vm_claim, "require_all"),
            patch.object(vm_cluster.vm_claim, "auto_claim"),
            patch.object(vm_cluster.vm_claim, "require_no_deploy"),
            patch.object(vm_cluster, "probe_mgs_lnet") as lnet,
            patch.object(
                vm_cluster, "_node_vm_family", return_value=(vm, "rhel")
            ),
            patch.object(
                vm_cluster,
                "image_lustre_versions",
                return_value={n.name: VERSION for n in cluster.get_nodes()},
            ) as versions,
            patch.object(vm_cluster, "_configure_cluster") as conf,
            patch.object(vm_cluster.subprocess, "run") as run,
            patch.object(lustre_mount, "mount") as mount,
        ):
            vm_cluster._deploy_image_lustre(_deploy_ns(mount=True))
        assert not run.called, "nothing is built"
        assert versions.call_args.args[2] == {
            node.name: vm.ssh_host for node in cluster.get_nodes()
        }
        kw = conf.call_args.kwargs
        assert kw["fstype"] == "ldiskfs"
        mount.assert_called_once_with(
            cluster, lustre_mount.MountOptions(), "rhel"
        )
        assert kw["lnet"] is lnet.return_value
        out = capsys.readouterr().out
        assert "images' Lustre (nothing built or installed)" in out
        assert f"runs its images' Lustre ({VERSION})" in out


class TestVersions:
    def _run(self, answers: dict[str, tuple[int, str]]) -> Any:
        cluster = _cluster()
        nodes = cluster.get_nodes()
        ips = {n.name: n.name for n in nodes}
        argvs: dict[str, str] = {}

        def run_ssh(ip: str, cmd: str, timeout: int = 0) -> Any:
            argvs[ip] = cmd
            rc, out = answers[ip]
            return subprocess.CompletedProcess(cmd, rc, out + "\n", "")

        with patch.object(vm_cluster, "run_ssh", side_effect=run_ssh):
            got = vm_cluster.image_lustre_versions(
                cluster, nodes, ips, {n.name: "rhel" for n in nodes}
            )
        return got, argvs

    def test_every_node_answers(self) -> None:
        got, argvs = self._run(
            {
                "co9-mds": (0, VERSION),
                "co9-oss": (0, VERSION),
                "co9-c": (0, VERSION),
            }
        )
        assert got == {"co9-mds": VERSION, "co9-oss": VERSION, "co9-c": VERSION}
        # Servers are checked for their modules, the client is not.
        assert argvs["co9-oss"].split()[-2] == "1"
        assert argvs["co9-c"].split()[-2] == "0"

    def test_names_every_node_that_cannot(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            self._run(
                {
                    "co9-mds": (0, VERSION),
                    "co9-oss": (2, "its image lacks mdt.ko"),
                    "co9-c": (3, "a deploy installed Lustre over it"),
                }
            )
        err = capsys.readouterr().err
        assert "co9-oss: its image lacks mdt.ko" in err
        assert "co9-c: a deploy installed Lustre over it" in err
        assert "co9-mds" not in err.split("Lustre:", 1)[1]

    def test_probe_script(self, tmp_path: Path) -> None:
        """The guest script, run here: a deploy record wins."""
        marker = tmp_path / "deployed-files"
        marker.write_text("x\n")
        r = subprocess.run(
            [
                "bash",
                "-c",
                vm_cluster._IMAGE_LUSTRE_PROBE,
                "p",
                str(tmp_path),
                "0",
                str(marker),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r.returncode == 3
        assert "deploy" in r.stdout


# ── inputs.json ──────────────────────────────────────────


class TestRecord:
    def _write(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        deployed: dict[str, bool],
    ) -> dict[str, Any]:
        def probe(node: str, libdir: str, detail: bool) -> dict[str, Any]:
            return {**_probe_result(), "deployed": deployed[node]}

        monkeypatch.setattr(rr, "_probe", probe)
        rec = rr.write(_target(sorted(deployed)), "rid", _dest(tmp_path))
        assert rec is not None
        return rec

    def test_image_on_every_node(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        no_topology: None,
    ) -> None:
        rec = self._write(
            tmp_path, monkeypatch, {"co1-c": False, "co1-s": False}
        )
        assert rec["lustre_from"] == "image"
        assert {p["lustre_from"] for p in rec["nodes"].values()} == {"image"}
        assert "deployed" not in rec["nodes"]["co1-c"]
        assert rr.describe_lustre(rec) == (
            "Lustre 2.17.90_3_gbf782e1, the image's on every node"
        )

    def test_mixed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        no_topology: None,
    ) -> None:
        rec = self._write(
            tmp_path, monkeypatch, {"co1-c": True, "co1-s": False}
        )
        assert rec["lustre_from"] == "mixed"
        line = rr.describe_lustre(rec)
        assert line is not None
        assert "co1-c 2.17.90_3_gbf782e1, deployed from a tree" in line
        assert "co1-s 2.17.90_3_gbf782e1, the image's" in line
        # A rerun that swaps the client's Lustre source is a difference.
        assert rr._inputs(rec)["co1-c.lustre_from"] == "deploy"

    def test_unprobed_node_says_nothing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        no_topology: None,
    ) -> None:
        def probe(node: str, libdir: str, detail: bool) -> dict[str, Any]:
            raise RuntimeError("no answer")

        monkeypatch.setattr(rr, "_probe", probe)
        rec = rr.write(_target(), "rid", _dest(tmp_path))
        assert rec is not None
        assert "lustre_from" not in rec
        assert rr.describe_lustre(rec) is None


# ── suite queue --image-lustre ───────────────────────────


def _ops(**cfg: Any) -> queue_ops.Ops:
    base: dict[str, Any] = {
        "vcpus": 2,
        "mem": 3072,
        "mdt_disks": 1,
        "ost_disks": 2,
        "owner": "suite-queue:/q",
        "target": "rocky9",
        "lustre_tree": None,
        "image_lustre": {"version": VERSION, "scripts": "/s"},
        "create_wait": 60,
        "zfs": False,
    }
    base.update(cfg)
    base["shapes"] = ss.shapes_from_args(list(cfg.get("defs", [])), base, ())
    return queue_ops.Ops(base, Path("/q"))


class TestQueue:
    def test_single_vm_deploys_nothing(self) -> None:
        assert _ops().deploy_argvs("q1") == []

    def test_cluster_configures_from_the_image(self) -> None:
        ops = _ops(
            defs=["seq=cluster:mds=2,mdt_placement=consecutive"],
            cluster_deploy_opts=["--ost-count=8"],
        )
        assert ops.deploy_argvs("q-cl1", "seq") == [
            [
                "cluster",
                "deploy",
                "q-cl1",
                "--image-lustre",
                "--mdt-placement",
                "consecutive",
                "--ost-count=8",
            ]
        ]

    def test_scripts_tree(self) -> None:
        assert (
            queue_base.scripts_tree({"image_lustre": {"scripts": "/s"}}) == "/s"
        )
        assert queue_base.scripts_tree({"lustre_tree": "/t"}) == "/t"

    @pytest.mark.parametrize(
        "dest,flag",
        [
            ("lustre_tree", "--lustre-tree"),
            ("server_tree", "--server-tree"),
            ("zfs", "--zfs"),
            ("changed_since", "--changed-since"),
        ],
    )
    def test_refuses_tree_options(
        self, dest: str, flag: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        args = argparse.Namespace(os_target=None, kernel=None, **{dest: "x"})
        with pytest.raises(SystemExit):
            queue_command.image_lustre_from_args(args)
        assert f"drop {flag}" in capsys.readouterr().err

    def _image(self, tmp_path: Path, meta: dict[str, Any]) -> Path:
        d = tmp_path / "images" / "5.14-rhel9.9"
        d.mkdir(parents=True)
        (d / "base-1.ext4").write_text("")
        (d / "current.ext4").symlink_to("base-1.ext4")
        (d / "meta.json").write_text(json.dumps(meta))
        return d

    def _args(self) -> argparse.Namespace:
        return argparse.Namespace(os_target="rocky9", kernel=None)

    def _tc(self, image_dir: Path) -> MagicMock:
        tc = MagicMock()
        tc.return_value.image_output_dir.return_value = image_dir
        tc.return_value.os_family = "rhel"
        return tc

    def test_reads_the_image_scripts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        d = self._image(tmp_path, {"lustre_version": VERSION})
        monkeypatch.setattr(sq.suite_run, "state_root", lambda: tmp_path / "st")
        monkeypatch.setattr(shutil, "which", lambda name: "/sbin/debugfs")
        calls: list[list[str]] = []

        def debugfs(argv: list[str], **kw: Any) -> Any:
            calls.append(argv)
            out = Path(argv[2].split()[2])
            (out / "tests").mkdir()
            (out / "tests" / "test-framework.sh").write_text("")
            (out / "tests" / "sanity.sh").write_text("run_test 1 x\n")
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(subprocess, "run", debugfs)
        with patch("ltvm_pkg.target_config.TargetConfig", self._tc(d)):
            img = queue_command.image_lustre_from_args(self._args())
            again = queue_command.image_lustre_from_args(self._args())
        assert img == again
        assert len(calls) == 1, "the copy is kept for the next queue"
        assert calls[0][2].startswith("rdump /usr/lib64/lustre/tests ")
        assert calls[0][3] == str((d / "base-1.ext4").resolve())
        assert img["version"] == VERSION
        tests = Path(img["scripts"]) / "lustre" / "tests"
        assert (tests / "sanity.sh").is_file()

    def test_image_without_lustre(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        d = self._image(tmp_path, {"lustre_version": None})
        with (
            patch("ltvm_pkg.target_config.TargetConfig", self._tc(d)),
            pytest.raises(SystemExit),
        ):
            queue_command.image_lustre_from_args(self._args())
        assert "has no Lustre" in capsys.readouterr().err

    def test_plan_names_the_image(self) -> None:
        lines = queue_plan.image_lustre_lines(
            {
                "image_lustre": {
                    "version": VERSION,
                    "target": "rocky9",
                    "kernel": "5.14-rhel9.9",
                }
            }
        )
        assert lines == [
            f"lustre: {VERSION}, the image's (rocky9 5.14-rhel9.9); "
            "no tree is deployed"
        ]
        assert queue_plan.image_lustre_lines({}) == []


@pytest.mark.parametrize(
    "shape",
    [
        "single:zfs=1",
        "cluster:zfs=1",
        "cluster:ost_fs=zfs",
        "cluster:mdt_fs=wbcfs",
    ],
)
def test_image_rejects_incompatible_shape(shape):
    ops = _ops(defs=["custom=" + shape])
    with pytest.raises(SystemExit):
        queue_command._resolve_create_options(ops.cfg)
