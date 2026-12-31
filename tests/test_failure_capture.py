"""What --full-results saves of a failed run (failure_capture)."""

from __future__ import annotations

import gzip
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import disk_floor, failure_capture, suite_capture, suite_run
from ltvm_pkg.suite_run import SuiteTarget, Unreachable

CLUSTER = SuiteTarget("cl", "cluster", "cl-c1", ["cl-c1", "cl-mds1", "cl-oss1"])


class Guests:
    """Nodes that answer the capture's ssh.  Nothing runs a node's
    commands here but the copy of a file: they include sysrq."""

    def __init__(self, tmp: Path) -> None:
        self.root = tmp / "guest"
        self.down: dict[str, str] = {}
        self.stuck: set[str] = set()
        self.commands: list[tuple[str, str]] = []

    def debug_log(self, run_id: str, name: str, size: int) -> None:
        path = self.root / run_id / "logs/d/t" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("0" * size)

    def ssh(self, node: str, command: str, **kw: Any) -> Any:
        self.commands.append((node, command))
        if node in self.down:
            return subprocess.CompletedProcess([], 255, "", self.down[node])
        run_dir = command.split()[1]
        names = sorted(
            p.relative_to(run_dir) for p in Path(run_dir).rglob("*.debug_log.*")
        )
        text = "".join(f"17986908{i:02}.5 {n}\n" for i, n in enumerate(names))
        return subprocess.CompletedProcess([], 0, text, "")

    def step(
        self, node: str, command: str, out: Path, timeout: float
    ) -> str | None:
        self.commands.append((node, command))
        assert 1 < timeout <= 600
        if node in self.down:
            out.touch()
            return f"ssh failed: {self.down[node]}"
        inner = command.partition("{ ")[2].partition("; }")[0]
        if any(x in command for x in self.stuck):
            out.write_bytes(gzip.compress(b"")[:20])
            return f"{node}: no answer in {timeout:.0f}s"
        if not inner.startswith("cat /"):
            command = command.replace(inner, f"echo 'of {node}'", 1)
            assert "sysrq" not in command.partition("; }")[0]
        with open(out, "wb") as f:
            r = subprocess.run(["bash", "-c", command], stdout=f, check=False)
        return None if r.returncode == 0 else f"rc={r.returncode}"


@pytest.fixture
def guests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Guests:
    g = Guests(tmp_path)
    monkeypatch.setattr(suite_run, "SUITE_ROOT", str(g.root))
    monkeypatch.setattr(suite_run, "_ssh", g.ssh)
    monkeypatch.setattr(suite_capture, "_step_file", g.step)
    return g


def text(path: Path) -> str:
    return gzip.decompress(path.read_bytes()).decode()


