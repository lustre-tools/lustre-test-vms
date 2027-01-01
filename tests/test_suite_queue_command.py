"""`ltvm suite queue`, from its command line to the runner: what it
refuses, what --resume changes of a saved queue, what --dry-run says,
and what a new queue leaves on disk before its runner takes over.  The
runner itself is a stub; tests/test_suite_queue_life.py follows jobs."""

from __future__ import annotations

import argparse
import contextlib
import json
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    mem_snapshot,
    queue_base,
    queue_command,
    queue_hosts,
    queue_ops,
    queue_plan,
    suite_fork,
    suite_plan,
    suite_schedule,
    suite_shape,
)
from ltvm_pkg import suite_queue as sq
from ltvm_pkg.queue_job import Job
from tests.test_parser_coverage import ltvm
from tests.test_queue_hosts import _REPORT
from tests.test_suite_nested import DNE
from tests.test_suite_plan import _script, _tree

SCRIPTS = {
    "sanity.sh": _script(["1", "2", "3"]),
    "sanityn.sh": _script(["1", "2"]),
    "replay-single.sh": _script(["1"]),
}


@pytest.fixture(autouse=True)
def _own_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No suite times or results but the test's own."""
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    return _tree(tmp_path, SCRIPTS)


@pytest.fixture(autouse=True)
def ran(monkeypatch: pytest.MonkeyPatch) -> list[sq.Queue]:
    """The queues that reached the runner, which returns 7.  For every
    test: none may run a queue, whatever breaks."""
    queues: list[sq.Queue] = []

    def run(q: sq.Queue, held: Any) -> int:
        queues.append(q)
        held.close()
        return 7

    monkeypatch.setattr(queue_command, "_run", run)
    monkeypatch.setattr(queue_ops.Ops, "exists", lambda *a: False)
    return queues


def _parse(*words: str) -> argparse.Namespace:
    args = ltvm.build_parser().parse_args(["suite", "queue", *words])
    assert isinstance(args, argparse.Namespace)
    return args


def _plan(tree: Path, *words: str) -> argparse.Namespace:
    return _parse("--lustre-tree", str(tree), "--no-ci", *words)


def _dry(
    capsys: pytest.CaptureFixture[str], tree: Path, *words: str
) -> dict[str, Any]:
    assert (
        queue_command.cmd_suite_queue(
            _plan(tree, "--dry-run", "--json", *words)
        )
        == 0
    )
    out: dict[str, Any] = json.loads(capsys.readouterr().out)
    return out


def _refused(
    capsys: pytest.CaptureFixture[str], args: argparse.Namespace
) -> str:
    with pytest.raises(SystemExit) as e:
        queue_command.cmd_suite_queue(args)
    assert e.value.code == 1
    out, err = capsys.readouterr()
    assert out == ""
    return str(err)


def _saved(tmp_path: Path, **cfg: Any) -> Path:
    """The state of a queue with nothing left to run."""
    qdir = tmp_path / "saved"
    qdir.mkdir()
    shapes = suite_shape.shapes_from_args([], {"mdt_disks": 1, "ost_disks": 3})
    config = {"shapes": shapes, "max_vms": 2, **cfg}
    (qdir / queue_base.STATE).write_text(
        json.dumps({"version": 1, "config": config, "jobs": [], "vms": []})
    )
    return qdir


