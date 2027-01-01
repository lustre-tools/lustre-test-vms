"""--real-nids: a node's own traffic through its LND, not 0@lo."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import queue_command, queue_ops, run_record, suite_run
from ltvm_pkg import suite_queue as sq
from ltvm_pkg.queue_job import Job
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
    monkeypatch.setattr(suite_run, "REAL_NIDS_CONF", str(conf))
    on = subprocess.run(["bash", "-c", suite_run.real_nids_command(True)])
    assert on.returncode == 0
    assert conf.read_text() == "options lnet local_nid_dist_zero=0\n"
    off = subprocess.run(["bash", "-c", suite_run.real_nids_command(False)])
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
    assert all(suite_run.real_nids_command(asked) in c for c in boot)
    stdin = guest.calls[-1][2]
    assert stdin is not None
    assert (suite_run.REAL_NIDS_MARK in stdin.splitlines()) is asked


def test_timewarp_sets_it_in_the_run_script() -> None:
    script = _script(timewarp=True, real_nids=True)
    assert suite_run.real_nids_command(True) in script.splitlines()
    script = _script(timewarp=True)
    assert suite_run.real_nids_command(False) in script.splitlines()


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
        f"do_nodes() {{ case $2 in *lctl*) cat {tmp_path}/imports;; esac; }}\n"
        "setup_if_needed() { :; }\ncleanup_if_needed() { :; }\n"
        "setup_if_needed\n"
        "echo suite ran\n"
    )
    (tmp_path / "imports").write_text(imports + "\n")
    build = "\n".join(lines[first : last + 1])
    subprocess.run(["bash", "-c", build], cwd=tmp_path, check=True)
    (d / "exports.sh").write_text("")
    (d / "state.sh").write_text("")
    r = subprocess.run(
        ["bash", str(d / "auster")],
        cwd=tmp_path,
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


def test_queue_keeps_it_and_passes_it_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_parser_coverage import ltvm
    from tests.test_suite_plan import _script as suite_script
    from tests.test_suite_plan import _tree

    tree = _tree(tmp_path, {"sanity.sh": suite_script(["1"])})
    argv = ["suite", "queue", "sanity", "--lustre-tree", str(tree)]
    parse = ltvm.build_parser().parse_args
    assert queue_command.config_from_args(parse(argv))["real_nids"] is False
    cfg = queue_command.config_from_args(parse([*argv, "--real-nids"]))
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
    assert got[0]["real_nids"] is True
