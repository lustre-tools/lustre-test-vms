"""Templates go once no queue has used them for a while."""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import fork_idle, vm_state
from ltvm_pkg.fork_cache import Cache


@pytest.fixture
def cache(tmp_path: Path) -> Cache:
    root = tmp_path / "cache"
    (root / "bases").mkdir(parents=True)
    return Cache(root)


def template(cache: Cache, name: str, minutes: float) -> Path:
    path = cache.root / name
    path.mkdir()
    (path / "ram").write_bytes(b"x" * 8192)
    touch(path, minutes)
    return path


def touch(path: Path, minutes: float) -> None:
    used = time.time() - minutes * 60
    os.utime(path, (used, used))


def naps(monkeypatch: pytest.MonkeyPatch, *then: Any) -> list[float]:
    """Do *then*, one per sleep; a sleep too many fails the test."""
    slept: list[float] = []
    todo = list(then)

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        todo.pop(0)()

    monkeypatch.setattr(fork_idle, "_sleep", sleep)
    return slept


def test_each_goes_a_set_time_after_its_last_use(
    cache: Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = template(cache, "a" * 64, 61)
    killed = template(cache, f".new-{'b' * 64}-q-1", 61)
    new = template(cache, "c" * 64, 20)

    def later() -> None:
        assert not old.exists() and not killed.exists() and new.exists()
        touch(new, 61)

    slept = naps(monkeypatch, later)
    fork_idle.wait_and_remove(cache, 60)
    assert not new.exists()
    assert slept == [pytest.approx(40 * 60, abs=5)]


def test_one_in_use_stays_until_it_is_free(
    cache: Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    forked, held = (template(cache, x * 64, 90) for x in "ab")
    vm = vm_state.VMInfo(name="q1", ip="10.0.0.9", fork_ram=str(forked / "ram"))
    vm_state.SOCKETS.mkdir(exist_ok=True)
    vm.save()
    lease = cache.lock(held.name, fcntl.LOCK_SH)
    assert lease is not None

    def free() -> None:
        assert forked.exists() and held.exists()
        lease.close()
        vm.info_path.unlink()

    slept = naps(monkeypatch, free)
    fork_idle.wait_and_remove(cache, 60)
    assert slept == [fork_idle.RECHECK]
    assert not forked.exists() and not held.exists()


def test_a_second_waiter_leaves_it_to_the_first(
    cache: Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(fork_idle.SETTING, "0")
    path = template(cache, "a" * 64, 1)
    first = cache.lock("idle", fcntl.LOCK_EX)
    assert first is not None
    assert fork_idle.main(cache.root) == 0
    assert path.exists()
    first.close()
    assert fork_idle.main(cache.root) == 0
    assert not path.exists()


def test_what_a_queue_leaves_as_the_waiter_ends_goes_too(
    cache: Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(fork_idle.SETTING, "0")
    template(cache, "a" * 64, 1)
    real, late = fork_idle.wait_and_remove, ["b" * 64]

    def and_one_more(c: Cache, minutes: int) -> None:
        real(c, minutes)
        if late:
            template(c, late.pop(), 1)

    monkeypatch.setattr(fork_idle, "wait_and_remove", and_one_more)
    assert fork_idle.main(cache.root) == 0
    assert cache.ages() == []


@pytest.mark.parametrize(
    ("value", "minutes"),
    [("", 15), ("90", 90), ("0", 0), ("never", None), ("-1", 15), ("1h", 15)],
)
def test_the_setting(
    monkeypatch: pytest.MonkeyPatch, value: str, minutes: int | None
) -> None:
    monkeypatch.setenv(fork_idle.SETTING, value)
    assert fork_idle.idle_minutes() == minutes


def test_when_a_waiter_is_started(
    cache: Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[list[str]] = []
    monkeypatch.setattr(
        subprocess, "Popen", lambda cmd, **kw: started.append(cmd)
    )
    monkeypatch.setenv(fork_idle.SETTING, "60")
    fork_idle.schedule(cache)
    assert not started  # nothing to wait for
    path = template(cache, "a" * 64, 0)
    monkeypatch.setenv(fork_idle.SETTING, "never")
    fork_idle.schedule(cache)
    assert fork_idle.main(cache.root) == 0
    assert not started and path.exists()
    monkeypatch.setenv(fork_idle.SETTING, "60")
    fork_idle.schedule(cache)
    assert started == [
        [sys.executable, "-m", "ltvm_pkg.fork_idle", str(cache.root)]
    ]


def test_the_waiter_runs_as_a_process(
    cache: Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(fork_idle.SETTING, "0")
    path = template(cache, "a" * 64, 1)
    ran: list[int] = []
    real = subprocess.Popen

    def popen(*a: Any, **kw: Any) -> Any:
        p = real(*a, **kw)
        ran.append(p.wait(60))
        return p

    monkeypatch.setattr(subprocess, "Popen", popen)
    fork_idle.schedule(cache)
    assert ran == [0] and not path.exists()


@pytest.mark.parametrize("ends", ["done", "stopped"])
def test_a_queue_starts_it_as_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    from ltvm_pkg import queue_command
    from tests.test_suite_queue import FakeOps, _job, _pass, _queue

    q = _queue(
        tmp_path,
        [_job("sanity", ["1"], 60)],
        FakeOps({"sanity": [_pass(["1"])]}),
    )
    events: list[Any] = []
    monkeypatch.setattr(q.forks, "close", lambda: events.append("closed"))
    monkeypatch.setattr(fork_idle, "schedule", events.append)
    if ends == "stopped":

        def stop() -> None:
            raise queue_command._Stopped

        monkeypatch.setattr(q, "run", stop)
    with (tmp_path / "held").open("w") as held:
        queue_command._run_held(q, held)
    assert events == ["closed", q.forks.cache]