class TestFailedSubtests:
    def test_their_debug_logs_come_back_compressed(
        self, tmp_path: Path, guests: Guests
    ) -> None:
        for node in CLUSTER.nodes:
            guests.debug_log(
                "r1", f"sanity.test_1.debug_log.{node}.1.log", 9999
            )
        dest = tmp_path / "out"
        got = failure_capture.capture(CLUSTER, "r1", dest, stuck=False)
        assert got["missing"] == [] and len(got["files"]) == 3
        path = dest / "logs/d/t/sanity.test_1.debug_log.cl-mds1.1.log.gz"
        assert text(path) == "0" * 9999 and path.stat().st_size < 999
        assert json.loads((dest / "failure.json").read_text()) == got
        # A run that ended needs no look at its nodes.
        assert {n for n, _ in guests.commands} == {"cl-c1"}
        # Asked again, it copies nothing twice.
        again = failure_capture.capture(CLUSTER, "r1", dest, stuck=False)
        assert again["files"] == [] and again["missing"] == []

    def test_a_run_without_any(self, tmp_path: Path, guests: Guests) -> None:
        (guests.root / "r1").mkdir(parents=True)
        got = failure_capture.capture(
            CLUSTER, "r1", tmp_path / "o", stuck=False
        )
        assert got["files"] == got["missing"] == []
        assert not (tmp_path / "o" / "failure.json").exists()

    def test_the_cap_leaves_the_later_ones_and_says_so(
        self, tmp_path: Path, guests: Guests
    ) -> None:
        guests.debug_log("r1", "sanity.test_1.debug_log.a.1.log", 100)
        guests.debug_log("r1", "sanity.test_2.debug_log.a.2.log", 1 << 20)
        guests.debug_log("r1", "sanity.test_3.debug_log.a.3.log", 100)
        dest = tmp_path / "o"
        got = failure_capture.capture(
            CLUSTER, "r1", dest, stuck=False, cap=1000
        )
        assert [Path(f).name[:13] for f in got["files"]] == [
            "sanity.test_1",
            "sanity.test_3",
        ]
        (miss,) = got["missing"]
        assert miss["why"].startswith("1 of the failed subtests' logs not")
        assert not list(dest.rglob("sanity.test_2*"))

    def test_the_disk_floor_holds(
        self, tmp_path: Path, guests: Guests, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The results are on the filesystem of the VMs' disks here."""
        guests.debug_log("r1", "sanity.test_1.debug_log.a.1.log", 100)
        monkeypatch.setattr(disk_floor, "free_bytes", lambda p: 5 << 30)
        for floor, files in (("4G", 1), ("6G", 0)):
            got = failure_capture.capture(
                CLUSTER,
                "r1",
                tmp_path / floor,
                stuck=False,
                cfg={"disk_floor": floor},
            )
            assert len(got["files"]) == files
        assert "no disk space left" in got["missing"][0]["why"]


class TestStuckRun:
    def test_every_node_that_answers(
        self, tmp_path: Path, guests: Guests
    ) -> None:
        guests.down["cl-oss1"] = "Connection timed out"
        dest = tmp_path / "o"
        got = failure_capture.capture(CLUSTER, "r1", dest, stuck=True)
        for kind in failure_capture.KINDS:
            for node in ("cl-c1", "cl-mds1"):
                path = dest / "failure" / f"{kind}.{node}.log.gz"
                assert text(path) == f"of {node}\n"
        assert {(m["kind"], m["node"]) for m in got["missing"]} == {
            (k, "cl-oss1") for k in failure_capture.KINDS
        }
        assert all("timed out" in m["why"] for m in got["missing"])
        # One try is enough for a node that does not answer.
        assert len([n for n, _ in guests.commands if n == "cl-oss1"]) == 1
        assert not list((dest / "failure").glob("*cl-oss1*"))

    def test_the_debug_buffer_goes_before_the_task_dump(
        self, tmp_path: Path, guests: Guests
    ) -> None:
        failure_capture.capture(CLUSTER, "r1", tmp_path / "o", stuck=True)
        mine = [c for n, c in guests.commands if n == "cl-mds1"]
        assert "lctl dk" in mine[0] and "/proc/sysrq-trigger" in mine[2]
        for c in mine:
            subprocess.run(["bash", "-n", "-c", c], check=True)

    def test_one_step_that_hangs_costs_only_itself(
        self, tmp_path: Path, guests: Guests
    ) -> None:
        guests.stuck.add("lctl dk")
        got = failure_capture.capture(CLUSTER, "r1", tmp_path / "o", stuck=True)
        assert {m["kind"] for m in got["missing"]} == {"debug_log"}
        assert all("no answer in 60s" in m["why"] for m in got["missing"])
        assert len(got["files"]) == 3 * (len(failure_capture.KINDS) - 1)

    def test_a_node_that_rebooted_has_nothing_left(
        self, tmp_path: Path, guests: Guests
    ) -> None:
        got = failure_capture.capture(
            CLUSTER, "r1", tmp_path / "o", stuck=True, rebooted=["cl-mds1"]
        )
        assert "crashed" in got["missing"][0]["why"]
        assert not [n for n, _ in guests.commands if n == "cl-mds1"]

    def test_nothing_answers(
        self, tmp_path: Path, guests: Guests, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def gone(*a: Any, **kw: Any) -> Any:
            raise Unreachable("cl-c1: no answer in 60s")

        monkeypatch.setattr(suite_run, "_ssh", gone)
        monkeypatch.setattr(suite_capture, "_step_file", gone)
        got = failure_capture.capture(CLUSTER, "r1", tmp_path / "o", stuck=True)
        assert got["files"] == [] and got["missing"]

    def test_a_results_directory_that_cannot_be_written(
        self, tmp_path: Path, guests: Guests
    ) -> None:
        (tmp_path / "o").write_text("a file")
        got = failure_capture.capture(CLUSTER, "r1", tmp_path / "o", stuck=True)
        assert got["files"] == [] and got["missing"]