class TestOtherActions:
    """What the command does besides planning and running."""

    def test_probe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(queue_hosts, "answer_probe", lambda text: text)
        assert (
            queue_command.cmd_suite_queue(_parse("--probe-host", "{}")) == "{}"
        )

    def test_stop_and_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            queue_command, "cmd_queue_stop", lambda d, wait: (d, wait)
        )
        monkeypatch.setattr(
            queue_command, "cmd_queue_set", lambda args: args.set_dir
        )
        assert queue_command.cmd_suite_queue(_parse("--stop", "q")) == ("q", 60)
        assert queue_command.cmd_suite_queue(_parse("--set", "q")) == "q"

    @pytest.mark.parametrize("flag", ["--resume", "--stop", "--set"])
    def test_hosts_are_fixed(
        self, flag: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        said = _refused(capsys, _parse(flag, "q", "--host", "a"))
        assert "a queue keeps the hosts it was started with" in said

    @pytest.mark.parametrize("flag", ["--stop", "--set"])
    @pytest.mark.parametrize("more", [["sanity"], ["--resume", "q"]])
    def test_act_on_a_queue_that_exists(
        self, flag: str, more: list[str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        said = _refused(capsys, _parse(*more, flag, "q"))
        assert f"{flag} acts on a queue that exists" in said


class TestResume:
    def test_changes_what_it_may(
        self, tmp_path: Path, ran: list[sq.Queue]
    ) -> None:
        qdir = _saved(tmp_path, fork=True, require="run", weight=1.0)
        args = _parse(
            *("--resume", str(qdir), "--max-vms", "5", "--max-clusters", "3"),
            *("--resource-target", "70", "--no-placed-skips-fail"),
            *("--require", "pass", "--weight", "2", "--disk-floor", "7G"),
            "--no-fork",
        )
        assert queue_command.cmd_suite_queue(args) == 7
        (q,) = ran
        got = {k: v for k, v in q.cfg.items() if k != "shapes"}
        want = {
            "max_vms": 5,
            "max_clusters": 3,
            "resource_target": 70,
            "placed_skips_fail": False,
            "require": "pass",
            "weight": 2.0,
            "disk_floor": "7G",
            "fork": False,
        }
        assert want.items() <= got.items()
        assert q.ops.cfg is q.cfg
        assert f"resuming {qdir}" in (qdir / queue_base.LOG).read_text()

    def test_keeps_the_rest(self, tmp_path: Path, ran: list[sq.Queue]) -> None:
        kept = dict(
            max_vms=2,
            max_clusters=1,
            resource_target=60,
            placed_skips_fail=True,
            require="run",
            weight=3.0,
            disk_floor="9G",
        )
        qdir = _saved(tmp_path, **kept)
        assert queue_command.cmd_suite_queue(_parse("--resume", str(qdir))) == 7
        assert kept.items() <= ran[0].cfg.items()

    @pytest.mark.parametrize(
        "words, said",
        [
            (["sanity"], "give no suites with it"),
            (["--full"], "give no suites with it"),
            (["--review"], "give no suites with it"),
            (["--dial", "50"], "keeps the queue's own dial"),
            (["--random-order"], "keeps the queue's own order"),
            (["--random-seed", "3"], "keeps the queue's own order"),
            (["--changed-since", "HEAD"], "keeps the queue's own plan"),
            (["--snapshots"], "keeps the queue's own --snapshots"),
            (["--timewarp"], "keeps the queue's own --timewarp setting"),
            (["--timewarp-budget", "9"], "queue's own --timewarp-budget"),
            (["--timewarp-vcpus", "9"], "queue's own --timewarp-vcpus"),
            (["--dry-run"], "give no --dry-run with it"),
            (["--real-nids"], "queue's own --real-nids"),
        ],
    )
    def test_refuses_another_plan(
        self,
        words: list[str],
        said: str,
        tmp_path: Path,
        ran: list[sq.Queue],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        qdir = _saved(tmp_path)
        before = (qdir / queue_base.STATE).read_bytes()
        args = _parse(*words, "--resume", str(qdir))
        assert said in _refused(capsys, args)
        assert ran == [] and (qdir / queue_base.STATE).read_bytes() == before
        assert not (qdir / queue_base.LOG).exists()

    def test_same_settings_given_again(
        self, tmp_path: Path, ran: list[sq.Queue], monkeypatch: Any
    ) -> None:
        monkeypatch.setattr(mem_snapshot, "host_problems", lambda: [])
        qdir = _saved(tmp_path, snapshots=True, timewarp=True, timewarp_vcpus=9)
        args = _parse(
            *("--resume", str(qdir), "--snapshots", "--timewarp"),
            *("--timewarp-vcpus", "9"),
        )
        assert queue_command.cmd_suite_queue(args) == 7
        assert ran[0].cfg["snapshots"] is True
        assert "snapshots: off" not in (qdir / queue_base.LOG).read_text()

    def test_names_the_options_it_ignores(
        self,
        tmp_path: Path,
        ran: list[sq.Queue],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        qdir = _saved(tmp_path, mem=4096, job_timeout=60.0)
        args = _parse(
            *("--resume", str(qdir), "--mem", "4096", "--job-timeout", "90"),
            *("--slow", "--max-vms", "5"),
        )
        assert queue_command.cmd_suite_queue(args) == 7
        assert capsys.readouterr().err == (
            "note: --resume keeps the queue's own settings; "
            "ignoring --slow, --job-timeout\n"
        )
        assert ran[0].cfg["job_timeout"] == 60.0

    def test_set_names_them_too(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        qdir = _saved(tmp_path)
        args = _parse(
            *("--set", str(qdir), "--max-vms", "5", "--weight", "2"),
            *("--create-wait", "1800"),
        )
        assert queue_command.cmd_suite_queue(args) == 0
        assert capsys.readouterr().err == (
            "note: --set changes the limits of a queue alone; "
            "ignoring --create-wait, --weight\n"
        )
        saved = json.loads((qdir / queue_base.STATE).read_text())
        assert saved["config"]["max_vms"] == 5
        assert "weight" not in saved["config"]

    def test_an_option_that_says_what_the_queue_has(
        self,
        tmp_path: Path,
        ran: list[sq.Queue],
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.chdir(tmp_path)
        qdir = _saved(
            tmp_path,
            lustre_tree=str(tmp_path / "tree"),
            target="rocky9",
            keep_mounted=False,
            create_opts=["--no-mac"],
            deploy_opts=["--x"],
            create_wait=20,
        )
        same = [
            *("--lustre-tree", "tree", "--target", "rocky9"),
            *("--no-keep-mounted", "--create-opt=--no-mac"),
            *("--deploy-opt=--x", "--create-wait", "20"),
        ]
        args = _parse("--resume", str(qdir), *same)
        assert queue_command.cmd_suite_queue(args) == 7
        assert capsys.readouterr().err == ""
        other = [
            *("--lustre-tree", "tree2", "--target", "rocky10"),
            *("--create-opt=--no-ksm", "--deploy-opt=--y"),
            *("--create-wait", "1800"),
        ]
        args = _parse("--resume", str(qdir), *other)
        assert queue_command.cmd_suite_queue(args) == 7
        assert capsys.readouterr().err.endswith(
            "ignoring --lustre-tree, --target, --create-opt, --deploy-opt, "
            "--create-wait\n"
        )

    def test_drops_no_option_in_silence(
        self,
        tmp_path: Path,
        ran: list[sq.Queue],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Each one is refused, or named, or changes the queue."""
        defaults = _parse("sanity").option_defaults
        # A default that can be given would be dropped.
        for flag, default in defaults.values():
            assert default in (None, False, []), flag
        # These act on a queue by themselves, or tell about one.
        for dest in ("resume", "status", "set_dir", "stop", "probe_host"):
            del defaults[dest]
        silent = []
        for i, (flag, _default) in enumerate(defaults.values()):
            (tmp_path / str(i)).mkdir()
            qdir = _saved(tmp_path / str(i), fork=True)
            before = json.loads((qdir / queue_base.STATE).read_text())
            args = None
            for value in ([], ["7"], ["ran"], ["none"]):
                with contextlib.suppress(SystemExit):
                    args = _parse("--resume", str(qdir), flag, *value)
                    break
            assert args, f"{flag}: no value that it takes"
            capsys.readouterr()
            try:
                queue_command.cmd_suite_queue(args)
                before["config"]["resource_target"] = (
                    suite_schedule.DEFAULT_TARGET
                )
                told = ran[-1].cfg != before["config"]
            except SystemExit:
                told = True
            if not told and flag not in capsys.readouterr().err:
                silent.append(flag)
        # The queue has that one already.
        assert silent == ["--fork"]

    def test_real_nids_are_the_queues_own(
        self,
        tmp_path: Path,
        ran: list[sq.Queue],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Regression: --no-real-nids was accepted and had no effect."""
        off = ("--no-real-nids", "--real-nids")
        for saved, same, other in ((True, *off[::-1]), (None, *off)):
            (tmp_path / str(saved)).mkdir()
            qdir = str(_saved(tmp_path / str(saved), real_nids=saved))
            capsys.readouterr()
            said = _refused(capsys, _parse("--resume", qdir, other))
            assert "keeps the queue's own --real-nids setting" in said
            args = _parse("--resume", qdir, same)
            assert queue_command.cmd_suite_queue(args) == 7
            assert ran[-1].cfg["real_nids"] is saved

    def test_no_queue_there(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        said = _refused(capsys, _parse("--resume", str(tmp_path / "none")))
        assert f"cannot read {tmp_path / 'none' / queue_base.STATE}" in said

    def test_spread_queue(
        self,
        tmp_path: Path,
        ran: list[sq.Queue],
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """One on several hosts is queue_hosts' to resume, as it is."""
        qdir = _saved(tmp_path, mem=4096)
        (qdir / queue_hosts.HOSTS).write_text("{}")
        monkeypatch.setattr(
            queue_hosts, "resume", lambda where, as_json: (where, as_json)
        )
        where = str(qdir)
        args = _parse("--resume", where, "--json")
        assert queue_command.cmd_suite_queue(args) == (where, True)
        for more in (["--max-vms", "4"], ["--no-fork"], ["--snapshots"]):
            said = _refused(capsys, _parse("--resume", where, *more))
            assert f"{more[0]}: this queue runs on several hosts" in said
        said = _refused(
            capsys, _parse("--resume", where, "--no-placed-skips-fail")
        )
        assert "--placed-skips-fail: this queue runs on several" in said
        args = _parse("--resume", where, "--slow", "--mem", "4096")
        assert queue_command.cmd_suite_queue(args) == (where, False)
        assert capsys.readouterr().err.endswith("ignoring --slow\n")
        for option in ("--real-nids", "--no-real-nids"):
            said = _refused(capsys, _parse("--resume", where, option))
            assert "--real-nids: this queue runs on several" in said
        assert ran == []


class TestRefused:
    """A plan that could not run, before anything is made."""

    @pytest.mark.parametrize(
        "words, said",
        [
            (
                ["sanity", "--full", "--review"],
                "--full and --review are two suite lists",
            ),
            (
                ["sanity", "--subtests", "sanity=nosuch"],
                "error: sanity has no subtest 'nosuch'",
            ),
            (["sanity", "sanity"], "error: queued twice: sanity"),
            (["replay-single@pi"], "replay-single requires dm-flakey"),
            (["sanity@pi:FSTYPE=zfs"], "shape pi: NVMe PI requires ldiskfs"),
            (
                ["sanity@cluster", "--max-clusters", "0"],
                "cluster jobs are planned but --max-clusters is 0",
            ),
        ],
    )
    def test_plan(
        self,
        words: list[str],
        said: str,
        tree: Path,
        ran: list[sq.Queue],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert said in _refused(capsys, _plan(tree, *words))
        assert ran == []

    def test_no_tree(self, capsys: pytest.CaptureFixture[str]) -> None:
        said = _refused(capsys, _parse("sanity"))
        assert "--lustre-tree is required, or --image-lustre" in said

    def test_nothing_selected(
        self, tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        words = ["sanity", "--except-subtests", "sanity=1,2,3"]
        said = _refused(capsys, _plan(tree, *words))
        assert "the selections leave no subtest to run" in said

    def test_must_run_left_out(
        self, tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        said = _refused(
            capsys,
            _plan(
                *(tree, "sanity", "--must-run", "sanity=2"),
                *("--except-subtests", "sanity=2"),
            ),
        )
        assert "--must-run sanity=2: " in said
        assert "queue the suite, or widen its selection" in said

    def test_snapshots(
        self,
        tree: Path,
        ran: list[sq.Queue],
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """A host that cannot save a guest's memory is refused only when
        the queue would run there now."""
        problems = ["no rootless VMs"]
        monkeypatch.setattr(mem_snapshot, "host_problems", lambda: problems)
        qdir = tmp_path / "q"
        words = ["sanity", "--snapshots", "--queue-dir", str(qdir)]
        config = _dry(capsys, tree, *words)["config"]
        assert (config["snapshots"], config["create_wait"]) == (True, 1800)
        said = _refused(capsys, _plan(tree, *words))
        assert "--snapshots: no rootless VMs" in said
        assert ran == [] and not qdir.exists()
        problems.clear()
        assert queue_command.cmd_suite_queue(_plan(tree, *words)) == 7
        assert ran[0].cfg["snapshots"] is True

    def test_no_room_for_its_state(
        self,
        tree: Path,
        ran: list[sq.Queue],
        no_room: set[str],
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
    ) -> None:
        no_room.add(queue_base.STATE)
        words = ["sanity", "--queue-dir", str(tmp_path / "q")]
        said = _refused(capsys, _plan(tree, *words))
        assert "No space left on device" in said
        assert ran == []

    def test_directory_in_use(
        self,
        tree: Path,
        ran: list[sq.Queue],
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
    ) -> None:
        qdir = _saved(tmp_path)
        before = (qdir / queue_base.STATE).read_bytes()
        words = ["sanity", "--queue-dir", str(qdir)]
        said = _refused(capsys, _plan(tree, *words))
        assert f"{qdir} already holds a queue; continue it with" in said
        assert ran == [] and (qdir / queue_base.STATE).read_bytes() == before

    def test_machines_in_the_way(
        self,
        tree: Path,
        ran: list[sq.Queue],
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        monkeypatch.setattr(queue_ops.Ops, "exists", lambda *a: True)
        qdir = tmp_path / "q"
        words = ["--prefix", "mine", "--max-vms", "2", "--queue-dir", str(qdir)]
        said = _refused(capsys, _plan(tree, "sanity", *words))
        assert "VM or cluster mine1 exists already; give another" in said
        assert "(mine1 mine2)" in said
        assert ran == [] and not (qdir / queue_base.STATE).exists()


class TestPlan:
    def test_full_and_review_add_their_suites(
        self,
        tree: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            suite_plan, "full_suites", lambda zfs: ["sanity", "sanityn"]
        )
        monkeypatch.setattr(suite_plan, "review_suites", lambda zfs: ["sanity"])
        full = _dry(capsys, tree, "replay-single", "--full")
        assert [j["suite"] for j in full["jobs"]] == [
            "replay-single",
            "sanity",
            "sanityn",
        ]
        review = _dry(capsys, tree, "--review")
        assert [j["suite"] for j in review["jobs"]] == ["sanity"]

        def broken(zfs: bool) -> list[str]:
            raise suite_plan.PlanError("no list")

        monkeypatch.setattr(suite_plan, "full_suites", broken)
        assert "no list" in _refused(capsys, _plan(tree, "--full"))

    def test_split_key_brings_its_file(
        self,
        tree: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        (tmp_path / "cluster-subsets.json").write_text(
            json.dumps({"sanity": {"single": ["1", "2"], "cluster": []}})
        )
        monkeypatch.setattr(suite_plan, "SUITE_DATA", tmp_path)
        args = _plan(
            tree, "--dry-run", "--json", "sanity", "--subtests-key", "split"
        )
        assert queue_command.cmd_suite_queue(args) == 0
        out, err = capsys.readouterr()
        plan = json.loads(out)
        assert {j["shape"]: j["tests"] for j in plan["jobs"]} == {
            "single": ["1", "2"],
            "cluster": ["3"],
        }
        assert plan["unclassified"] == {"sanity": ["3"]}
        assert "note: sanity: 1 subtests in no list of " in err
        assert err.count("run on the cluster\n") == 1
        args.verbose = True
        assert queue_command.cmd_suite_queue(args) == 0
        assert "run on the cluster: 3\n" in capsys.readouterr().err

    def test_suite_that_cannot_be_listed(
        self,
        tmp_path: Path,
        ran: list[sq.Queue],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Its subtests' files cannot be read: the suite is reported as
        failed, and the others run."""
        tree = _tree(tmp_path, {**SCRIPTS, "broken.sh": "complete_test 0\n"})
        bad = tree / "lustre" / "tests" / "broken.d" / "test_1.ltsh"
        bad.parent.mkdir()
        bad.write_bytes(b"\xff\xfe")
        args = _plan(tree, "--dry-run", "--json", "sanity", "broken")
        assert queue_command.cmd_suite_queue(args) == 1
        plan = json.loads(capsys.readouterr().out)
        assert [j["suite"] for j in plan["jobs"]] == ["sanity"]
        (row,) = plan["excluded"]
        assert (row["suite"], row["subtest"], row["status"]) == (
            "broken",
            "(suite)",
            "FAIL",
        )
        args = _plan(
            tree, "sanity", "broken", "--queue-dir", str(tmp_path / "q")
        )
        assert queue_command.cmd_suite_queue(args) == 7
        rows = json.loads((tmp_path / "q/pre-run-results.json").read_text())
        assert rows == plan["excluded"]

    def test_must_run_that_a_header_error_keeps_out(
        self, tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Not refused as a --must-run nothing plans: the plan already
        reports it as failed."""
        bad = tree / "lustre" / "tests" / "sanity.d" / "test_9.ltsh"
        bad.parent.mkdir()
        bad.write_bytes(b"\xff\xfe")
        args = _plan(
            *(tree, "--dry-run", "--json", "sanity", "sanityn"),
            *("--must-run", "sanity=2"),
        )
        assert queue_command.cmd_suite_queue(args) == 1
        plan = json.loads(capsys.readouterr().out)
        assert [j["suite"] for j in plan["jobs"]] == ["sanityn"]
        assert {(e["subtest"], e["status"]) for e in plan["excluded"]} == {
            (t, "FAIL") for t in ("1", "2", "3")
        }
        assert [m["name"] for m in plan["must_run"]["not_planned"]] == ["2"]

    def test_random_order(
        self, tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        plan = _dry(capsys, tree, "sanity", "--random-seed", "5")
        assert plan["config"]["random_order"]["seed"] == 5
        (job,) = plan["jobs"]
        assert sorted(job["order"]) == ["1", "2", "3"]
        assert "order" not in _dry(capsys, tree, "sanity")["jobs"][0]

    def test_timewarp_rates_count_once_the_shapes_are_known(
        self,
        tree: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Which shapes can run under timewarp is known only from a plan,
        so with rates on record the jobs are cut a second time."""
        shapes = ["single"]

        def eligible(cfg: dict[str, Any], jobs: list[Job]) -> None:
            cfg["timewarp_shapes"] = shapes

        monkeypatch.setattr(queue_plan, "plan_timewarp", eligible)
        monkeypatch.setattr(
            sq.Queue,
            "timewarp_key",
            lambda self, suite, shape, vcpus: f"s|{suite}",
        )

        def factors(*suites: str) -> dict[str, Any]:
            # A --chunk-minutes of the user's is cut to only once more.
            words = [*suites, "--timewarp", "--chunk-minutes", "45"]
            jobs = _dry(capsys, tree, *words)["jobs"]
            return {j["suite"]: j.get("wall_factor") for j in jobs}

        assert factors("sanity") == {"sanity": None}
        suite_plan.TimingStore().record_timewarp_rate("s|other", 0.5)
        assert factors("sanity", "sanityn@pi", "replay-single@cluster") == {
            "sanity": 0.5,
            "sanityn": None,
            "replay-single": None,
        }
        # No shape can: a cluster's times are never scaled.
        shapes.clear()
        assert factors("sanity@cluster") == {"sanity": None}

    def test_dial_says_what_it_left_out(
        self,
        tree: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        values = {"sanity": {"1": 9.0, "2": 0.1, "3": 0.1}}
        monkeypatch.setattr(
            suite_plan, "dial_values", lambda fs: (values, "fixture")
        )
        table = tmp_path / "table.tsv"
        words = ["sanity", "--dial", "70", "--dial-table", str(table)]
        plan = _dry(capsys, tree, *words)
        (job,) = plan["jobs"]
        left = [e["subtest"] for e in plan["excluded"]]
        assert "1" in job["tests"] and left
        assert sorted(job["tests"] + left) == ["1", "2", "3"]
        assert {e["reason"] for e in plan["excluded"]} == {
            "left out by the dial"
        }
        assert plan["dial"]["table"] == str(table) and table.is_file()

    def test_no_ci_leaves_cis_times_out(
        self,
        tree: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            suite_plan, "ci_means", lambda suite: dict.fromkeys("123", 500.0)
        )
        args = _parse(
            *("--lustre-tree", str(tree), "--dry-run", "--json"),
            *("--chunk-minutes", "40", "sanity"),
        )
        assert queue_command.cmd_suite_queue(args) == 0
        (known,) = json.loads(capsys.readouterr().out)["jobs"]
        (without,) = _dry(capsys, tree, "sanity")["jobs"]
        assert known["est"] > 5 * without["est"]

    def test_shared_key_note_is_not_for_a_shape_with_keys(
        self,
        tree: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A shape the user gave shared keys is taken at its word."""
        monkeypatch.setitem(
            suite_shape.SUBTEST_NEEDS, "sanity", {"2": suite_shape.SSK}
        )
        monkeypatch.setattr(
            queue_plan, "ssk_shape_problem", lambda *a: "no keys"
        )
        note = "note: 1 shared key subtests will skip, no keys\n"
        assert (
            queue_command.cmd_suite_queue(_plan(tree, "--dry-run", "sanity"))
            == 0
        )
        assert note in capsys.readouterr().err
        args = _plan(
            *(tree, "--dry-run", "sanity@keys"),
            *("--shape", "keys=cluster:ssk=1"),
        )
        assert queue_command.cmd_suite_queue(args) == 0
        assert "shared key" not in capsys.readouterr().err

    def test_nested_suite_run_whole(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        tree = _tree(tmp_path, {**SCRIPTS, "dne_sanity.sh": DNE})
        args = _plan(tree, "--dry-run", "--json", "dne_sanity")
        assert queue_command.cmd_suite_queue(args) == 0
        out, err = capsys.readouterr()
        ((test, why),) = json.loads(out)["config"]["nested_whole"].items()
        assert test == "dne_sanity sanity" and "background" in why
        assert f"note: {test} {why}\n" in err

    def test_interop_role_on_a_node_of_its_own(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        tree = _tree(tmp_path, SCRIPTS)
        server = _tree(tmp_path / "server", SCRIPTS)
        words = ["sanity", "--server-tree", f"mds={server}"]
        plan = _dry(capsys, tree, *words)
        assert {j["kind"] for j in plan["jobs"]} == {"cluster"}
        shape = ["--shape", "one=cluster:servers=combined"]
        words = ["sanity@one", *words[1:], *shape]
        said = _refused(capsys, _plan(tree, *words))
        assert "shape one has no mds of its own" in said
        words = ["sanity@single", "--server-tree", str(server)]
        said = _refused(capsys, _plan(tree, *words))
        assert "--server-tree runs on clusters; shape single is" in said


class TestStart:
    def test_what_is_on_disk_when_the_runner_starts(
        self,
        tree: Path,
        ran: list[sq.Queue],
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        monkeypatch.setattr(
            queue_plan,
            "plan_forks",
            lambda jobs, cfg, check=None: "forks: some",
        )
        qdir = tmp_path / "q"
        args = _plan(
            *(tree, "sanity", "--must-run", "sanity=2"),
            *("--queue-dir", str(qdir)),
        )
        assert queue_command.cmd_suite_queue(args) == 7
        state = json.loads((qdir / queue_base.STATE).read_text())
        assert list(state) == [
            *("version", "config", "jobs", "vms", "schedule"),
            *("started", "finished", "must_run"),
        ]
        assert state["config"]["owner"] == f"suite-queue:{qdir}"
        assert [m["subtest"] for m in state["must_run"]["subtests"]] == ["2"]
        assert state["finished"] is None and state["vms"] == []
        log = [x[9:] for x in (qdir / queue_base.LOG).read_text().splitlines()]
        assert log == [f"queue in {qdir}", "forks: some"]
        assert not (qdir / "pre-run-results.json").exists()
        out = capsys.readouterr().out
        assert out.index("sanity") < out.index(f"queue in {qdir}")
        assert [j.as_dict() for j in ran[0].jobs()] == state["jobs"]

    def test_json_prints_no_plan(
        self,
        tree: Path,
        ran: list[sq.Queue],
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
    ) -> None:
        args = _plan(
            tree, "sanity", "--json", "--queue-dir", str(tmp_path / "q")
        )
        assert queue_command.cmd_suite_queue(args) == 7
        assert capsys.readouterr().out == ""

    def test_fork_note_of_a_dry_run(
        self,
        tree: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A dry run says it on stderr; it asks the host once, however
        often the jobs are cut."""
        asked: list[int] = []

        def problem() -> str:
            asked.append(1)
            return "no KVM"

        monkeypatch.setattr(suite_fork, "host_problem", problem)
        monkeypatch.setattr(
            queue_plan,
            "plan_forks",
            lambda jobs, cfg, check=None: f"off: {check()}",
        )
        assert (
            queue_command.cmd_suite_queue(_plan(tree, "sanity", "--dry-run"))
            == 0
        )
        out, err = capsys.readouterr()
        assert "off: no KVM\n" in err and "off:" not in out
        assert asked == [1]
        args = _plan(tree, "sanity", "--dry-run", "--no-fork")
        assert queue_command.cmd_suite_queue(args) == 0
        assert asked == [1]


class TestHosts:
    """--host: the plan is shared out, and queue_hosts runs it."""

    @pytest.fixture(autouse=True)
    def _hosts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            queue_hosts, "probe", lambda h, cfg, jobs: dict(_REPORT)
        )
        monkeypatch.setattr(
            queue_hosts.bisect_hosts, "check_controller", lambda hosts: None
        )

    WORDS = ("sanity", "sanityn", "--host", "a", "--host", "b")

    def test_dry_run(
        self, tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        plan = _dry(capsys, tree, *self.WORDS)
        assert "schedule" not in plan
        shared = [i for h in plan["hosts"].values() for i in h["jobs"]]
        assert set(plan["hosts"]) == {"a", "b"}
        assert sorted(shared) == sorted(j["id"] for j in plan["jobs"])
        assert (
            queue_command.cmd_suite_queue(_plan(tree, "--dry-run", *self.WORDS))
            == 0
        )
        out = capsys.readouterr().out
        assert "host a: 1 jobs" in out and "host b: 1 jobs" in out
        assert "expected finish" not in out

    @pytest.mark.parametrize("as_json", [False, True])
    def test_start(
        self,
        as_json: bool,
        tree: Path,
        ran: list[sq.Queue],
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        calls: list[tuple[Any, ...]] = []

        def start(*a: Any) -> int:
            calls.append(a)
            return 9

        def here(*a: Any) -> None:
            raise AssertionError("this host's machines are not asked for")

        monkeypatch.setattr(queue_hosts, "start", start)
        monkeypatch.setattr(queue_command, "check_variants", here)
        monkeypatch.setattr(queue_command, "check_rdma", here)
        monkeypatch.setattr(mem_snapshot, "host_problems", lambda: here())
        qdir = tmp_path / "q"
        words = [*self.WORDS, "--snapshots", "--queue-dir", str(qdir)]
        args = _plan(tree, *words, *(["--json"] if as_json else []))
        assert queue_command.cmd_suite_queue(args) == 9
        ((shares, found, state, where, use_json),) = calls
        assert [s.host.name for s in shares] == ["a", "b"] == list(found)
        assert (where, use_json) == (qdir, as_json)
        assert "schedule" not in state and state["vms"] == []
        # queue_hosts writes the state, and runs the queue.
        assert ran == [] and list(qdir.iterdir()) == []
        assert ("host a: 1 jobs" in capsys.readouterr().out) is not as_json
