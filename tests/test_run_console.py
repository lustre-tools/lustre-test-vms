"""Each run's part of a VM's serial console (run_console)."""

from __future__ import annotations

import errno
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import remote_host, run_console, suite_run
from ltvm_pkg.vm_state import VMInfo

RUN = "sanity-20261231-120000"


def note(run_id: str = RUN) -> bytes:
    return f"[   61.250000] ltvm: suite run {run_id}\r\n".encode()


def vm(name: str = "co1-single", log: bytes = b"", **kw: Any) -> VMInfo:
    info = VMInfo(name, ip="192.0.2.5", **kw)
    info.save()
    info.log_path.write_bytes(log)
    return info


def append(info: VMInfo, data: bytes) -> None:
    with open(info.log_path, "ab") as f:
        f.write(data)


def saved(dest: Path, node: str = "co1-single") -> bytes:
    return (dest / f"console.{node}.log").read_bytes()


class TestMarked:
    def test_only_what_was_printed_since_the_mark(self, tmp_path: Path) -> None:
        info = vm(log=b"boot\nthe run before\n" * 100)
        marks = run_console.mark(["co1-single"])
        append(info, note() + b"a\nKernel panic - not syncing: LBUG\nLinux v")
        rec = run_console.save(["co1-single"], tmp_path, RUN, marks)
        text = note() + b"a\nKernel panic - not syncing: LBUG\nLinux v"
        assert saved(tmp_path) == text
        assert rec == {
            "co1-single": {
                "file": "console.co1-single.log",
                "hostname": "co1-single",
                "from": "launch",
                "bytes": len(text),
            }
        }
        assert run_console.load(tmp_path) == rec
        # The marks survive queue.json, which --resume reads them from.
        assert json.loads(json.dumps(marks)) == marks

    @pytest.mark.parametrize("grown", [b"short\n", b"other boot\n" * 1000])
    def test_a_log_started_again_is_taken_whole(
        self, tmp_path: Path, grown: bytes
    ) -> None:
        """QEMU truncates the log it opens, and the new one may be past
        the mark by the time the run ends."""
        info = vm(log=b"boot\nthe run before\n" * 100)
        marks = run_console.mark(["co1-single"])
        info.log_path.write_bytes(grown)
        rec = run_console.save(["co1-single"], tmp_path, RUN, marks)
        assert saved(tmp_path) == grown
        assert rec["co1-single"]["from"] == "log start"
        assert rec["co1-single"]["restarted"] is True

    def test_past_the_cap_the_middle_goes_and_says_so(
        self, tmp_path: Path
    ) -> None:
        info = vm(log=b"boot\n")
        marks = run_console.mark(["co1-single"])
        append(info, b"HEAD" + b"x" * 5000 + b"LBUG at the end\n")
        rec = run_console.save(["co1-single"], tmp_path, RUN, marks, cap=1000)
        got = saved(tmp_path)
        left_out = 4 + 5000 + 16 - 1000
        assert got.startswith(b"HEAD") and got.endswith(b"LBUG at the end\n")
        line = f"\n[ltvm: {left_out} bytes of this console are left out here]\n"
        assert got.count(line.encode()) == 1
        assert len(got) == 1000 + len(line) == rec["co1-single"]["bytes"]
        assert rec["co1-single"]["left_out"] == left_out
        assert got[rec["co1-single"]["gap_at"] :].startswith(line.encode())

    def test_every_node_and_one_that_is_gone(self, tmp_path: Path) -> None:
        a, b = (
            vm("c-mds"),
            vm("c-oss", fork_ram="ram", fork_hostname="tmpl-oss"),
        )
        marks = run_console.mark(["c-mds", "c-oss", "c-gone"])
        assert set(marks) == {"c-mds", "c-oss"}
        append(a, b"mds\n")
        append(b, b"oss\n")
        rec = run_console.save(["c-mds", "c-oss", "c-gone"], tmp_path, RUN)
        assert "no 'ltvm: suite run" in rec["c-mds"]["error"]
        rec = run_console.save(
            ["c-mds", "c-oss", "c-gone"], tmp_path, RUN, marks
        )
        assert saved(tmp_path, "c-mds") == b"mds\n"
        assert rec["c-oss"]["hostname"] == "tmpl-oss"
        assert rec["c-gone"] == {"error": "VM 'c-gone' not found"}

    def test_a_full_disk_costs_the_console_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        info = vm()
        marks = run_console.mark(["co1-single"])
        append(info, b"text\n")

        def full(*a: Any) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(run_console, "_copy", full)
        rec = run_console.save(["co1-single"], tmp_path, RUN, marks)
        assert "No space left" in rec["co1-single"]["error"]
        assert [p.name for p in tmp_path.iterdir()] == ["console.json"]


