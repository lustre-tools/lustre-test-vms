"""The pooled packing watcher's state machine (mem_watch.Watch)."""

from __future__ import annotations

from pathlib import Path

from ltvm_pkg import mem_packing, mem_watch, meminfo
from ltvm_pkg.mem_watch import BUILD, VM, Candidate, Reading

P = mem_packing.Packing(0.5, 4.0, 5.0, mode="pooled", pause=60.0)
# An 8 GiB reserve, as on Sookie.
LINES = mem_watch.Lines.for_host(P, 8192)


def _watch() -> mem_watch.Watch:
    return mem_watch.Watch(LINES, P)


def _r(t: float, avail: int, **kw: float) -> Reading:
    return Reading(t, avail, **kw)  # type: ignore[arg-type]


def test_lines_from_the_reserve() -> None:
    assert LINES == mem_watch.Lines(8192, 4096, 2048, 6144)
    set_ = mem_packing.Packing(
        0.5, 4, 5, mode="pooled", soft_mb=6000, hard_mb=9000, kill_mb=100
    )
    got = mem_watch.Lines.for_host(set_, 8192)
    # A hard line over the soft one is held to it.
    assert (got.soft, got.hard, got.kill) == (6000, 6000, 100)


def test_levels() -> None:
    w = _watch()
    assert w.classify(_r(0, 20000)) == ("ok", "")
    assert w.classify(_r(0, 8000))[0] == "soft"
    assert w.classify(_r(0, 20000, psi_some=6.0))[0] == "soft"
    assert w.classify(_r(0, 4000))[0] == "hard"
    assert w.classify(_r(0, 20000, psi_full=30.0))[0] == "hard"
    assert w.classify(_r(0, 2000))[0] == "kill"


def test_swapping_out_is_soft() -> None:
    w = _watch()
    w.step(_r(0, 20000, swapout=0), [])
    # 100 MB/s of 4 KiB pages over 2 s.
    w.step(_r(2, 20000, swapout=51200), [])
    assert w.level == "soft" and not w.admitting
    w.step(_r(4, 20000, swapout=51200), [])
    assert w.admitting


def test_hard_pauses_least_work_then_waits_to_settle() -> None:
    w = _watch()
    old = Candidate("q1", VM, 900.0)
    new = Candidate("q2", VM, 30.0)
    acts = w.step(_r(0, 3000), [old, new])
    assert [(a.what, a.name) for a in acts] == [("pause", "q2")]
    # Within SETTLE_S nothing more.
    assert w.step(_r(2, 3000), [old, Candidate("q2", VM, 30, 0.0)]) == []
    # After it, no more while memory holds steady: a pause frees
    # nothing.
    assert w.step(_r(6, 3000), [old, Candidate("q2", VM, 30, 0.0)]) == []
    # Still falling: the next one.
    acts = w.step(_r(8, 2700), [old, Candidate("q2", VM, 30, 0.0)])
    assert [(a.what, a.name) for a in acts] == [("pause", "q1")]


def test_a_build_is_paused_before_any_vm() -> None:
    w = _watch()
    acts = w.step(
        _r(0, 3000),
        [Candidate("q1", VM, 1.0), Candidate("build ab", BUILD, 400.0)],
    )
    assert [(a.what, a.kind) for a in acts] == [("pause", BUILD)]


def test_pressure_that_persists_kills_the_paused() -> None:
    w = _watch()
    paused = Candidate("q2", VM, 30.0, paused_at=0.0)
    # Steady under the hard line: q1 is left running.
    assert w.step(_r(59, 3000), [paused, Candidate("q1", VM, 900)]) == []
    acts = w.step(_r(65, 3000), [paused, Candidate("q1", VM, 900)])
    assert [(a.what, a.name) for a in acts] == [("kill", "q2")]
    assert "after 65s paused" in acts[0].reason


