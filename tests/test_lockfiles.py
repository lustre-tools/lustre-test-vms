"""lockfiles: files a process holds the lock on while it lives, and the
directory every user of the host shares for them."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from ltvm_pkg import disk_reserve, lockfiles

_ROOT = Path(__file__).parent.parent


@contextmanager
def _process(code: str, *args: object) -> Iterator[subprocess.Popen[str]]:
    """Another process that has run *code* and lives until the end."""
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            f"import sys\n{code}\nprint('ready', flush=True)\nsys.stdin.read()",
            *map(str, args),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        cwd=_ROOT,
    )
    try:
        assert child.stdout and child.stdout.readline() == "ready\n"
        yield child
    finally:
        child.kill()
        child.communicate()


_HOLDS = (
    "from pathlib import Path\n"
    "from ltvm_pkg.lockfiles import Held\n"
    "held = Held(Path(sys.argv[1]), 'x-', {'n': 7})"
)
# As an ltvm from before lockfiles made a slot or a reservation: under
# its name from the start, then locked, then written.
_OLD = (
    "import fcntl, json, os\n"
    "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o644)\n"
    "fcntl.flock(fd, fcntl.LOCK_EX)\n"
    "os.pwrite(fd, sys.argv[2].encode(), 0)"
)


def _data(directory: Path, **kw: bool) -> list[object]:
    return [f.data for f in lockfiles.scan(directory, "x-", **kw)]


def _locked(path: Path, text: str) -> int:
    path.write_text(text)
    fd = os.open(path, os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


class TestHeld:
    def test_seen_by_another_process_until_killed(self, tmp_path: Path) -> None:
        with _process(_HOLDS, tmp_path) as child:
            [f] = lockfiles.scan(tmp_path, "x-")
            assert f.held and f.data == {"n": 7}
            assert f"-{child.pid}-" in f.path.name
            assert lockfiles.is_locked(f.path)
            child.kill()
            child.wait(10)
            assert not lockfiles.is_locked(f.path)
            [left] = lockfiles.scan(tmp_path, "x-", dead=True)
            assert not left.held and left.data == {"n": 7}
            assert left.path.exists()
            assert _data(tmp_path) == []
            assert list(tmp_path.iterdir()) == []

    def test_two_processes_see_each_other(self, tmp_path: Path) -> None:
        mine = lockfiles.Held(tmp_path, "x-", {"n": 1})
        look = (
            f"{_HOLDS}\nfrom ltvm_pkg.lockfiles import scan\n"
            "seen = sorted(f.data['n'] for f in scan(Path(sys.argv[1]), 'x-'))\n"
            "assert seen == [1, 7], seen"
        )
        with _process(look, tmp_path):
            assert sorted(d["n"] for d in _data(tmp_path)) == [1, 7]  # type: ignore[index]
        mine.close()

    def test_rewritten_in_place(self, tmp_path: Path) -> None:
        held = lockfiles.Held(tmp_path, "x-", {"n": "long" * 20})
        inode = held.path.stat().st_ino
        held.write({"n": 2})
        assert _data(tmp_path) == [{"n": 2}]
        assert held.path.stat().st_ino == inode
        held.close()
        held.close()
        held.write({"n": 3})
        assert list(tmp_path.iterdir()) == []

    def test_kept_on_purpose(self, tmp_path: Path) -> None:
        held = lockfiles.Held(tmp_path, "x-", {"n": 1})
        held.close(keep=True)
        [f] = lockfiles.scan(tmp_path, "x-", dead=True)
        assert (f.path, f.held, f.data) == (held.path, False, {"n": 1})

    def test_a_forked_child_does_not_keep_the_lock(
        self, tmp_path: Path
    ) -> None:
        """One another thread forks has a copy of the descriptor until it
        execs."""
        held = lockfiles.Held(tmp_path, "x-", {})
        copy = os.dup(held.fd)
        try:
            held.close(keep=True)
            assert not lockfiles.is_locked(held.path)
        finally:
            os.close(copy)

    def test_readable_whatever_the_umask(self, tmp_path: Path) -> None:
        os.umask(0o077)
        held = lockfiles.Held(tmp_path, "x-", {})
        assert held.path.stat().st_mode & 0o777 == 0o644
        assert not os.get_inheritable(held.fd)
        held.close()

    def test_one_per_thread_at_once(self, tmp_path: Path) -> None:
        out: list[lockfiles.Held] = []
        start = threading.Barrier(8)

        def make() -> None:
            start.wait()
            out.extend(lockfiles.Held(tmp_path, "x-", {}) for _ in range(20))

        threads = [threading.Thread(target=make) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len({h.path for h in out}) == len(out) == 160
        assert len(_data(tmp_path)) == 160
        for h in out:
            h.close()

    def test_never_listed_before_it_is_locked_and_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Someone scans at each step of making one."""
        seen: list[object] = []

        def then_scan(obj: object, name: str) -> None:
            real = getattr(obj, name)

            def step(*a: object, **kw: object) -> object:
                monkeypatch.setattr(obj, name, real)
                seen.append(_data(tmp_path, dead=True))
                out = real(*a, **kw)
                seen.append(_data(tmp_path, dead=True))
                return out

            monkeypatch.setattr(obj, name, step)

        for name in ("open", "ftruncate", "pwrite"):
            then_scan(os, name)
        then_scan(Path, "rename")
        held = lockfiles.Held(tmp_path, "x-", {"n": 1})
        assert seen == [[]] * 7 + [[{"n": 1}]]
        held.close()

    @pytest.mark.parametrize("fails", ["pwrite", "ftruncate"])
    def test_leaves_nothing_when_it_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: str
    ) -> None:
        def full(*_a: object) -> int:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(os, fails, full)
        with pytest.raises(OSError, match="No space"):
            lockfiles.Held(tmp_path, "x-", {})
        assert list(tmp_path.iterdir()) == []


