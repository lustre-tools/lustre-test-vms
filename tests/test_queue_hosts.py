"""`ltvm suite queue --host`: whole suites spread over hosts."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    bisect_hosts,
    queue_base,
    queue_control,
    queue_hosts,
    rootless,
    suite_schedule,
    suite_shape,
    vm_state,
)
from ltvm_pkg.bisect_hosts import Host, HostError
from ltvm_pkg.queue_hosts import Share, Spread
from ltvm_pkg.queue_job import dumps, read_state
from ltvm_pkg.vm_state import EXIT_ERROR
from tests.host_marks import needs_rsync
from tests.results_fixture import agrees
from tests.test_suite_queue import FakeOps, _job, _pass, _queue

_REPORT = {
    "problems": [],
    "mem": 10000,
    "cpu": 8.0,
    "vcpus": None,
    "caps": {},
    "boots": {"rocky9 default base": "k1"},
    "dir": "/state",
    "image_lustre": None,
}


@pytest.fixture(autouse=True)
def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))


def _host(text: str) -> Host:
    return queue_hosts.parse_hosts([text])[0]


class TestParse:
    def test_an_ssh_destination_is_enough(self) -> None:
        h = _host("me@big.example.com:2222,vms=8,clusters=2")
        assert (h.name, h.ssh, h.port) == (
            "big-example-com",
            "me@big.example.com",
            2222,
        )
        assert (h.vms, h.clusters, h.ltvm, h.dir) == (8, 2, "ltvm", None)

    def test_local_and_bisects_form(self) -> None:
        assert not _host("local").remote
        assert _host("local,vms=3").vms == 3
        h = _host("b:ssh=u@h,dir=/x,ltvm=/o/ltvm")
        assert (h.name, h.dir, h.ltvm, h.vms) == ("b", "/x", "/o/ltvm", 0)

    @pytest.mark.parametrize(
        "bad", ["h,builds=2", "h,nope=1", "-oProxyCommand=x", "h,vms=0", ""]
    )
    def test_refused(self, bad: str) -> None:
        with pytest.raises(SystemExit):
            queue_hosts.parse_hosts([bad])

    def test_two_of_one_name(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit):
            queue_hosts.parse_hosts(["a@h", "b@h"])
        assert "NAME:ssh=" in capsys.readouterr().err

    def test_a_hosts_limits_replace_the_queues(self) -> None:
        cfg = {"max_vms": 9, "prefix": "q", "header_exclusions": [1]}
        h = _host("h,vms=2")
        assert queue_hosts.host_config(h, cfg) == {"max_vms": 2, "prefix": "q"}


def _sized(jid: str, est: int, mem: int = 1000) -> suite_schedule.Job:
    demand = suite_schedule.Demand("single", mem, 1.0, 2)
    return suite_schedule.Job(_job(jid, ["1"], est), "single", demand, 0.0)


def _share(name: str, mem: int = 10000, **caps: int) -> Share:
    return Share(
        Host(name), suite_schedule.Host(mem, 100.0, float("inf"), {}, caps)
    )


class TestAssign:
    def test_a_suite_is_never_split(self) -> None:
        jobs = [_sized(f"sanity.{i}of4", 600) for i in range(1, 5)]
        jobs += [_sized("sanityn", 900), _sized("lnet-selftest", 100)]
        got = queue_hosts.assign(jobs, [_share("a"), _share("b")])
        where = {
            j.suite: {n for n, js in got.items() if j in js}
            for js in got.values()
            for j in js
        }
        assert all(len(hosts) == 1 for hosts in where.values())
        assert where["sanity"] != where["sanityn"]
        assert sum(len(js) for js in got.values()) == 6

    def test_the_bigger_host_gets_more(self) -> None:
        jobs = [_sized(f"s{i}", 600, mem=2000) for i in range(12)]
        got = queue_hosts.assign(jobs, [_share("a", 2000), _share("b", 10000)])
        assert len(got["a"]) == 2 and len(got["b"]) == 10

    def test_a_limit_on_machines_counts(self) -> None:
        jobs = [_sized(f"s{i}", 600, mem=1) for i in range(8)]
        got = queue_hosts.assign(
            jobs, [_share("a", single=1), _share("b", single=3)]
        )
        assert (len(got["a"]), len(got["b"])) == (2, 6)

    def test_a_machine_too_big_for_a_host_goes_elsewhere(self) -> None:
        jobs = [_sized("big", 600, mem=5000), _sized("small", 10)]
        got = queue_hosts.assign(jobs, [_share("a", 2000), _share("b", 9000)])
        assert [j.id for j in got["b"]] == ["big"]
        with pytest.raises(SystemExit):
            queue_hosts.assign(jobs, [_share("a", 2000)])


class TestCheck:
    HOSTS = ["a", "b"]

    def _check(
        self, monkeypatch: pytest.MonkeyPatch, **b: Any
    ) -> dict[str, Any]:
        def probe(h: Host, *_a: Any) -> dict[str, Any]:
            if h.name == "b" and "error" in b:
                raise HostError(b["error"])
            return {**_REPORT, **(b if h.name == "b" else {})}

        monkeypatch.setattr(queue_hosts, "probe", probe)
        hosts = queue_hosts.parse_hosts(self.HOSTS)
        out = queue_hosts.check_hosts(hosts, {}, [])
        assert [h.dir for h in hosts] == ["/state", "/state"]
        return out

    def test_alike(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert set(self._check(monkeypatch)) == {"a", "b"}

    @pytest.mark.parametrize(
        ("b", "words"),
        [
            ({"error": "b: no route"}, "b: no route"),
            ({"problems": ["it has no rsync"]}, "b: it has no rsync"),
            ({"boots": {"rocky9 default base": "k2"}}, "a k1, b k2"),
            ({"image_lustre": {"version": "2.17"}}, "different Lustre"),
        ],
    )
    def test_refused(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        b: dict[str, Any],
        words: str,
    ) -> None:
        with pytest.raises(SystemExit):
            self._check(monkeypatch, **b)
        assert words in capsys.readouterr().err

    def test_an_old_ltvm_is_named(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            Host,
            "run",
            lambda *_a, **_kw: subprocess.CompletedProcess(
                [], 2, "ltvm: error: unrecognized arguments: --probe-host {}"
            ),
        )
        h = _host("h")
        with pytest.raises(HostError, match="too old"):
            queue_hosts.probe(h, {"shapes": {}}, [])


@needs_rsync
def test_the_copy_has_the_sources_and_the_targets_staging(
    tmp_path: Path,
) -> None:
    tree, there = tmp_path / "tree", tmp_path / "there"
    for name in (
        ".git/HEAD",
        "lustre/a.c",
        "lustre/a.o",
        "lustre/a.lo",
        "lustre/.libs/a.so",
        "LUSTRE-VERSION-FILE",
        ".ltvm-build-lock",
        ".ltvm-configure-rocky9-x86_64",
        ".ltvm-staging/rocky9/x86_64/k/lib/x.a",
        ".ltvm-staging/rocky8/x86_64/k/lib/x.ko",
    ):
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(name)
    there.mkdir()
    (there / "gone.c").write_text("")
    Host("local").rsync_to(
        tree, str(there), queue_hosts.tree_filter({"rocky9"})
    )
    assert sorted(
        str(p.relative_to(there)) for p in there.rglob("*") if p.is_file()
    ) == [
        ".ltvm-configure-rocky9-x86_64",
        ".ltvm-staging/rocky9/x86_64/k/lib/x.a",
        "LUSTRE-VERSION-FILE",
        "lustre/a.c",
    ]


def test_every_tree_of_a_queue_is_replaced() -> None:
    cfg = {
        "lustre_tree": "/c",
        "shapes": {"x": {"lustre_tree": "/s", "mem": 1}, "y": {}},
        "interop": {"server_tree": "/v", "mds_tree": "/m", "label": "l"},
    }
    queue_hosts.each_tree(cfg, lambda t: f"/there{t}")
    assert cfg == {
        "lustre_tree": "/there/c",
        "shapes": {"x": {"lustre_tree": "/there/s", "mem": 1}, "y": {}},
        "interop": {
            "server_tree": "/there/v",
            "mds_tree": "/there/m",
            "label": "l",
        },
    }


def test_starting_a_queue_does_not_wait_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With bash as the host's sh, `cd / && CMD &` kept ssh open until
    the queue ended."""
    ltvm = tmp_path / "ltvm"
    ltvm.write_text(f"#!/bin/sh\nsleep 4\ntouch {tmp_path}/ended\n")
    ltvm.chmod(0o755)

    def argv(_self: Host, cmd: list[str]) -> list[str]:
        assert cmd[0] == "sh"
        return ["bash", *cmd[1:]]

    monkeypatch.setattr(Host, "argv", argv)
    began = time.monotonic()
    bisect_hosts.start_queue(
        Host("h", ssh="h", ltvm=str(ltvm), dir="/x"), str(tmp_path)
    )
    assert time.monotonic() - began < 3
    assert (tmp_path / "runner.out").exists()