def test_kill_line_kills_at_once() -> None:
    w = _watch()
    acts = w.step(_r(0, 1000), [Candidate("a", VM, 50), Candidate("b", VM, 10)])
    assert [(a.what, a.name) for a in acts] == [("kill", "b")]
    # A paused one goes first, whatever its work.
    w = _watch()
    acts = w.step(
        _r(0, 1000),
        [Candidate("a", VM, 500, paused_at=0.0), Candidate("b", VM, 10)],
    )
    assert [(a.what, a.name) for a in acts] == [("kill", "a")]
    # The next kill after KILL_SETTLE_S.
    assert w.step(_r(1, 1000), [Candidate("b", VM, 10)]) == []
    acts = w.step(_r(2.5, 1000), [Candidate("b", VM, 10)])
    assert [a.what for a in acts] == ["kill"]


def test_resume_after_the_host_stays_clear() -> None:
    w = _watch()
    a = Candidate("a", VM, 500, paused_at=0.0)
    b = Candidate("b", VM, 50, paused_at=0.0)
    clear = LINES.resume + 1
    assert w.step(_r(10, clear), [a, b]) == []
    assert w.step(_r(15, clear), [a, b]) == []
    acts = w.step(_r(20, clear), [a, b])
    # The most work first.
    assert [(x.what, x.name) for x in acts] == [("resume", "a")]
    # The next only once it stays clear again.
    assert w.step(_r(26, clear), [b]) == []
    acts = w.step(_r(31, clear), [b])
    assert [(x.what, x.name) for x in acts] == [("resume", "b")]


def test_no_resume_under_the_resume_line() -> None:
    w = _watch()
    a = Candidate("a", VM, 500, paused_at=0.0)
    # Over hard but under the resume line.
    for t in range(0, 60, 2):
        assert w.step(_r(t, LINES.hard + 100), [a]) == []


def test_resume_while_swapping_if_memory_is_back() -> None:
    w = _watch()
    a = Candidate("a", VM, 500, paused_at=0.0)
    w.step(_r(0, LINES.resume + 1, psi_some=9.0), [a])
    assert w.level == "soft"
    acts = w.step(_r(12, LINES.resume + 1, psi_some=9.0), [a])
    assert [x.what for x in acts] == ["resume"]


def test_stuck_pause_is_killed() -> None:
    w = _watch()
    a = Candidate("a", VM, 500, paused_at=0.0)
    assert w.step(_r(100, LINES.hard + 100), [a]) == []
    acts = w.step(_r(180, LINES.hard + 100), [a])
    assert [x.what for x in acts] == ["kill"]


def test_soft_takes_no_action() -> None:
    w = _watch()
    assert w.step(_r(0, LINES.soft - 1), [Candidate("a", VM, 5)]) == []
    assert w.level == "soft"


def test_read_host(tmp_path: Path, monkeypatch: object) -> None:
    import pytest

    mp = pytest.MonkeyPatch()
    (tmp_path / "meminfo").write_text(
        "MemTotal: 100 kB\nMemAvailable: 2048000 kB\n"
    )
    (tmp_path / "psi").write_text(
        "some avg10=1.50 avg60=0 avg300=0 total=1\n"
        "full avg10=0.25 avg60=0 avg300=0 total=1\n"
    )
    (tmp_path / "vmstat").write_text("pswpin 3\npswpout 10\nzswpout 5\n")
    mp.setattr(meminfo, "MEMINFO", tmp_path / "meminfo")
    mp.setattr(mem_watch, "PSI", tmp_path / "psi")
    mp.setattr(mem_watch, "VMSTAT", tmp_path / "vmstat")
    try:
        r = mem_watch.read_host(5.0)
    finally:
        mp.undo()
    assert r == Reading(5.0, 2000, 1.5, 0.25, 15)


def test_cgroup_write(tmp_path: Path) -> None:
    assert mem_watch.cgroup_write(str(tmp_path), "cgroup.freeze", "1")
    assert (tmp_path / "cgroup.freeze").read_text() == "1"
    assert not mem_watch.cgroup_write(
        str(tmp_path / "gone"), "cgroup.kill", "1"
    )


def test_nothing_to_act_on_holds_admission() -> None:
    """Short with no candidate (the queue never offers another
    session's guest): no action, and no admitting."""
    w = _watch()
    for t, avail in ((0, 3000), (10, 1000), (20, 100)):
        assert w.step(_r(t, avail), []) == []
        assert not w.admitting