class TestCollectedLater:
    """No mark: the run is found by the line its nodes printed."""

    def test_from_its_line_to_the_next_run(self, tmp_path: Path) -> None:
        vm(
            log=b"boot\n"
            + note(RUN + "2")
            + b"another\n"
            + note()
            + b"this one\n"
            + note("sanity-20261231-130000")
            + b"later\n"
        )
        rec = run_console.save(["co1-single"], tmp_path, RUN)
        assert saved(tmp_path) == note() + b"this one\n"
        assert rec["co1-single"]["from"] == "marker"

    def test_the_log_of_another_boot_is_not_the_runs(
        self, tmp_path: Path
    ) -> None:
        """And does not replace the copy an earlier collect made."""
        info = vm(log=note() + b"this one\n")
        first = run_console.save(["co1-single"], tmp_path, RUN)
        info.log_path.write_bytes(b"booted since\n")
        assert run_console.save(["co1-single"], tmp_path, RUN) == first
        assert saved(tmp_path) == note() + b"this one\n"
        other = run_console.save(["co1-single"], tmp_path / "new", RUN)
        assert set(other["co1-single"]) == {"error"}
        assert not (tmp_path / "new" / "console.co1-single.log").exists()

    def test_a_node_on_another_host(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vm("away", remote_host="h2")
        asked: list[Any] = []

        def run(host: str, args: list[str], **kw: Any) -> Any:
            asked.append((host, args[:3]))
            text = (b"boot\n" + note() + b"there\n").decode()
            return subprocess.CompletedProcess(args, 0, text, "")

        monkeypatch.setattr(remote_host, "run_host_ltvm", run)
        assert run_console.mark(["away"]) == {}
        run_console.save(["away"], tmp_path, RUN)
        assert saved(tmp_path, "away") == note() + b"there\n"
        assert asked == [("h2", ["vm", "console-log", "away"])]

        monkeypatch.setattr(
            remote_host,
            "run_host_ltvm",
            lambda *a, **kw: subprocess.CompletedProcess(a, 1, "", "no VM"),
        )
        rec = run_console.save(["away"], tmp_path / "new", RUN)
        assert rec["away"]["error"] == "h2: no VM"


def test_the_note_is_printed_by_every_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In the ssh start() already makes for the boot ids."""
    cmd = run_console.note_command(RUN).replace(
        "/dev/kmsg", str(tmp_path / "kmsg")
    )
    subprocess.run(["bash", "-c", f"set -e\n{cmd}"], check=True)
    assert (tmp_path / "kmsg").read_text() == f"<2>ltvm: suite run {RUN}\n"
    # A guest that cannot write it still runs its suite.
    denied = run_console.note_command(RUN).replace("/dev/kmsg", "/nowhere/x")
    assert subprocess.run(["bash", "-c", denied]).returncode == 0
    sent: list[str] = []

    def ssh(node: str, command: str, **kw: Any) -> Any:
        sent.append(command)
        return subprocess.CompletedProcess([], 0, "boot-id\n", "")

    monkeypatch.setattr(suite_run, "_ssh", ssh)
    suite_run.boot_ids(["a"], before=run_console.note_command(RUN))
    assert sent[0].splitlines()[0] == run_console.note_command(RUN)