class TestScan:
    def test_a_file_an_older_ltvm_made(self, tmp_path: Path) -> None:
        """No hidden name, and no thread in a reservation's."""
        path = tmp_path / "x-bob-4711-1.json"
        with _process(_OLD, path, '{"n": 1}') as child:
            assert _data(tmp_path) == [{"n": 1}]
            child.kill()
            child.wait(10)
            assert _data(tmp_path, dead=True) == [{"n": 1}]
            assert _data(tmp_path) == []
            assert not path.exists()

    def test_a_planted_link_is_not_followed(self, tmp_path: Path) -> None:
        target = tmp_path / "target"
        fd = _locked(target, '{"n": 1}')
        link = tmp_path / "x-1.json"
        link.symlink_to(target)
        try:
            assert _data(tmp_path, dead=True) == []
            assert not lockfiles.is_locked(link)
            assert link.is_symlink() and target.exists()
        finally:
            os.close(fd)

    def test_what_cannot_be_read(self, tmp_path: Path) -> None:
        """A live one has no data; a directory holds nobody up."""
        fds = [
            _locked(tmp_path / f"x-{n}.json", text)
            for n, text in enumerate(("", "{half", "[" * 100000, "3"))
        ]
        (tmp_path / "x-5.json").mkdir()
        fds.append(os.open(tmp_path / "x-5.json", os.O_RDONLY))
        fcntl.flock(fds[-1], fcntl.LOCK_EX)
        try:
            assert _data(tmp_path) == [None, None, None, 3, None]
        finally:
            for fd in fds:
                os.close(fd)

    def test_only_its_prefix(self, tmp_path: Path) -> None:
        for name in ("y-1.json", "x-1.txt", ".admit"):
            (tmp_path / name).touch()
        (tmp_path / "x-1.json").write_text("{}")
        assert _data(tmp_path) == []
        assert sorted(p.name for p in tmp_path.iterdir()) == [
            ".admit",
            "x-1.txt",
            "y-1.json",
        ]
        assert list(lockfiles.scan(tmp_path / "none", "x-")) == []

    def test_one_killed_before_it_had_its_name(self, tmp_path: Path) -> None:
        old, new = tmp_path / ".x-1.json", tmp_path / ".x-2.json"
        old.touch()
        new.touch()
        past = time.time() - lockfiles.LEFTOVER_SECONDS - 5
        os.utime(old, (past, past))
        assert _data(tmp_path, dead=True) == []
        assert list(tmp_path.iterdir()) == [new]

    def test_without_an_answer_nothing_is_removed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def no_locks(_fd: int, _op: int) -> None:
            raise OSError(errno.ENOLCK, "No locks available")

        path = tmp_path / "x-1.json"
        path.write_text('{"n": 1}')
        monkeypatch.setattr(fcntl, "flock", no_locks)
        assert _data(tmp_path) == [{"n": 1}]
        assert path.exists()


class TestReservation:
    """A disk reservation outlives its process while its VMs exist."""

    def test_a_killed_owners(self, tmp_path: Path) -> None:
        m = disk_reserve.Machine("v", ("v",), tmp_path, 5, tmp_path, 0)
        up = disk_reserve.NodeDisks(True, [], [])
        path = tmp_path / "d-bob-4711-1.json"
        text = json.dumps({"owner": "", "machines": [m.as_dict()]})
        with _process(_OLD, path, text) as child:
            s = disk_reserve.scan(tmp_path, nodes_of=lambda _n: None)
            assert s.live_nodes == {"v"}
            child.kill()
            child.wait(10)
            s = disk_reserve.scan(tmp_path, nodes_of=lambda _n: up)
            assert s.live_nodes == set()
            assert sum(size for _, size, _ in s.running) == 5
            assert path.exists()
            s = disk_reserve.scan(tmp_path, nodes_of=lambda _n: None)
            assert s.running == [] and not path.exists()


