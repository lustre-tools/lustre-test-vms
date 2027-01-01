"""The host-wide build budget: its arithmetic, its slots and the retry."""

from __future__ import annotations

import errno
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ltvm_pkg import build_budget as bb
from ltvm_pkg.build_budget import Grant, Holder

# conftest.py replaces the module's own.
_podman_limits_memory = bb.podman_limits_memory


def _settings(tmp_path: Path, **kw: object) -> bb.Settings:
    values: dict = {
        "max_jobs": 128,
        "max_jobs_per_build": 128,
        "min_jobs": 4,
        "job_mb": 512,
        "reserve_mb": 1024,
        "memory_limit": True,
        "slots": tmp_path / "slots",
    }
    values.update(kw)
    return bb.Settings(**values)


def _running(jobs: int, mem_mb: int | None = None) -> Holder:
    return Holder(
        jobs=jobs, mem_mb=1024 + jobs * 512 if mem_mb is None else mem_mb
    )


WAITING = Holder(jobs=0, mem_mb=0, waiting=True)


class TestPlan:
    def test_alone_capped_by_available_memory(self, tmp_path: Path) -> None:
        # Sookie's hang: 128 CPUs, ~17 GB available
        s = _settings(tmp_path)
        g = bb.plan(s, base_mb=1024, avail_mb=17 * 1024, others=[])
        assert g == Grant(30, 1024 + 30 * 512)

    def test_alone_with_memory_to_spare_takes_every_cpu(
        self, tmp_path: Path
    ) -> None:
        s = _settings(tmp_path, max_jobs=8, max_jobs_per_build=8)
        g = bb.plan(s, base_mb=1024, avail_mb=64 * 1024, others=[])
        assert g is not None and g.jobs == 8

    def test_alone_always_runs(self, tmp_path: Path) -> None:
        s = _settings(tmp_path)
        g = bb.plan(s, base_mb=1024, avail_mb=100, others=[])
        assert g is not None and g.jobs == 1

    def test_without_meminfo_counts_cpus_only(self, tmp_path: Path) -> None:
        s = _settings(tmp_path, max_jobs=6, max_jobs_per_build=6)
        g = bb.plan(s, base_mb=1024, avail_mb=None, others=[])
        assert g is not None and g.jobs == 6

    def test_per_build_cap(self, tmp_path: Path) -> None:
        s = _settings(tmp_path, max_jobs_per_build=32)
        g = bb.plan(s, base_mb=1024, avail_mb=None, others=[])
        assert g is not None and g.jobs == 32

    def test_fair_share_among_running_and_waiting(self, tmp_path: Path) -> None:
        # three others: the share is a quarter of the host
        s = _settings(tmp_path)
        others = [_running(32), _running(32), WAITING]
        g = bb.plan(s, base_mb=1024, avail_mb=None, others=others)
        assert g is not None and g.jobs == 32

    def test_share_never_below_min_jobs(self, tmp_path: Path) -> None:
        s = _settings(tmp_path)
        others = [_running(4)] + [WAITING] * 49
        g = bb.plan(s, base_mb=1024, avail_mb=None, others=others)
        assert g is not None and g.jobs == 4

    def test_waits_when_cpus_are_taken(self, tmp_path: Path) -> None:
        s = _settings(tmp_path)
        g = bb.plan(s, base_mb=1024, avail_mb=None, others=[_running(126)])
        assert g is None

    def test_running_builds_count_at_their_whole_charge(
        self, tmp_path: Path
    ) -> None:
        # 20 GB available less 1 GB reserve less a 15 GB charge leaves
        # 4 GB: a 1 GB base and six jobs
        s = _settings(tmp_path)
        g = bb.plan(
            s,
            base_mb=1024,
            avail_mb=20 * 1024,
            others=[_running(8, mem_mb=15 * 1024)],
        )
        assert g is not None and g.jobs == 6

    def test_waits_when_memory_is_taken(self, tmp_path: Path) -> None:
        s = _settings(tmp_path)
        g = bb.plan(
            s,
            base_mb=1024,
            avail_mb=20 * 1024,
            others=[_running(8, mem_mb=17 * 1024)],
        )
        assert g is None

    def test_waiting_builds_alone_do_not_block(self, tmp_path: Path) -> None:
        s = _settings(tmp_path, max_jobs=16, max_jobs_per_build=16)
        g = bb.plan(s, base_mb=1024, avail_mb=None, others=[WAITING])
        assert g is not None and g.jobs == 8

    def test_explicit_jobs_granted_as_given(self, tmp_path: Path) -> None:
        s = _settings(tmp_path)
        g = bb.plan(
            s, base_mb=1024, avail_mb=None, others=[_running(8)], want=64
        )
        assert g == Grant(64, 1024 + 64 * 512)

    def test_explicit_jobs_wait_until_they_fit(self, tmp_path: Path) -> None:
        s = _settings(tmp_path)
        g = bb.plan(
            s, base_mb=1024, avail_mb=None, others=[_running(100)], want=64
        )
        assert g is None

    def test_explicit_jobs_alone_run_whatever_the_budget(
        self, tmp_path: Path
    ) -> None:
        s = _settings(tmp_path, max_jobs=4, max_jobs_per_build=4)
        g = bb.plan(s, base_mb=1024, avail_mb=2048, others=[], want=16)
        assert g is not None and g.jobs == 16

    def test_why_waiting_names_the_holders(self, tmp_path: Path) -> None:
        s = _settings(tmp_path)
        holder = Holder(
            jobs=124,
            mem_mb=9000,
            pid=42,
            user="alice",
            kind="lustre",
            what="/home/alice/lustre",
            since=time.time(),
        )
        text = bb.why_waiting(
            s,
            base_mb=1024,
            avail_mb=20000,
            others=[holder, WAITING],
            want=None,
        )
        assert "1 build(s) hold 124 of the host's 128 make jobs" in text
        assert "9000 MB of memory (20000 MB available" in text
        assert "1 other build(s) also wait" in text
        assert "alice lustre /home/alice/lustre -j124" in text


