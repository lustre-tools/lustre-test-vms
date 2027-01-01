"""--real-nids: a node's own traffic through its LND, not 0@lo."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    queue_command,
    queue_ops,
    real_nids,
    run_record,
    suite_run,
)
from ltvm_pkg import suite_queue as sq
from ltvm_pkg.queue_job import Job
from ltvm_pkg.vm_state import ClusterInfo
from tests.test_mount_check import LO, node
from tests.test_suite_run import (  # noqa: F401  (vm_target is a fixture)
    FakeGuest,
    _run_args,
    vm_target,
)

LIBDIR = "/usr/lib64/lustre"


def _script(**kw: Any) -> str:
    return suite_run.run_script(
        "r", LIBDIR, "sanity", suite_run.RunOptions(**kw)
    )


def test_writes_and_removes_the_options_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf = tmp_path / "ltvm-real-nids.conf"
    monkeypatch.setattr(real_nids, "CONF", str(conf))
    on = subprocess.run(["bash", "-c", real_nids.write_command(True)])
    assert on.returncode == 0
    assert conf.read_text() == "options lnet local_nid_dist_zero=0\n"
    off = subprocess.run(["bash", "-c", real_nids.write_command(False)])
    assert off.returncode == 0 and not conf.exists()


@pytest.mark.parametrize("asked", [True, False])
def test_every_node_gets_or_loses_the_option(
    vm_target: suite_run.SuiteTarget,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    asked: bool,
) -> None:
    vm_target.nodes = ["co1-single", "co1-oss"]
    guest = FakeGuest()
    monkeypatch.setattr(suite_run, "_ssh", guest)
    monkeypatch.setattr(
        suite_run.vm_claim, "require_all", lambda vms, verb: None
    )
    assert suite_run.cmd_suite_run(_run_args(real_nids=asked)) == 0
    boot = [
        c for _, c, _ in guest.calls if c.endswith(f"cat {suite_run.BOOT_ID}")
    ]
    assert len(boot) == 2
    assert all(real_nids.write_command(asked) in c for c in boot)
    stdin = guest.calls[-1][2]
    assert stdin is not None
    assert (suite_run.REAL_NIDS_MARK in stdin.splitlines()) is asked


class _Nodes(FakeGuest):
    """Guests of which *on* have real NIDs on."""

    def __init__(self, *on: str) -> None:
        super().__init__()
        self.on = on
        # What to answer a command on a node with, by a part of it.
        self.fails: dict[tuple[str, str], Any] = {}

    def __call__(
        self, node: str, command: str, **kw: Any
    ) -> subprocess.CompletedProcess:
        r = super().__call__(node, command, **kw)
        for (name, part), (rc, err) in self.fails.items():
            if name == node and part in command:
                return subprocess.CompletedProcess([], rc, "", err)
        if command.endswith(f"cat {suite_run.BOOT_ID}"):
            r.stdout = f"boot-{node}\n"
        elif command == real_nids.READ:
            r.stdout = f"{real_nids.SAID}\n" if node in self.on else ""
        return r


@pytest.fixture
def three(
    vm_target: suite_run.SuiteTarget,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> _Nodes:
    """The guests of a run on three nodes."""
    vm_target.nodes = ["co1-single", "co1-oss", "co1-cli"]
    guest = _Nodes()
    monkeypatch.setattr(suite_run, "_ssh", guest)
    monkeypatch.setattr(
        suite_run.vm_claim, "require_all", lambda vms, verb: None
    )
    return guest


@pytest.mark.parametrize(
    ("on", "lacking"),
    [
        ([], ""),
        (["co1-single", "co1-oss", "co1-cli"], ""),
        # One that was made again has lost it.
        (["co1-oss"], "co1-cli, co1-single"),
    ],
)
def test_a_run_without_the_option_follows_the_nodes(
    three: _Nodes,
    capsys: pytest.CaptureFixture[str],
    on: list[str],
    lacking: str,
) -> None:
    """It used to turn a setting off that a mount had turned on.  The
    run's record then says what the nodes did, not what was typed."""
    three.on = tuple(on)
    assert suite_run.cmd_suite_run(_run_args()) == 0
    write = real_nids.write_command(bool(on))
    assert [n for n, c, _ in three.calls if write in c] == [
        "co1-single",
        "co1-oss",
        "co1-cli",
    ]
    _, launch, script = three.calls[-1]
    assert script is not None
    assert "co1-oss=boot-co1-oss" in launch
    assert (suite_run.REAL_NIDS_MARK in script.splitlines()) is bool(on)
    assert ("/real-nids kept" in script) is bool(on)
    err = capsys.readouterr().err
    assert (real_nids.KEPT in err) is bool(on)
    assert (f"{lacking} did not have them on" in err) is bool(lacking)