class TestReport:
    """What a host answers about itself."""

    def _ask(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, image: Any
    ) -> dict[str, Any]:
        monkeypatch.setattr(rootless, "ready", lambda: True)
        monkeypatch.setattr(queue_hosts.shutil, "which", lambda t: f"/bin/{t}")
        monkeypatch.setattr(vm_state, "resolve_os_artifacts", image)
        job = _job("sanity.1", ["1"], 60)
        q = _queue(tmp_path, [job], FakeOps({}), resource_target=85)
        cfg = q.state["config"]
        cfg["shapes"] = {"single": suite_shape.single_default(cfg)}
        return queue_hosts.report(cfg, [job])

    def test_the_kernel_it_boots(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        arts = argparse.Namespace(kernel=Path("/a/k1/vmlinuz"))
        got = self._ask(monkeypatch, tmp_path, lambda *_a, **_kw: arts)
        assert got["problems"] == []
        assert list(got["boots"].values()) == ["k1"]

    def test_a_missing_image_is_a_problem(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def none(*_a: Any, **_kw: Any) -> Any:
            raise FileNotFoundError("No kernels built\nRun: ltvm target fetch")

        got = self._ask(monkeypatch, tmp_path, none)
        assert got["problems"] == ["No kernels built; Run: ltvm target fetch"]
        assert got["boots"] == {}


class World:
    """Hosts whose commands run here, under a directory of their own, and
    whose ltvm plays each job's script."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp: Path) -> None:
        self.tmp = tmp
        self.scripts: dict[str, list[dict[str, Any]]] = {}
        self.down: set[str] = set()
        self.dies: dict[str, int] = {}
        self.started: list[str] = []
        self.given: dict[str, dict[str, Any]] = {}
        self.asked: list[tuple[str, list[str]]] = []
        world = self

        def run(
            h: Host,
            cmd: list[str],
            timeout: float = 600,
            out: Any = None,
            check: bool = False,
        ) -> subprocess.CompletedProcess[str]:
            if h.name in world.down:
                raise HostError(f"{h.name}: no route")
            if cmd[0] == "ltvm":
                world.asked.append((h.name, cmd))
                return subprocess.CompletedProcess(cmd, 0, "done\n")
            return subprocess.run(cmd, capture_output=True, text=True)

        def rsync(
            h: Host,
            src: str,
            dest: str,
            push: bool,
            options: list[str] | None = None,
        ) -> None:
            if h.name in world.down:
                raise HostError(f"{h.name}: no route")
            if os.path.abspath(src) == os.path.abspath(dest):
                return
            # In Python, for a host without rsync.  The options filter a
            # built tree, which this one is not.
            if os.path.isdir(src):
                shutil.copytree(src, dest, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dest)

        monkeypatch.setattr(Host, "run", run)
        monkeypatch.setattr(Host, "_rsync", rsync)
        monkeypatch.setattr(bisect_hosts, "start_queue", self.start)
        monkeypatch.setattr(queue_hosts, "POLL_S", 0.01)
        monkeypatch.setattr(queue_hosts, "START_GRACE_S", 0.0)
        monkeypatch.setattr(queue_hosts, "LOST_S", 0.05)

    def start(self, h: Host, where: str) -> None:
        qdir = Path(where)
        self.started.append(h.name)
        if self.dies.get(h.name, 0) > 0:
            self.dies[h.name] -= 1
            return
        state = read_state(qdir / "queue.json")
        self.given[h.name] = state
        ops = FakeOps(self.scripts)
        q = _queue(qdir, state["jobs"], ops, **{"fork": False})
        q.run()
        q.state["finished"] = queue_base.now()
        q.save()
        (qdir / "summary.json").write_text("{}")

    def spread(self, **jobs: list[str]) -> Spread:
        """A queue directory whose host NAME has the jobs given."""
        qdir = self.tmp / "q"
        qdir.mkdir()
        (self.tmp / "tree").mkdir()
        (self.tmp / "tree" / "f").write_text("")
        cfg: dict[str, Any] = {
            "lustre_tree": str(self.tmp / "tree"),
            "vcpus": 2,
            "mem": 3072,
            "prefix": "tt",
            "max_vms": 2,
        }
        cfg["shapes"] = {"single": suite_shape.single_default(cfg)}
        shares = []
        every = []
        for name, ids in jobs.items():
            js = [_job(i, ["1", "2"], 60) for i in ids]
            self.scripts |= {i: [_pass(["1", "2"])] for i in ids}
            every += js
            h = Host(name, vms=0, clusters=0, prefix="")
            if name != "local":
                h = _host(f"{name},dir={self.tmp}/{name}")
            shares.append(Share(h, _share(name).room, js))
        state = {
            "version": 1,
            "config": cfg,
            "jobs": every,
            "vms": [],
            "started": queue_base.now(),
            "finished": None,
        }
        (qdir / "queue.json").write_text(dumps(state))
        found = {s.host.name: dict(_REPORT) for s in shares}
        out = Spread(qdir)
        out.prepare(shares, found, cfg)
        return out


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> World:
    return World(monkeypatch, tmp_path)


class TestSpread:
    def test_one_report_of_every_hosts_results(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        s = world.spread(local=["sanity"], far=["sanityn", "lnet"])
        assert s.run() == 0
        summary = json.loads((s.qdir / "summary.json").read_text())
        assert summary["result"] == "pass"
        assert {x["suite"]: x["pass"] for x in summary["suites"]} == {
            "sanity": 2,
            "sanityn": 2,
            "lnet": 2,
        }
        assert summary["hosts"]["far"]["jobs"] == ["sanityn", "lnet"]
        vms = {a["vm"] for j in summary["jobs"] for a in j["attempts"]}
        assert {v.partition(":")[0] for v in vms} == {"local", "far"}
        for j in summary["jobs"]:
            assert (s.qdir / j["attempts"][0]["dir"]).is_dir()
        assert summary["cost"]["machines_made"] >= 2
        agrees(s.qdir)
        doc = json.loads((s.qdir / "results.json").read_text())
        assert doc["session"]["counts"] == {"PASS": 6}
        # The logs are found in each host's copy.
        far = [x for x in doc["logs"] if x["kind"] == "results"]
        assert {x["path"].split("/")[1] for x in far} == {"local", "far"}
        assert all((s.qdir / x["path"]).is_file() for x in doc["logs"])
        out = capsys.readouterr().out
        assert " far: " in out and " local: " in out

    def test_a_host_gets_the_tree_and_its_own_config(
        self, world: World
    ) -> None:
        s = world.spread(far=["sanity"])
        assert s.run() == 0
        r = s.record["hosts"]["far"]
        cfg = world.given["far"]["config"]
        assert cfg["owner"] == f"suite-queue:{r['qdir']}"
        tree = Path(cfg["lustre_tree"])
        assert tree.is_relative_to(world.tmp / "far") and (tree / "f").exists()
        assert r["qdir"].startswith(str(world.tmp / "far"))

    def test_a_failure_on_one_host_fails_the_queue(self, world: World) -> None:
        s = world.spread(local=["sanity"], far=["sanityn"])
        world.scripts["sanityn"] = [
            {"verdict": "done", "results": [("1", "FAIL", 3), ("2", "PASS", 1)]}
        ]
        assert s.run() == EXIT_ERROR
        summary = json.loads((s.qdir / "summary.json").read_text())
        assert [f["job"] for f in summary["failures"]] == ["sanityn"]

    def test_a_dead_runner_is_started_again(self, world: World) -> None:
        s = world.spread(far=["sanity"])
        world.dies["far"] = queue_hosts.MAX_LAUNCHES - 1
        assert s.run() == 0
        assert len(world.started) == queue_hosts.MAX_LAUNCHES

    def test_a_lost_host_fails_and_resume_picks_it_up(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        s = world.spread(local=["sanity"], far=["sanityn"])
        world.down.add("far")
        assert s.run() == EXIT_ERROR
        assert f"--resume {s.qdir}" in capsys.readouterr().err
        summary = json.loads((s.qdir / "summary.json").read_text())
        assert "no route" in summary["hosts"]["far"]["lost"]
        assert not (s.qdir / "results.json").exists()
        world.down.clear()
        assert queue_hosts.resume(str(s.qdir), False) == 0
        assert world.started == ["local", "far"]
        summary = json.loads((s.qdir / "summary.json").read_text())
        assert summary["result"] == "pass"
        assert "lost" not in summary["hosts"]["far"]
        assert (s.qdir / "results.json").exists()

    def test_no_queue_starts_without_a_record(
        self,
        world: World,
        no_room: set[str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        s = world.spread(far=["sanity"])
        no_room.add(queue_hosts.HOSTS)
        assert s.run() == EXIT_ERROR
        assert world.started == []
        assert "not started without a record" in capsys.readouterr().out
        no_room.clear()
        assert queue_hosts.resume(str(s.qdir), False) == 0
        assert world.started == ["far"]

    @pytest.mark.parametrize("name", ["queue.json", "summary.json"])
    def test_no_room_for_how_it_ended(
        self,
        world: World,
        no_room: set[str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        name: str,
    ) -> None:
        s = world.spread(far=["sanity"])
        merged = Spread.merged

        def fill(self: Spread) -> dict[str, Any]:
            assert queue_base.runner_alive(self.qdir)
            no_room.add(name)
            return merged(self)

        with monkeypatch.context() as m:
            m.setattr(Spread, "merged", fill)
            assert s.run() == EXIT_ERROR
        assert f"--resume {s.qdir}" in capsys.readouterr().err
        assert not (s.qdir / "summary.json").exists()
        assert not (s.qdir / "results.json").exists()
        no_room.clear()
        assert queue_hosts.resume(str(s.qdir), False) == 0
        assert world.started == ["far"]
        summary = json.loads((s.qdir / "summary.json").read_text())
        assert summary["result"] == "pass"

    def test_ctrl_c_leaves_the_hosts_working(
        self,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        s = world.spread(far=["sanity"])

        def interrupt(_self: Spread) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(Spread, "_follow_all", interrupt)
        assert s.run() == EXIT_ERROR
        assert "The hosts' queues go on" in capsys.readouterr().out
        assert s.stopping.is_set()

    def test_stop_and_set_go_to_every_host(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        s = world.spread(a=["sanity"], b=["sanityn"])
        assert queue_control.cmd_queue_stop(str(s.qdir)) == 0
        assert {n for n, _ in world.asked} == {"a", "b"}
        for name, cmd in world.asked:
            assert cmd[-2:] == ["--stop", s.record["hosts"][name]["qdir"]]
        world.asked.clear()
        args = argparse.Namespace(set_dir=str(s.qdir), max_vms=3)
        assert queue_control.cmd_queue_set(args) == 0
        assert all(c[-2:] == ["--max-vms", "3"] for _, c in world.asked)
        assert len(world.asked) == 2


def test_the_log_is_passed_on_once_and_in_whole_lines(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    s = world.spread(far=["sanity"])
    there = Path(s.record["hosts"]["far"]["qdir"])
    there.mkdir(parents=True)
    log = there / "queue.log"
    log.write_text("12:00:00 one\n12:00:01 tw")
    s.show_log("far")
    assert capsys.readouterr().out == "12:00:00 far: one\n"
    log.write_text("12:00:00 one\n12:00:01 two\n  more\n")
    s.show_log("far")
    assert capsys.readouterr().out == (
        "12:00:01 far: two\n         far:   more\n"
    )


def test_a_remote_command_is_quoted() -> None:
    h = _host("u@h:22")
    argv = h.argv(["ltvm", "--probe-host", '{"a": "b c"}'])
    assert shlex.split(argv[-1])[-1] == '{"a": "b c"}'