class TestSettings:
    def _conf(self, tmp_path: Path, text: str, monkeypatch) -> None:
        conf = tmp_path / "ltvm.conf"
        conf.write_text(text)
        monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))

    def test_defaults(self, monkeypatch, tmp_path: Path) -> None:
        monkeypatch.delenv(bb.SLOTS_ENV)
        monkeypatch.setattr(bb, "_usable_cpus", lambda: 28)
        monkeypatch.setattr(bb, "_meminfo", lambda: {"MemTotal": 24000})
        s = bb.settings()
        assert (s.max_jobs, s.max_jobs_per_build, s.min_jobs) == (28, 28, 4)
        assert (s.job_mb, s.reserve_mb) == (512, 2400)
        assert s.memory_limit
        assert s.slots == bb.DEFAULT_SLOTS

    def test_pinned_release_slots_share_all_their_cpus(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        """Each slot sees 16 CPUs of the run's 64: with three builds
        running, the fourth still gets its own 16."""
        monkeypatch.setattr(bb, "_usable_cpus", lambda: 16)
        monkeypatch.setenv("LTVM_BUILD_RUN_CPUS", "64")
        s = bb.settings()
        assert (s.max_jobs, s.max_jobs_per_build) == (64, 16)
        alone = bb.plan(s, base_mb=1024, avail_mb=None, others=[])
        assert alone is not None and alone.jobs == 16
        g = bb.plan(s, base_mb=1024, avail_mb=None, others=[_running(16)] * 3)
        assert g is not None and g.jobs == 16

    def test_explicit_max_jobs_wins_over_a_release_run(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(bb, "_usable_cpus", lambda: 16)
        monkeypatch.setenv("LTVM_BUILD_RUN_CPUS", "64")
        self._conf(tmp_path, "[build]\nmax_jobs = 24\n", monkeypatch)
        s = bb.settings()
        assert (s.max_jobs, s.max_jobs_per_build) == (24, 24)

    def test_reserve_bounds(self, monkeypatch) -> None:
        monkeypatch.setattr(bb, "_meminfo", lambda: {"MemTotal": 4000})
        assert bb.settings().reserve_mb == 1024
        monkeypatch.setattr(bb, "_meminfo", lambda: {"MemTotal": 512000})
        assert bb.settings().reserve_mb == 4096

    def test_site_config(self, monkeypatch, tmp_path: Path) -> None:
        monkeypatch.delenv(bb.SLOTS_ENV)
        self._conf(
            tmp_path,
            "[build]\nmax_jobs = 64\nmax_jobs_per_build = 16\n"
            "min_jobs = 2\njob_mb = 768\nreserve = 6G\n"
            "memory_limit = off\nslots = /srv/ltvm-slots\n",
            monkeypatch,
        )
        s = bb.settings()
        assert (s.max_jobs, s.max_jobs_per_build, s.min_jobs) == (64, 16, 2)
        assert (s.job_mb, s.reserve_mb) == (768, 6144)
        assert not s.memory_limit
        assert s.slots == Path("/srv/ltvm-slots")

    def test_reserve_percent(self, monkeypatch, tmp_path: Path) -> None:
        monkeypatch.setattr(bb, "_meminfo", lambda: {"MemTotal": 100000})
        self._conf(tmp_path, "[build]\nreserve = 20%\n", monkeypatch)
        assert bb.settings().reserve_mb == 20000

    def test_bad_values_warn_and_default(
        self, monkeypatch, tmp_path: Path, capsys
    ) -> None:
        monkeypatch.setattr(bb, "_usable_cpus", lambda: 8)
        monkeypatch.setattr(bb, "_warned", set())
        self._conf(
            tmp_path, "[build]\nmax_jobs = lots\nreserve = some\n", monkeypatch
        )
        s = bb.settings()
        assert s.max_jobs == 8 and s.reserve_mb == 1024
        err = capsys.readouterr().err
        assert "max_jobs" in err and "reserve" in err

    def test_a_non_utf8_byte_warns_and_defaults(
        self, monkeypatch, tmp_path: Path, capsys
    ) -> None:
        monkeypatch.setattr(bb, "_usable_cpus", lambda: 8)
        monkeypatch.setattr(bb, "_warned", set())
        self._conf(tmp_path, "", monkeypatch)
        (tmp_path / "ltvm.conf").write_bytes(b"[build]\n# caf\xe9\n")
        assert bb.settings().max_jobs == 8
        assert "ignoring [build]" in capsys.readouterr().err

    def test_env_moves_the_slots(self, monkeypatch, tmp_path: Path) -> None:
        self._conf(tmp_path, "[build]\nslots = /srv/x\n", monkeypatch)
        monkeypatch.setenv(bb.SLOTS_ENV, str(tmp_path / "mine"))
        assert bb.settings().slots == tmp_path / "mine"

    def test_per_build_and_min_never_exceed_the_total(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        self._conf(
            tmp_path,
            "[build]\nmax_jobs = 2\nmax_jobs_per_build = 16\n",
            monkeypatch,
        )
        s = bb.settings()
        assert (s.max_jobs, s.max_jobs_per_build, s.min_jobs) == (2, 2, 2)


class TestSlotDirectory:
    def test_created_shared_and_sticky(self, tmp_path: Path) -> None:
        s = _settings(tmp_path)
        assert bb.slots_dir(s) == s.slots
        assert s.slots.stat().st_mode & 0o7777 == 0o1777

    def test_unusable_falls_back_to_this_user(
        self, tmp_path: Path, capsys, monkeypatch
    ) -> None:
        monkeypatch.setattr(bb, "_warned", set())
        s = _settings(tmp_path)
        s.slots.write_text("not a directory")
        chosen = bb.slots_dir(s)
        assert chosen != s.slots and chosen.is_dir()
        assert "budgeting this user's builds only" in capsys.readouterr().err


_HOLDER = """
import fcntl, json, os, sys, time
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o644)
fcntl.flock(fd, fcntl.LOCK_EX)
os.write(fd, json.dumps({"jobs": 12, "mem_mb": 7000, "pid": os.getpid(),
                         "user": "bob", "kind": "lustre", "what": "t"}).encode())
print("held", flush=True)
time.sleep(60)
"""


class TestSlotLocks:
    def test_live_holder_in_another_process_counts(
        self, tmp_path: Path
    ) -> None:
        d = tmp_path / "slots"
        d.mkdir()
        p = subprocess.Popen(
            [sys.executable, "-c", _HOLDER, str(d / "bob-1.json")],
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert p.stdout is not None and p.stdout.readline() == "held\n"
            [h] = bb.live_slots(d)
            assert (h.jobs, h.mem_mb, h.user) == (12, 7000, "bob")
            # a dead holder frees its slot: nobody cleans up for it
            os.kill(p.pid, signal.SIGKILL)
            p.wait()
            assert bb.live_slots(d) == []
            assert not (d / "bob-1.json").exists()
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()

    def test_admission_opens_another_users_lock(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """fs.protected_regular: in a sticky shared directory O_CREAT is
        refused on a file another user made, and a plain open is not."""
        lock = tmp_path / bb.ADMIT_LOCK
        lock.touch()
        real = os.open

        def protected(path, flags, *a, **kw):
            if Path(path) == lock and flags & os.O_CREAT:
                raise PermissionError(errno.EACCES, "Permission denied")
            return real(path, flags, *a, **kw)

        monkeypatch.setattr(bb.os, "open", protected)
        with bb._admission(tmp_path):
            pass

    def test_unlocked_file_is_stale(self, tmp_path: Path) -> None:
        d = tmp_path / "slots"
        d.mkdir()
        (d / "x-1.json").write_text('{"jobs": 99, "mem_mb": 1}')
        assert bb.live_slots(d) == []

    def test_slot_freed_on_exit(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv(bb.SLOTS_ENV, str(tmp_path / "slots"))
        with bb.slot("lustre", what="/t") as s:
            assert s.jobs >= 1
            [h] = bb.live_slots(tmp_path / "slots")
            assert (h.kind, h.what, h.jobs, h.waiting) == (
                "lustre",
                "/t",
                s.jobs,
                False,
            )
        assert bb.live_slots(tmp_path / "slots") == []

    def test_slot_freed_when_the_build_raises(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv(bb.SLOTS_ENV, str(tmp_path / "slots"))
        with pytest.raises(RuntimeError), bb.slot("lustre"):
            raise RuntimeError("build failed")
        assert bb.live_slots(tmp_path / "slots") == []

    def test_second_build_waits_for_the_first(
        self, tmp_path: Path, monkeypatch, capsys
    ) -> None:
        d = tmp_path / "slots"
        monkeypatch.setenv(bb.SLOTS_ENV, str(d))
        monkeypatch.setattr(bb, "_usable_cpus", lambda: 8)
        monkeypatch.setattr(bb, "POLL_SECONDS", 0.01)
        got: list[int] = []
        with bb.slot("lustre", what="/first") as first:
            assert first.jobs == 8

            def second() -> None:
                with bb.slot("lustre", what="/second") as s:
                    got.append(s.jobs)

            t = threading.Thread(target=second)
            t.start()

            # Read under the admission lock, as slot() does: outside it a
            # read between the waiter's create and its flock takes the
            # file for a dead holder's and removes it.
            def waiting() -> list[bb.Holder]:
                with bb._admission(d):
                    return [h for h in bb.live_slots(d) if h.waiting]

            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not waiting():
                time.sleep(0.01)
            [waiter] = waiting()
            assert waiter.what == "/second"
            # Hold the first slot until the second has looked and said
            # why it waits.
            out = ""
            while time.monotonic() < deadline and "waiting for" not in out:
                out += capsys.readouterr().out
                time.sleep(0.01)
            assert got == []
        t.join(10)
        assert got == [8]
        out += capsys.readouterr().out
        assert "waiting for a build slot: 1 build(s) hold 8" in out
        assert "lustre /first -j8" in out


class TestContainerCommand:
    CMD = [
        "podman",
        "run",
        "--rm",
        "-e",
        "KVER=1",
        "-e",
        "JOBS=99",
        "--entrypoint",
        "bash",
        "img",
        "/zfs-build-inner.sh",
    ]

    def test_sets_jobs_limit_and_entrypoint(self) -> None:
        out = bb.container_command(self.CMD, 6, 4096)
        assert out[:2] == ["podman", "run"]
        assert out[-2:] == ["img", "/zfs-build-inner.sh"]
        assert "JOBS=99" not in out and "bash" not in out
        assert out.count("--entrypoint") == 1
        assert out[out.index("--entrypoint") + 1] == bb.OOM_ENTRYPOINT
        assert out[out.index("--memory") + 1] == "4096m"
        assert out[out.index("--memory-swap") + 1] == "4096m"
        assert "JOBS=6" in out and "OMP_NUM_THREADS=6" in out
        assert "KVER=1" in out

    def test_no_limit(self) -> None:
        out = bb.container_command(self.CMD, 6, None)
        assert "--memory" not in out and "JOBS=6" in out

    def test_a_suite_queues_owner_goes_in(self, monkeypatch) -> None:
        """So the queue's watcher can tell its own builds from others'."""
        monkeypatch.setenv("LTVM_OWNER_ID", "suite-queue:/q")
        cmd = [*self.CMD[:2], "-e", "LTVM_OWNER_ID=x", *self.CMD[2:]]
        out = bb.container_command(cmd, 6, None)
        assert "LTVM_OWNER_ID=suite-queue:/q" in out
        assert "LTVM_OWNER_ID=x" not in out
        monkeypatch.setenv("LTVM_OWNER_ID", "claude:abc")
        out = bb.container_command(self.CMD, 6, None)
        assert not any(a.startswith("LTVM_OWNER_ID") for a in out)

    def test_oom_wrapper_passes_status_and_args(self, tmp_path: Path) -> None:
        import json

        argv = json.loads(bb.OOM_ENTRYPOINT)
        r = subprocess.run(
            [*argv, "-c", 'echo "$0 $1"; exit 3', "x", "y"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert r.returncode == 3
        assert r.stdout == "x y\n"


class TestOomRetry:
    def _slot(self, jobs: int = 16) -> bb.Slot:
        return bb.Slot("lustre", jobs, 1024 + jobs * 512, True)

    def _runner(self, codes: list[int]):
        seen: list[list[str]] = []

        def run(cmd: list[str]) -> SimpleNamespace:
            seen.append(cmd)
            return SimpleNamespace(returncode=codes[len(seen) - 1])

        return run, seen

    def test_retries_once_at_half_the_jobs(self, capsys) -> None:
        slot = self._slot()
        run, seen = self._runner([bb.OOM_EXIT, 0])
        assert slot.run(["podman", "run", "img"], run).returncode == 0
        assert "JOBS=16" in seen[0] and "JOBS=8" in seen[1]
        # no recharge: the limit stays and each job gets twice the memory
        assert seen[1][seen[1].index("--memory") + 1] == "9216m"
        assert "ran out of its 9216 MB memory limit at -j16" in (
            capsys.readouterr().out
        )

    def _limited_slot(self, monkeypatch, tmp_path: Path, info: dict):
        monkeypatch.setenv(bb.SLOTS_ENV, str(tmp_path / "slots"))
        monkeypatch.setattr(bb, "podman_limits_memory", lambda: True)
        monkeypatch.setattr(bb, "_meminfo", lambda: info)
        return bb.slot("kernel", want=4)

    def test_a_kernels_limit_has_room_for_pahole(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        """One pahole reached 5.1 GB; the limit at -j4 was 5120 MB."""
        with self._limited_slot(monkeypatch, tmp_path, {}) as s:
            assert s.mem_mb >= 5120 + 2048
        assert bb.LINK_MB["kernel"] >= 5120 + 2048

    @pytest.mark.parametrize(
        ("avail", "limit"), [(64 * 1024, 16384), (12 * 1024, 11264)]
    )
    def test_retry_raises_the_limit_within_what_is_free(
        self, monkeypatch, tmp_path: Path, avail: int, limit: int, capsys
    ) -> None:
        run, seen = self._runner([bb.OOM_EXIT, 0])
        info = {"MemAvailable": avail}
        with self._limited_slot(monkeypatch, tmp_path, info) as s:
            assert s.mem_mb == 8192
            assert s.run(["podman", "run", "img"], run).returncode == 0
            [h] = bb.live_slots(tmp_path / "slots")
            assert (h.jobs, h.mem_mb) == (2, limit)
        assert "JOBS=2" in seen[1]
        assert seen[1][seen[1].index("--memory") + 1] == f"{limit}m"
        assert f"at -j2 with {limit} MB" in capsys.readouterr().out

    def test_retry_leaves_other_builds_their_memory(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        run, seen = self._runner([bb.OOM_EXIT, 0])
        info = {"MemAvailable": 24 * 1024}
        with self._limited_slot(monkeypatch, tmp_path, info) as s:
            monkeypatch.setattr(
                bb, "live_slots", lambda d, own=None: [_running(8, 12 * 1024)]
            )
            s.run(["podman", "run", "img"], run)
        assert seen[1][seen[1].index("--memory") + 1] == "11264m"

    def test_retry_on_macos_goes_by_the_podman_machine(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        run, seen = self._runner([bb.OOM_EXIT, 0])
        monkeypatch.setattr(
            bb, "_podman_host", lambda: {"memTotal": 12 * 1024**3}
        )
        with self._limited_slot(monkeypatch, tmp_path, {}) as s:
            s.run(["podman", "run", "img"], run)
        assert seen[1][seen[1].index("--memory") + 1] == "11264m"

    def test_the_limit_stays_when_nothing_more_is_free(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        run, seen = self._runner([bb.OOM_EXIT, 0])
        info = {"MemAvailable": 4096}
        with self._limited_slot(monkeypatch, tmp_path, info) as s:
            s.run(["podman", "run", "img"], run)
        assert "JOBS=2" in seen[1]
        assert seen[1][seen[1].index("--memory") + 1] == "8192m"

    def test_one_job_is_retried_when_the_limit_can_rise(self) -> None:
        run, seen = self._runner([bb.OOM_EXIT, 0])
        slot = self._slot(1)
        slot.recharge = lambda jobs, mem_mb: mem_mb
        slot.run(["podman", "run", "img"], run)
        assert "JOBS=1" in seen[1]
        assert seen[1][seen[1].index("--memory") + 1] == "3072m"

    def test_the_error_names_the_limit_and_its_setting(self) -> None:
        text = bb.Slot("kernel", 2, 5120, True).out_of_memory()
        assert "5120 MB memory limit" in text
        assert "[build] memory_limit" in text
        text = bb.Slot("kernel", 2, 5120, False).out_of_memory()
        assert "memory_limit" not in text

    def test_only_once(self) -> None:
        slot = self._slot()
        run, seen = self._runner([bb.OOM_EXIT, bb.OOM_EXIT, bb.OOM_EXIT])
        assert slot.run(["podman", "run", "img"], run).returncode == 137
        assert slot.run(["podman", "run", "img"], run).returncode == 137
        assert len(seen) == 3 and "JOBS=8" in seen[2]

    def test_other_failures_not_retried(self) -> None:
        run, seen = self._runner([2])
        assert self._slot().run(["podman", "run", "img"], run).returncode == 2
        assert len(seen) == 1

    def test_one_job_not_retried(self) -> None:
        run, seen = self._runner([bb.OOM_EXIT])
        self._slot(1).run(["podman", "run", "img"], run)
        assert len(seen) == 1

    @pytest.mark.parametrize(
        ("kind", "option"),
        [
            ("lustre", "--jobs"),
            ("zfs", "--jobs"),
            ("kernel", "LTVM_KERNEL_JOBS"),
            ("mofed", None),
        ],
    )
    def test_advice_names_what_the_build_has(
        self, kind: str, option: str | None
    ) -> None:
        """`ltvm build kernel` and `build mofed-kmods` have no --jobs."""
        text = bb.Slot(kind, 8, 5120, True).out_of_memory()
        assert "job_mb" in text and "max_jobs_per_build" in text
        found = [o for o in ("--jobs", "LTVM_KERNEL_JOBS") if o in text]
        assert found == ([option] if option else [])

    def test_lustre_build_retries(self, tmp_path: Path) -> None:
        from ltvm_pkg import lustre_build as lb

        lustre_tree = tmp_path / "lustre"
        (lustre_tree / "lustre" / "kernel_patches").mkdir(parents=True)
        (lustre_tree / "lnet").mkdir()
        (lustre_tree / "configure.ac").write_text("")
        build_tree = tmp_path / "kernel"
        (build_tree / "include" / "config").mkdir(parents=True)
        (build_tree / "include" / "config" / "kernel.release").write_text(
            "1.2.3"
        )
        (build_tree / "Module.symvers").write_text("")
        codes = iter([bb.OOM_EXIT, bb.OOM_EXIT])
        seen: list[list[str]] = []

        def fake(cmd, **kw):
            seen.append(cmd)
            return SimpleNamespace(returncode=next(codes))

        with (
            patch.object(lb, "run_podman_with_cleanup", side_effect=fake),
            patch.object(lb, "_show_configure_log"),
            patch(
                "ltvm_pkg.release_package.container_image_id",
                return_value="sha256:" + "c" * 64,
            ),
            pytest.raises(RuntimeError, match="ran out of memory at -j2"),
        ):
            lb._build_in_container(
                lustre_tree,
                build_tree,
                "ltvm-build-rocky9",
                "1.2.3",
                True,
                None,
                4,
                False,
            )
        assert len(seen) == 2
        assert "JOBS=4" in seen[0] and "JOBS=2" in seen[1]
        # `make` carries cross-compile variables on a non-x86 host.
        assert '-j"$JOBS"' in seen[0][-1]
        assert seen[0][-3:-1] == ["ltvm-build-rocky9", "-c"]


class TestSmallBuild:
    @pytest.fixture(autouse=True)
    def _host(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(bb.SLOTS_ENV, str(tmp_path / "slots"))
        monkeypatch.setattr(bb, "_usable_cpus", lambda: 16)
        monkeypatch.setattr(bb, "_meminfo", lambda: {"MemAvailable": 1 << 20})

    def test_does_not_wait_to_see_others(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slept: list[float] = []
        monkeypatch.setattr(bb, "SETTLE_SECONDS", 1.5)
        monkeypatch.setattr(bb.time, "sleep", slept.append)
        with bb.slot("lustre", small=True):
            assert slept == []
        with bb.slot("lustre"):
            assert slept == [1.5]

    def test_leaves_half_for_the_next(self) -> None:
        with bb.slot("lustre", small=True) as first:
            assert first.jobs == 8
            with bb.slot("lustre") as second:
                assert second.jobs == 8

    def test_keeps_an_explicit_j(self) -> None:
        with bb.slot("lustre", want=12, small=True) as s:
            assert s.jobs == 12


class TestMemoryController:
    @pytest.fixture(autouse=True)
    def _cgroup(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.asked = 0
        self.root = tmp_path / "cgroup"
        self.self_cgroup = tmp_path / "self"
        self.self_cgroup.write_text("0::/user.slice/me\n")
        for rel, has in (("", "cpu memory"), ("user.slice/me", "memory pids")):
            (self.root / rel).mkdir(parents=True, exist_ok=True)
            (self.root / rel / "cgroup.controllers").write_text(has + "\n")

        def info() -> dict[str, list[str]]:
            self.asked += 1
            return {"cgroupControllers": []}

        monkeypatch.setattr(bb, "CGROUP_ROOT", self.root)
        monkeypatch.setattr(bb, "SELF_CGROUP", self.self_cgroup)
        monkeypatch.setattr(bb, "_podman_host", info)
        monkeypatch.setattr(bb, "_limits", [])
        monkeypatch.setattr(bb, "_warned", set())
        monkeypatch.delenv("CONTAINER_HOST", raising=False)
        monkeypatch.setattr(bb.os, "geteuid", lambda: 1000)

    def test_read_without_podman(self) -> None:
        assert _podman_limits_memory() is True
        assert self.asked == 0

    def test_rootless_reads_its_own_cgroup(self) -> None:
        own = self.root / "user.slice/me/cgroup.controllers"
        own.write_text("pids\n")
        assert _podman_limits_memory() is False
        assert self.asked == 1

    def test_root_reads_the_top(self, monkeypatch: pytest.MonkeyPatch) -> None:
        (self.root / "user.slice/me/cgroup.controllers").write_text("\n")
        monkeypatch.setattr(bb.os, "geteuid", lambda: 0)
        assert _podman_limits_memory() is True
        assert self.asked == 0

    def test_podman_answers_where_the_files_do_not(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for text in ("12:memory:/me\n0::/me\n", ""):
            self.self_cgroup.write_text(text)
            assert bb._own_cgroup_controllers() == []
        self.self_cgroup.unlink()
        assert bb._own_cgroup_controllers() == []
        monkeypatch.setenv("CONTAINER_HOST", "ssh://elsewhere")
        self.self_cgroup.write_text("0::/user.slice/me\n")
        assert _podman_limits_memory() is False
        assert self.asked == 1


class TestKernelCharge:
    """Linking vmlinux and its BTF takes up to 6 GB, but no compiles run
    beside it, so a build is charged for the larger of the two."""

    @pytest.fixture(autouse=True)
    def _conf(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        conf = tmp_path / "ltvm.conf"
        monkeypatch.setattr(bb.site_config, "path", lambda: conf)
        monkeypatch.setattr(bb, "_usable_cpus", lambda: 28)
        monkeypatch.setattr(bb, "_meminfo", lambda: {"MemTotal": 24030})
        self.conf = conf

    def _plan(self, avail_mb: int, others: list[Holder]) -> Grant | None:
        return bb.plan(
            bb.settings("kernel"),
            base_mb=bb.BASE_MB,
            link_mb=bb.LINK_MB["kernel"],
            avail_mb=avail_mb,
            others=others,
        )

    def test_the_link_does_not_cost_compile_jobs(self) -> None:
        # was -j10 on a 28 thread host with 14 GB free
        assert self._plan(14 * 1024, []) == Grant(28, 8192)

    def test_many_jobs_cost_more_than_the_link(self) -> None:
        s = bb.settings("kernel")
        assert bb.charge(s, 28, 1024, 8192) == 8192
        assert bb.charge(s, 64, 1024, 8192) == 1024 + 64 * 256

    def test_waits_for_the_link_to_fit_beside_others(self) -> None:
        # 2403 MB of reserve and 8192 of the other build's
        assert self._plan(2403 + 2 * 8192 - 1, [_running(4, 8192)]) is None
        assert self._plan(2403 + 2 * 8192, [_running(4, 8192)]) == (
            Grant(14, 8192)
        )

    def test_alone_it_runs_without_room_for_the_link(self) -> None:
        g = self._plan(2403 + 1024 + 6 * 256, [])
        assert g == Grant(6, 8192)

    def test_a_configured_job_mb_is_every_kinds(self) -> None:
        assert bb.settings("kernel").job_mb == 256
        assert bb.settings("lustre").job_mb == 512
        self.conf.write_text("[build]\njob_mb = 700\n")
        assert bb.settings("kernel").job_mb == 700