def test_a_node_that_does_not_say_is_not_one_without(
    three: _Nodes, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression: one missed answer, and the run tested 0@lo and looked
    like any other.  Nothing is changed by then, clients and all."""
    three.fails = {("co1-oss", real_nids.READ): (255, "ssh: no route")}
    with pytest.raises(SystemExit):
        suite_run.cmd_suite_run(_run_args())
    assert "co1-oss: cannot read" in capsys.readouterr().err
    sent = {c for _, c, _ in three.calls if "printf 'node" not in c}
    assert sent == {real_nids.READ}


@pytest.mark.parametrize("asked", [True, False])
@pytest.mark.parametrize("rc", [255, real_nids.CANNOT_WRITE])
def test_a_node_that_cannot_change_it_stops_the_run(
    three: _Nodes, capsys: pytest.CaptureFixture[str], asked: bool, rc: int
) -> None:
    write = real_nids.write_command(asked)
    three.fails = {("co1-oss", write): (rc, "Read-only file system")}
    with pytest.raises(SystemExit):
        suite_run.cmd_suite_run(_run_args(real_nids=asked))
    err = capsys.readouterr().err
    assert "co1-oss: " in err and "Read-only file system" in err
    assert not any(stdin for _, _, stdin in three.calls)


@pytest.mark.parametrize("on", [True, False])
def test_a_failed_change_shows_whatever_follows(
    tmp_path: Path, on: bool
) -> None:
    # Neither `>` nor `rm -f` can do it to a directory.
    change = real_nids.write_command(on).replace(real_nids.CONF, str(tmp_path))
    r = subprocess.run(["bash", "-c", f"{change}; true"], capture_output=True)
    assert r.returncode == real_nids.CANNOT_WRITE


@pytest.mark.parametrize("asked", [True, False])
def test_one_node_of_a_cluster_does_not_take_it(
    three: _Nodes, capsys: pytest.CaptureFixture[str], asked: bool
) -> None:
    """The others would not have it, or would keep it."""
    nodes = [
        {"name": "co1-single", "roles": ["mgs", "mds", "oss"]},
        {"name": "co1-cli", "roles": ["client"]},
    ]
    ClusterInfo("co1", nodes).save()
    with pytest.raises(SystemExit):
        suite_run.cmd_suite_run(_run_args(real_nids=asked))
    assert "give it with co1" in capsys.readouterr().err
    assert not any("lustre" in c or "modprobe" in c for _, c, _ in three.calls)
    assert suite_run.cmd_suite_run(_run_args()) == 0


@pytest.mark.parametrize("kept", [True, False])
def test_the_error_of_a_kept_setting_says_where_it_is_from(
    tmp_path: Path, kept: bool
) -> None:
    (tmp_path / "hook").write_text(suite_run.REAL_NIDS_HOOK)
    fake = (
        "comma_list() { echo x; }; all_nodes() { :; }; "
        'do_nodes() { bash -c "$2"; }'
    )
    how = "kept" if kept else "given"
    r = subprocess.run(
        ["bash", "-ec", f"{fake}; . ./hook ./out {how}"],
        cwd=tmp_path,
        env={"PATH": node(tmp_path / "bin", imports=LO)},
        capture_output=True,
        text=True,
    )
    assert r.returncode == 1
    assert "Gerrit 73312" in r.stderr
    assert (real_nids.KEPT in r.stderr) is kept


@pytest.mark.parametrize(
    ("nodes", "rc", "says"),
    [
        ("a b", 0, ""),
        ("a b lost", 1, "not every node of a,b,lost answered"),
        ("a b cut", 1, "not every node of a,b,cut answered"),
    ],
)
def test_every_node_has_to_answer(
    tmp_path: Path, nodes: str, rc: int, says: str
) -> None:
    """Regression: one good node was enough, whatever became of the
    others."""
    (tmp_path / "hook").write_text(suite_run.REAL_NIDS_HOOK)
    fake = """
    comma_list() { echo "$*" | tr " " ","; }
    all_nodes() { echo $NODES; }
    do_nodes() {
        for n in ${1//,/ }; do case $n in
            lost) echo "pdsh@a: lost: ssh exited with exit code 255" >&2;;
            cut) echo "mounts 1 0";;
            *) HOSTNAME=$n bash -c "$2";;
        esac; done; return 1
    }"""
    r = subprocess.run(
        ["bash", "-c", f"set -e\n{fake}\n. ./hook ./out given; echo suite"],
        cwd=tmp_path,
        env={"PATH": node(tmp_path / "bin"), "NODES": nodes},
        capture_output=True,
        text=True,
    )
    assert (r.returncode, r.stdout) == (rc, "" if rc else "suite\n"), r.stderr
    assert says in r.stderr
    out = (tmp_path / "out").read_text().splitlines()
    assert {"a: mounts 3 1", "b: ltvm: asked"} <= set(out)
    if "lost" in nodes:
        assert "lost: ssh exited" in r.stderr


def test_timewarp_sets_it_in_the_run_script() -> None:
    script = _script(timewarp=True, real_nids=True)
    assert real_nids.write_command(True) in script.splitlines()
    script = _script(timewarp=True)
    assert real_nids.write_command(False) in script.splitlines()


@pytest.mark.parametrize(
    "imports, rc",
    [
        ('35 current_connection: "10.0.0.1@tcp"', 0),
        ('35 current_connection: "10.0.0.1@o2ib"', 0),
        # One import left on 0@lo is a run that tests the wrong path.
        (
            '34 current_connection: "10.0.0.1@tcp"\n'
            '1 current_connection: "0@lo"',
            1,
        ),
        # Nothing read back proves nothing.
        ("", 1),
    ],
)
@pytest.mark.parametrize("mode", [{}, {"reuse": True}, {"keep_mounted": True}])
def test_auster_stops_when_lustre_still_uses_lo(
    tmp_path: Path, imports: str, rc: int, mode: dict[str, bool]
) -> None:
    """The hook as run.sh installs it, in an auster with a fake cluster."""
    d = tmp_path / "run"
    d.mkdir()
    script = _script(real_nids=True, **mode).replace(
        suite_run.run_dir("r"), str(d)
    )
    # Only what builds the run's auster: the here-documents and the sed.
    lines = script.splitlines()
    first = next(i for i, x in enumerate(lines) if x.startswith(f"cat > {d}/"))
    last = next(i for i, x in enumerate(lines) if x.endswith(f"> {d}/auster"))
    (tmp_path / "auster").write_text(
        "set -e\n"
        "comma_list() { echo x; }\nall_nodes() { echo x; }\n"
        'do_nodes() { case $2 in *base64*) bash -c "$2";; esac; }\n'
        "setup_if_needed() { :; }\ncleanup_if_needed() { :; }\n"
        "setup_if_needed\n"
        "echo suite ran\n"
    )
    build = "\n".join(lines[first : last + 1])
    subprocess.run(["bash", "-c", build], cwd=tmp_path, check=True)
    (d / "exports.sh").write_text("")
    (d / "state.sh").write_text("")
    r = subprocess.run(
        ["bash", str(d / "auster")],
        cwd=tmp_path,
        env={"PATH": node(tmp_path / "bin", imports=imports)},
        capture_output=True,
        text=True,
    )
    assert r.returncode == rc, r.stderr
    assert ("suite ran" in r.stdout) is (rc == 0)
    assert ("--real-nids" in r.stderr) is (rc != 0)


def test_an_auster_the_check_does_not_fit_stops_the_run() -> None:
    script = _script(real_nids=True)
    assert "cannot install the --real-nids check" in script
    assert "real-nids.sh" not in _script()


def test_its_runs_are_not_learned_but_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "run.sh").write_text(_script(real_nids=True))

    def boom(*a: Any, **kw: Any) -> None:
        raise AssertionError("parsed a --real-nids run")

    monkeypatch.setattr(suite_run, "_results_files", boom)
    assert suite_run.learn(tmp_path, {"kind": "single"}) == 0
    # A record from before the option compares as a run without it.
    old: dict[str, Any] = {}
    assert not any(
        "real_nids" in str(x)
        for x in run_record.diff(old, {"real_nids": False})
    )
    assert any(
        "real_nids" in str(x) for x in run_record.diff(old, {"real_nids": True})
    )


@pytest.mark.parametrize(
    ("words", "asked"),
    [
        ([], None),
        (["--real-nids"], True),
        # As the queue.json of an older ltvm has it when it was not given.
        (["--no-real-nids"], False),
    ],
)
def test_queue_keeps_it_and_passes_it_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    words: list[str],
    asked: bool | None,
) -> None:
    from tests.test_parser_coverage import ltvm
    from tests.test_suite_plan import _script as suite_script
    from tests.test_suite_plan import _tree

    tree = _tree(tmp_path, {"sanity.sh": suite_script(["1"])})
    argv = ["suite", "queue", "sanity", "--lustre-tree", str(tree), *words]
    cfg = queue_command.config_from_args(ltvm.build_parser().parse_args(argv))
    # --resume reads the config back from queue.json.
    cfg = json.loads(json.dumps(cfg))
    got: list[dict[str, Any]] = []
    monkeypatch.setattr(
        sq.suite_run,
        "start",
        lambda t, rid, suite, options: got.append(vars(options)),
    )
    ops = queue_ops.Ops(cfg, tmp_path)
    job = Job(id="1", suite="sanity", tests=None)
    ops.start("tt-q1", job, "sanity.1")
    assert got[0]["real_nids"] is asked