class TestLocks:
    def test_flocked_waits_for_another_process(self, tmp_path: Path) -> None:
        path = tmp_path / "lock"
        order = []
        with _process(
            "import time; from pathlib import Path\n"
            "from ltvm_pkg import lockfiles\n"
            "lock = lockfiles.flocked(lockfiles.open_shared(Path(sys.argv[1])))\n"
            "lock.__enter__()",
            path,
        ) as child:
            assert lockfiles.is_locked(path)

            def take() -> None:
                with lockfiles.flocked(lockfiles.open_shared(path)):
                    order.append("taken")

            t = threading.Thread(target=take)
            t.start()
            t.join(0.2)
            assert order == []
            child.kill()
            t.join(10)
            assert order == ["taken"]
        assert not lockfiles.is_locked(path)

    def test_shared_holders_do_not_wait(self, tmp_path: Path) -> None:
        path = tmp_path / "lock"
        with (
            lockfiles.lock_file(path, fcntl.LOCK_SH),
            lockfiles.lock_file(path, fcntl.LOCK_SH),
        ):
            assert path.stat().st_mode & 0o777 == 0o666
        assert not lockfiles.is_locked(path)

    def test_who_waited_for_a_removed_file_locks_the_new_one(
        self, tmp_path: Path
    ) -> None:
        """Otherwise the next one makes a file of its own, and both are in
        at once."""
        path = tmp_path / "lock"
        took = threading.Event()
        let_go = threading.Event()

        def wait() -> None:
            with lockfiles.lock_file(path):
                took.set()
                let_go.wait(10)

        with lockfiles.lock_file(path):
            t = threading.Thread(target=wait)
            t.start()
            assert not took.wait(0.2)
            lockfiles.remove_held(path)
            assert not path.exists()
        try:
            assert took.wait(10)
            assert lockfiles.is_locked(path)
        finally:
            let_go.set()
            t.join(10)

    def test_a_held_file_of_roots_goes_without_a_prompt_or_stays(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "lock"
        for sudo in (
            {"return_value": None},
            {"side_effect": FileNotFoundError},
        ):
            with (
                patch.object(Path, "unlink", side_effect=PermissionError),
                patch.object(lockfiles, "sudo_run", **sudo) as run,
            ):
                lockfiles.remove_held(path)
            run.assert_called_once_with(
                ["rm", "-f", str(path)],
                check=False,
                quiet=True,
                noninteractive=True,
            )

    @pytest.mark.parametrize("dangling", [True, False])
    def test_a_planted_link_is_refused(
        self, tmp_path: Path, dangling: bool
    ) -> None:
        target = tmp_path / "target"
        if not dangling:
            target.write_text("theirs")
        link = tmp_path / "lock"
        link.symlink_to(target)
        with pytest.raises(OSError):
            lockfiles.open_shared(link)
        with pytest.raises(OSError), lockfiles.lock_file(link):
            pass
        assert target.exists() is not dangling

    def test_a_planted_hard_link_keeps_its_mode(self, tmp_path: Path) -> None:
        secret = tmp_path / "secret"
        secret.touch(mode=0o600)
        os.link(secret, tmp_path / "lock")
        os.close(lockfiles.open_shared(tmp_path / "lock"))
        assert secret.stat().st_mode & 0o777 == 0o600

    def test_a_file_left_private_is_opened_up(self, tmp_path: Path) -> None:
        """Its maker was killed before it set the mode."""
        path = tmp_path / "lock"
        path.touch(mode=0o600)
        os.close(lockfiles.open_shared(path))
        assert path.stat().st_mode & 0o777 == 0o644


class TestSharedDir:
    def test_made_for_every_user(self, tmp_path: Path) -> None:
        os.umask(0o077)
        want = tmp_path / "a" / "b"
        assert lockfiles.shared_dir(want, "mine") == (want, "")
        assert want.stat().st_mode & 0o7777 == 0o1777

    def test_a_planted_link_is_not_used(self, tmp_path: Path) -> None:
        (tmp_path / "real").mkdir()
        want = tmp_path / "link"
        want.symlink_to(tmp_path / "real")
        own, why = lockfiles.shared_dir(want, "mine")
        assert why == "it is not a directory"
        assert own.name == "mine" and own.is_dir()
