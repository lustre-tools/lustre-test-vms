"""The check after a mount, in the shell that runs on a node."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from ltvm_pkg import mount_check, real_nids
from ltvm_pkg.mount_check import Answer

REAL = '      2 current_connection: "10.0.0.1@tcp"'
LO = '      1 current_connection: "0@lo"'


def node(
    bin_dir: Path, mounts: str = "3 1", dist: str = "0", imports: str = REAL
) -> str:
    """A PATH with the programs that read the node's state."""
    bin_dir.mkdir()
    for name, body in {
        "awk": f"echo '{mounts}'",
        "lctl": f"echo '{imports}'",
        "cat": f"case $1 in /sys/*) [ -z '{dist}' ] || echo '{dist}';; "
        '*) exec /bin/cat "$@";; esac',
    }.items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_dir / name).chmod(0o755)
    return f"{bin_dir}:/usr/bin:/bin"


def ask(script: str, path: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", script],
        env={"PATH": path},
        capture_output=True,
        text=True,
        timeout=20,
    )


@pytest.mark.parametrize(
    ("mounts", "dist", "imports", "problem"),
    [
        ("3 1", "0", REAL, ""),
        # One left on 0@lo is a mount that tests the wrong path.
        ("3 1", "0", f"{REAL}\n{LO}", "still connects over 0@lo"),
        # Nothing read back proves nothing.
        ("3 1", "0", "", "no import is connected"),
        ("0 1", "0", '1 current_connection: "<none>"', "no import is conn"),
        # An OST's node has no traffic to itself, so only this shows it.
        ("2 0", "1", REAL, f"LNet loaded without {real_nids.CONF}"),
        # A failover partner that waits, its modules loaded or not.
        ("0 0", "0", "", ""),
        ("0 0", "", "", ""),
        ("0 0", "1", "", "LNet loaded without"),
        ("0 0", "0", LO, "still connects over 0@lo"),
    ],
)
def test_real_nids(
    tmp_path: Path, mounts: str, dist: str, imports: str, problem: str
) -> None:
    path = node(tmp_path / "bin", mounts, dist, imports)
    answer = mount_check.read(ask(mount_check.script(True), path).stdout)
    assert answer is not None
    assert [answer.targets, answer.clients] == [*map(int, mounts.split())]
    assert len(answer.problems) == bool(problem)
    assert problem in "".join(answer.problems)
    # Nobody asked.
    answer = mount_check.read(ask(mount_check.script(False), path).stdout)
    assert answer is not None and not answer.problems


def test_it_counts_what_is_mounted(tmp_path: Path) -> None:
    (tmp_path / "mounts").write_text(
        "/dev/vda1 / xfs rw 0 0\n"
        "/dev/mapper/mds1_flakey /mnt/lustre-mds1 lustre ro 0 0\n"
        "/dev/mapper/ost1_flakey /mnt/lustre-ost1 lustre_tgt ro 0 0\n"
        "10.0.0.1@tcp:10.0.0.2@tcp:/lustre /mnt/lustre lustre rw 0 0\n"
    )
    script = mount_check.script(False).replace(
        "/proc/mounts", str(tmp_path / "mounts")
    )
    assert mount_check.read(ask(script, "/usr/bin:/bin").stdout) == Answer(
        2, 1, []
    )


@pytest.mark.parametrize(
    ("text", "answer"),
    [
        ("mounts 3 1\nltvm: asked\n", Answer(3, 1, [])),
        ("Welcome back\nmounts 3 1\nltvm: asked\ndropped", Answer(3, 1, [])),
        # The connection was lost before the end.
        ("mounts 3 1\n", None),
        ("mounts 3 1\nltvm: problem: LNet", None),
        ("bad data\nltvm: asked\n", None),
        ("mounts 3\nltvm: asked\n", None),
        ("", None),
    ],
)
def test_only_a_whole_answer_counts(text: str, answer: Answer | None) -> None:
    assert mount_check.read(text) == answer


@pytest.mark.parametrize(
    ("sync", "says"),
    [
        ("true", ""),
        ("sleep 9", "not done in 1s"),
        ("echo sync: I/O error >&2; false", "sync: I/O error"),
    ],
)
def test_a_slow_disk_does_not_hide_the_answer(
    tmp_path: Path, sync: str, says: str
) -> None:
    """Regression: the counts were lost with a sync that took more than a
    minute, and a good mount was called a failed one."""
    path = node(tmp_path / "bin")
    drop = (
        mount_check.TRY_DROP_PAGE_CACHE.replace("-rt 30", "-rt 1")
        .replace("in 30s", "in 1s")
        .replace("/proc/sys/vm/drop_caches", str(tmp_path / "drop"))
    )
    began = time.monotonic()
    r = ask(f"sync() {{ {sync}; }}\n{mount_check.script(True)}{drop}", path)
    # It ends although the sync goes on, as ssh waits for open files.
    assert time.monotonic() - began < 8
    assert mount_check.read(r.stdout) == Answer(3, 1, [])
    assert r.stderr.strip() == says
    assert bool(r.returncode) is bool(says)
