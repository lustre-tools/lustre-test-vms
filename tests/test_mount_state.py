"""mount_state: a passing job that leaves a Lustre setting changed does
not hand its mount to the next job."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import mount_state as ms
from ltvm_pkg import queue_summary, suite_run
from ltvm_pkg import suite_queue as sq
from tests.test_suite_queue import FakeOps, _job, _pass, _queue

SB = "ffff8a216d955000"

SAMPLE = f"""\
co1 debug_mb=21
co1 timeout=20
co1 llite.lustre-{SB}.statahead_max=128
co1 osc.lustre-OST0000-osc-{SB}.checksum_type=crc32 adler [t10ip4K]
co1 osc.lustre-OST0000-osc-MDT0000.max_rpcs_in_flight=8
# took_ms 2
"""


class TestParse:
    def test_names_lose_the_client_instance(self) -> None:
        values, took = ms.parse(SAMPLE)
        assert took == 2
        assert values == {
            "co1 debug_mb": "21",
            "co1 timeout": "20",
            "co1 llite.lustre-*.statahead_max": "128",
            "co1 osc.lustre-OST0000-osc-*.checksum_type": (
                "crc32 adler [t10ip4K]"
            ),
            "co1 osc.lustre-OST0000-osc-MDT0000.max_rpcs_in_flight": "8",
        }

    def test_a_remounted_client_is_no_change(self) -> None:
        a, _ = ms.parse(SAMPLE)
        b, _ = ms.parse(SAMPLE.replace(SB, "ffff9b0012345678"))
        assert ms.compare(a, b)["changed"] == []

    def test_two_mounts_are_kept_together(self) -> None:
        text = (
            f"c llite.lustre-{SB}.statahead_max=128\n"
            "c llite.lustre-ffff9b0012345678.statahead_max=0\n"
        )
        assert ms.parse(text)[0] == {
            "c llite.lustre-*.statahead_max": "0 | 128"
        }


class TestCheck:
    def _write(self, d: Path, name: str, text: str) -> Path:
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(text)
        return d / name

    def test_a_changed_setting(self, tmp_path: Path) -> None:
        base = self._write(tmp_path / "a", ms.START, SAMPLE)
        self._write(
            tmp_path / "b",
            ms.END,
            SAMPLE.replace("debug_mb=21", "debug_mb=512").replace(
                "co1 timeout=20\n", ""
            ),
        )
        out = ms.check(base, tmp_path / "b")
        assert out["changed"] == [
            {"name": "co1 debug_mb", "was": "21", "now": "512"}
        ]
        # recorded, but no change
        assert out["missing"] == ["co1 timeout"]
        assert out["took_ms"] == [2, 2]
        assert ms.describe(out) == "co1 debug_mb 21 to 512"

    def test_the_same_settings(self, tmp_path: Path) -> None:
        base = self._write(tmp_path / "a", ms.START, SAMPLE)
        self._write(tmp_path / "a", ms.END, SAMPLE)
        out = ms.check(base, tmp_path / "a")
        assert out["changed"] == [] and out["missing"] == []

    @pytest.mark.parametrize("which", [ms.START, ms.END])
    def test_no_sample_is_unchecked(self, tmp_path: Path, which: str) -> None:
        self._write(tmp_path, which, SAMPLE)
        out = ms.check(tmp_path / ms.START, tmp_path)
        assert "changed" not in out
        assert out["unchecked"].startswith("no sample")


class TestLtshHints:
    def test_modifies_of_the_file_and_the_subtest(self, tmp_path: Path) -> None:
        d = tmp_path / "lustre" / "tests" / "sanity.d"
        d.mkdir(parents=True)
        (d / "test_10.ltsh").write_text(
            "# ---\n# modifies: [mount]\n# subtests:\n#   10a:\n"
            "#     summary: x\n#     modifies: [fail_loc]\n#   10b:\n"
            "#     summary: y\n# ...\n\ntest_10a() {\n\t:\n}\n\n"
            "test_10b() {\n\t:\n}\n"
        )
        (d / "test_11.ltsh").write_text(
            "# ---\n# subtests:\n#   11:\n#     summary: z\n# ...\n"
            "test_11() {\n\t:\n}\n"
        )
        assert ms.ltsh_modifies(tmp_path, "sanity") == {
            "10a": {"mount", "fail_loc"},
            "10b": {"mount"},
        }
        assert ms.suspects(str(tmp_path), "sanity", ["9", "10a", "10b"]) == [
            "10a"
        ]


class TestGuest:
    def test_auster_copy_samples_after_setup_and_at_the_end(
        self, tmp_path: Path
    ) -> None:
        s = suite_run.run_script(
            "R",
            "/usr/lib64/lustre",
            "sanity",
            suite_run.RunOptions(keep_mounted=True),
        )
        sed = next(x for x in s.splitlines() if x.startswith("sed -E -e"))
        (tmp_path / "auster").write_text(
            "init_test_env\nsetup_if_needed\nrun_suites\n"
            "if [[ $RC -eq 0 ]]; then\n    cleanup_if_needed\nfi\n"
        )
        subprocess.run(
            ["bash", "-c", sed.replace("/root/ltvm-suite/R/auster", "out")],
            cwd=tmp_path,
            check=True,
        )
        d = suite_run.run_dir("R")
        assert (tmp_path / "out").read_text().splitlines() == [
            "init_test_env",
            f". {d}/exports.sh names {d}/exports.names; "
            f"setup_if_needed; . {d}/state.sh {d}/{ms.START}; "
            f"if grep -qsx yes {d}/reused; then . {d}/exports.sh load; "
            f"else . {d}/exports.sh save {d}/exports.names; fi; "
            f". {d}/drop-cache.sh {d}/drop-cache",
            "run_suites",
            "if [[ $RC -eq 0 ]]; then",
            f"    . {d}/state.sh {d}/{ms.END}",
            "fi",
        ]
        assert f"cat > {d}/state.sh <<'LTVM_STATE'" in s
        assert "cleanup_if_needed" not in suite_run.run_script(
            "R", "/usr/lib64/lustre", "sanity"
        )

    def test_sample_reads_every_node(self, tmp_path: Path) -> None:
        out = tmp_path / "state.start"
        stub = (
            "all_nodes() { echo n1,n2; }\n"
            "do_node() { [[ $1 == --quiet ]] && shift; local h=$1; shift;\n"
            '  [[ $h == n2 ]] && return 1; echo "debug_mb=21"; '
            'echo "$*" > cmd; }\n'
            "LCTL=lctl\n"
        )
        (tmp_path / "state.sh").write_text(ms.SAMPLE)
        subprocess.run(
            ["bash", "-c", f"{stub}. ./state.sh {out}; echo after"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
        lines = out.read_text().splitlines()
        assert lines[0] == "n1 debug_mb=21"
        assert lines[1].startswith("# took_ms ")
        assert "'osc.*.checksum_type'" in (tmp_path / "cmd").read_text()


class StateOps(FakeOps):
    """A job's script may carry the settings its run samples: start and
    end, as text, and whether the guest reused the mount."""

    def collect(self, vm: str, run_id: str, dest: Path) -> bool:
        super().collect(vm, run_id, dest)
        _, s = self.runs[run_id]
        for key, name in (("start", ms.START), ("end", ms.END)):
            if key in s:
                (dest / name).write_text(s[key])
        if "reused" in s:
            (dest / "reused").write_text(s["reused"] + "\n")
        return True


def _sample(debug_mb: int = 21) -> str:
    return SAMPLE.replace("debug_mb=21", f"debug_mb={debug_mb}")


class TestQueue:
    def _run(
        self, tmp_path: Path, plays: list[dict[str, Any]]
    ) -> tuple[sq.Queue, StateOps, list[str]]:
        jobs = [
            _job(f"sanity.{i + 1}of{len(plays)}", [str(i + 1)], 600 - i)
            for i in range(len(plays))
        ]
        ops = StateOps(
            {j["id"]: [{**_pass(j["tests"]), **p}] for j, p in zip(jobs, plays)}
        )
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        reused = [w.split()[1] for w, _ in ops.calls if w.startswith("reuse")]
        return q, ops, reused

    def test_a_job_that_leaves_a_change_ends_reuse(
        self, tmp_path: Path
    ) -> None:
        q, _, reused = self._run(
            tmp_path,
            [
                {"start": _sample(), "end": _sample()},
                {"reused": "yes", "start": _sample(), "end": _sample(512)},
                {"start": _sample(), "end": _sample()},
            ],
        )
        assert reused == ["sanity.2of3"]
        jobs = q.state["jobs"]
        st = jobs[1]["attempts"][0]["mount_state"]
        # compared with the sample taken after sanity.1of3 mounted
        assert st["base"] == str(
            Path(jobs[0]["attempts"][0]["dest"]) / ms.START
        )
        assert st["changed"] == [
            {"name": "co1 debug_mb", "was": "21", "now": "512"}
        ]
        assert st["left_by"] == "sanity.2of3"
        summary = queue_summary.summarize(q.qdir, q.state)
        assert summary["mount_state_changes"] == [
            {
                "job": "sanity.2of3",
                "vm": jobs[1]["attempts"][0]["vm"],
                "changed": st["changed"],
                "suspects": [],
            }
        ]
        assert summary["jobs"][1]["attempts"][0]["mount_state"] == st

    def test_drift_is_against_the_mount_not_the_last_job(
        self, tmp_path: Path
    ) -> None:
        """The second job starts on 512 and leaves 512: still a change
        from the mount's own sample."""
        q, _, reused = self._run(
            tmp_path,
            [
                {"start": _sample(), "end": _sample()},
                {"reused": "yes", "start": _sample(512), "end": _sample(512)},
                {"start": _sample(), "end": _sample()},
            ],
        )
        assert reused == ["sanity.2of3"]
        assert q.state["jobs"][1]["attempts"][0]["mount_state"]["changed"]

    def test_unchanged_settings_keep_the_mount(self, tmp_path: Path) -> None:
        q, _, reused = self._run(
            tmp_path,
            [
                {"start": _sample(), "end": _sample()},
                {"reused": "yes", "start": _sample(), "end": _sample()},
                {"reused": "yes", "start": _sample(), "end": _sample()},
            ],
        )
        assert reused == ["sanity.2of3", "sanity.3of3"]
        first = str(Path(q.state["jobs"][0]["attempts"][0]["dest"]) / ms.START)
        assert all(
            j["attempts"][0]["mount_state"]["base"] == first
            for j in q.state["jobs"]
        )
        assert (
            queue_summary.summarize(q.qdir, q.state)["mount_state_changes"]
            == []
        )

    def test_no_sample_leaves_reuse_as_it_was(self, tmp_path: Path) -> None:
        q, _, reused = self._run(tmp_path, [{}, {"reused": "yes"}, {}])
        assert reused == ["sanity.2of3", "sanity.3of3"]
        st = q.state["jobs"][0]["attempts"][0]["mount_state"]
        assert st["unchecked"] == "no sample after mount"
