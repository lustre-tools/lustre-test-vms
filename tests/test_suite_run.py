"""ltvm suite: the run.sh it writes, where it runs, how it reads a run's
state and its results.  ssh is mocked throughout; the shell it generates
is run here only against a scratch directory standing in for the guest."""

from __future__ import annotations

import argparse
import itertools
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from ltvm_pkg import (
    deploy,
    lustre_mount,
    suite_flake,
    suite_plan,
    suite_run,
    suite_trim,
    timewarp,
    vm_claim,
    vm_net,
)
from ltvm_pkg.vm_state import (
    ClusterInfo,
    ClusterNotFound,
    VMInfo,
    VMNotFound,
)
from tests.host_marks import needs_gnu_sed
from tests.ltvm_script import load_ltvm

FIXTURE = Path(__file__).parent / "fixtures" / "suite" / "results.yml"
RID = "sanity-20261008-120000"


def _auster_line(script: str) -> str:
    return next(x for x in script.splitlines() if "/auster -k" in x)


def test_trim_hook_preserves_the_logger_and_only_trims_after_fill(
    tmp_path: Path,
) -> None:
    (tmp_path / "cfg").mkdir()
    local = tmp_path / "cfg/local.sh"
    local.write_text("# layout remains here\n")
    assert suite_trim.enabled("sanity", "51")
    assert not suite_trim.enabled("sanity", "1 2 3")
    assert suite_trim.enabled("sanity-quota", "96")
    assert not suite_trim.enabled("quota", "96")
    for _ in range(2):
        subprocess.run(
            ["bash", "-ec", "\n".join(suite_trim.install_lines())],
            cwd=tmp_path,
            check=True,
        )
    assert local.read_text().count(suite_trim.MARK) == 1
    result = subprocess.run(
        [
            "bash",
            "-c",
            """
LTVM_TRIM_TARGETS=1
log_sub_test_end() { return 7; }
comma_list() { echo "$1"; }
all_server_nodes() { echo server; }
findmnt() { echo '/dev/vdb /mnt/mdt rw,osd=osd-ldiskfs'; }
timeout() { shift; printf '%s\\n' "$*"; }
export -f findmnt timeout
do_nodes() { printf '%s %s\\n' "$1" "$2"; eval "$3"; }
. cfg/local.sh
. cfg/local.sh
TESTSUITE=sanity TESTNAME=test_1
log_sub_test_end PASS; echo "rc=$?"
TESTNAME=test_51b
log_sub_test_end SKIP; echo "rc=$?"
log_sub_test_end PASS; echo "rc=$?"
""",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.splitlines() == [
        "rc=7",
        "rc=7",
        "--quiet server",
        "fstrim /mnt/mdt",
        "rc=7",
    ]


def _bash4() -> bool:
    r = subprocess.run(
        ["bash", "-c", "echo ${BASH_VERSINFO[0]}"],
        capture_output=True,
        text=True,
    )
    return r.stdout.strip().isdigit() and int(r.stdout) >= 4


@pytest.mark.skipif(not _bash4(), reason="associative arrays need bash 4")
def test_trim_targets_uses_one_native_trim_per_zfs_pool() -> None:
    result = subprocess.run(
        [
            "bash",
            "-c",
            """
findmnt() {
	printf '%s\\n' 'n@tcp:/lustre /mnt/lustre rw' \\
		'/dev/vdb /mnt/mdt rw,osd=osd-ldiskfs' \\
		'pool/ost0 /mnt/ost0 rw,osd=osd-zfs' \\
		'pool/ost1 /mnt/ost1 rw,osd=osd-zfs'
}
timeout() { shift; printf '%s\\n' "$*"; }
"""
            + suite_trim.TARGETS,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.splitlines() == [
        "fstrim /mnt/mdt",
        "zpool trim -w pool",
    ]


# -- run.sh ---------------------------------------------------------------


class TestRunScript:
    def test_default_recipe(self) -> None:
        s = suite_run.run_script(RID, "/usr/lib64/lustre", "sanity")
        lines = s.splitlines()
        d = f"/root/ltvm-suite/{RID}"
        assert lines[0] == "#!/bin/bash"
        assert lines[1] == f"echo $$ > {d}/pid"
        assert lines[2].startswith("cd /usr/lib64/lustre/tests ||")
        assert "export LUSTRE=/usr/lib64/lustre" in lines
        assert _auster_line(s) == (
            f"bash {d}/auster -k -v -r -H -d {d}/logs sanity"
        )
        assert lines[-1] == f"echo rc=$? > {d}/done"

    def test_disk_trim_leaves_config_owned_by_the_suite(self) -> None:
        s = suite_run.run_script(
            RID,
            "/usr/lib64/lustre",
            "sanity",
            suite_run.RunOptions(env=["CONFIG=cfg/site.sh"]),
            trim_targets=True,
        )
        assert _auster_line(s).startswith(
            "CONFIG=cfg/site.sh LTVM_TRIM_TARGETS=1 bash "
        )
        assert "cat >> cfg/local.sh" in s
        assert "export CONFIG=" not in s
        assert "timeout 10 fstrim /" in s

    def test_unmounts_and_clears_cleanup_dm_dev_before_auster(self) -> None:
        lines = suite_run.run_script(RID, "/usr/lib64/lustre", "sanity")
        lines_l = lines.splitlines()
        sed = next(i for i, x in enumerate(lines_l) if "CLEANUP_DM_DEV" in x)
        cleanup = next(
            i for i, x in enumerate(lines_l) if "llmountcleanup.sh" in x
        )
        auster = next(i for i, x in enumerate(lines_l) if "auster -k" in x)
        assert sed < cleanup < auster
        assert "CLEANUP_DM_DEV=false" in lines_l[sed]
        assert "cfg/local.sh" in lines_l[sed]

    def test_keep_mounted_drops_only_austers_last_cleanup(
        self, tmp_path: Path
    ) -> None:
        needs_gnu_sed()
        s = suite_run.run_script(
            RID,
            "/usr/lib64/lustre",
            "sanity",
            suite_run.RunOptions(keep_mounted=True),
        )
        d = f"/root/ltvm-suite/{RID}"
        sed = next(x for x in s.splitlines() if x.startswith("sed -E"))
        assert sed.endswith(f"auster > {d}/auster")
        last = s.splitlines()[-2]
        assert last.startswith(f"bash {d}/auster -k -v -r -H")
        (tmp_path / "auster").write_text(
            "setup_if_needed\nrun_suites\nRC=$?\n"
            "if [[ $RC -eq 0 ]]; then\n    cleanup_if_needed\nfi\n"
        )
        subprocess.run(
            ["bash", "-c", sed.replace(f"{d}/auster", "out")],
            cwd=tmp_path,
            check=True,
        )
        out = (tmp_path / "out").read_text()
        assert "cleanup_if_needed" not in out
        assert "setup_if_needed" in out
        subprocess.run(["bash", "-n", str(tmp_path / "out")], check=True)

    def test_mount_only_stops_auster_after_its_setup(
        self, tmp_path: Path
    ) -> None:
        needs_gnu_sed()
        s = suite_run.run_script(
            RID,
            "/usr/lib64/lustre",
            "sanity",
            suite_run.RunOptions(keep_mounted=True, mount_only=True),
        )
        d = f"/root/ltvm-suite/{RID}"
        assert "llmountcleanup.sh" in s
        assert s.splitlines()[-2].startswith(f"bash {d}/auster -k -v -r")
        sed = next(x for x in s.splitlines() if x.startswith("sed -E"))
        (tmp_path / "auster").write_text(
            "setup_if_needed\nrun_suites\nRC=$?\n"
            "if [[ $RC -eq 0 ]]; then\n    cleanup_if_needed\nfi\n"
        )
        subprocess.run(
            ["bash", "-c", sed.replace(f"{d}/auster", "out")],
            cwd=tmp_path,
            check=True,
        )
        first = (tmp_path / "out").read_text().splitlines()[0]
        assert first == (
            f". {d}/exports.sh names {d}/exports.names; "
            f"setup_if_needed; . {d}/state.sh {d}/state.start; "
            f"if grep -qsx yes {d}/reused; then . {d}/exports.sh load; "
            f"else . {d}/exports.sh save {d}/exports.names; fi; "
            f". {d}/drop-cache.sh {d}/drop-cache; exit 0"
        )
        with pytest.raises(ValueError):
            suite_run.run_script(
                RID, "/x", "sanity", suite_run.RunOptions(mount_only=True)
            )

    @pytest.mark.skipif(not _bash4(), reason="extglob in [[ ]] needs bash 4")
    def test_a_run_on_a_kept_mount_inherits_what_setup_exported(
        self, tmp_path: Path
    ) -> None:
        # conf-sanity 71a raced differently on a fork: with ost2_FSTRIM
        # unset, the first start of ost2 trims it.
        (tmp_path / "h").write_text(
            suite_run.MOUNT_EXPORTS_HOOK.replace(
                suite_run.MOUNT_EXPORTS, str(tmp_path / "saved")
            )
        )
        setup = (
            "set -e; export OLD=1 HOST=template; . ./h names n; "
            "export ost1_FSTRIM=yes mds1_opt='-o a,b  c' EMPTY= HOST=x\n"
            "export LINES2=$'a\\nb' svc=setup; declare -ax ARR=(1 2)\n"
            ". ./h save n"
        )
        run = (
            "set -e; export svc=own; plain=1; . ./h load; "
            "bash -c 'for v in OLD HOST ost1_FSTRIM mds1_opt EMPTY LINES2 "
            'svc ARR ltvm_name; do printf "%s=%q\\n" $v "${!v-unset}"; '
            "done'"
        )
        env = {"PATH": "/usr/bin:/bin"}
        subprocess.run(["bash", "-c", setup], cwd=tmp_path, env=env, check=True)
        out = subprocess.run(
            ["bash", "-c", run],
            cwd=tmp_path,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        assert out == [
            "OLD=unset",
            "HOST=unset",
            "ost1_FSTRIM=yes",
            r"mds1_opt=-o\ a\,b\ \ c",
            "EMPTY=''",
            r"LINES2=$'a\nb'",
            "svc=own",
            "ARR=unset",
            "ltvm_name=unset",
        ]

    def test_a_mount_without_its_exports_is_not_reused(self) -> None:
        need = f"[[ -r {suite_run.MOUNT_EXPORTS} ]] &&\n"
        for fork_mount in (None, "export mds1_dev=x\n"):
            assert need in suite_run.run_script(
                RID,
                "/usr/lib64/lustre",
                "sanity",
                suite_run.RunOptions(reuse=True, fork_mount=fork_mount),
            )
        # It is made only where the suite runs, and a fork checks the
        # mount on every client.
        assert suite_run.MOUNT_EXPORTS not in suite_run.REUSE_CHECK

    def test_fork_reuses_the_checked_mount(self) -> None:
        exports = "export mds1_dev=/dev/mapper/mds1_flakey\n"
        s = suite_run.run_script(
            RID,
            "/usr/lib64/lustre",
            "sanity",
            suite_run.RunOptions(reuse=True, fork_mount=exports),
        )
        assert exports in s
        assert "mounted.env" in s
        assert "check servers" not in s
        assert "llmountcleanup.sh" not in s

    def test_fresh_template_formats_and_mounts_once(self) -> None:
        s = suite_run.run_script(
            RID,
            "/usr/lib64/lustre",
            "sanity",
            suite_run.RunOptions(
                keep_mounted=True, mount_only=True, fresh_mount=True
            ),
        )
        assert "llmountcleanup.sh" not in s
        assert "state.start" not in s
        assert "/auster -k -v -r" in s
        assert "/drop-cache; exit 0" in s

    @pytest.mark.parametrize(
        ("options", "written"),
        [
            ({}, True),
            # A template of an image's own Lustre is never deployed to.
            (
                {
                    "keep_mounted": True,
                    "mount_only": True,
                    "fresh_mount": True,
                },
                True,
            ),
            ({"reuse": True, "fork_mount": "export A=1\n"}, False),
        ],
        ids=["ordinary", "template", "fork"],
    )
    def test_start_writes_the_disk_layout_before_formatting(
        self,
        monkeypatch: pytest.MonkeyPatch,
        options: dict[str, Any],
        written: bool,
    ) -> None:
        class Launched(Exception):
            pass

        def launch(*_a: Any, **_kw: Any) -> str:
            raise Launched

        target = suite_run.SuiteTarget("vm", "vm", "vm", ["vm"])
        vm = suite_run.VMInfo("vm", "10.0.0.1", os_id="rocky9")
        monkeypatch.setattr(suite_run.VMInfo, "load", lambda name: vm)
        layouts = []
        monkeypatch.setattr(
            suite_run, "_ensure_layout", lambda t, *_a: layouts.append(t.name)
        )
        monkeypatch.setattr(suite_run, "_ssh", FakeGuest())
        monkeypatch.setattr(suite_run, "run_script", launch)
        with pytest.raises(Launched):
            suite_run.start(
                target, RID, "sanity", suite_run.RunOptions(**options)
            )
        assert layouts == (["vm"] if written else [])

    def test_every_run_drops_the_page_cache_after_its_setup(
        self, tmp_path: Path
    ) -> None:
        needs_gnu_sed()
        s = suite_run.run_script(RID, "/usr/lib64/lustre", "sanity")
        d = f"/root/ltvm-suite/{RID}"
        assert suite_run.DROP_CACHE_HOOK.rstrip("\n") in s
        sed = next(x for x in s.splitlines() if x.startswith("sed -E"))
        (tmp_path / "auster").write_text(
            "setup_if_needed\nrun_suites\nRC=$?\n"
            "if [[ $RC -eq 0 ]]; then\n    cleanup_if_needed\nfi\n"
        )
        subprocess.run(
            ["bash", "-c", sed.replace(f"{d}/auster", "out")],
            cwd=tmp_path,
            check=True,
        )
        out = (tmp_path / "out").read_text().splitlines()
        assert out[0] == (
            f"setup_if_needed; . {d}/drop-cache.sh {d}/drop-cache"
        )
        assert "    cleanup_if_needed" in out

    @pytest.mark.parametrize("rc", [0, 1])
    def test_drop_cache_hook_never_fails_auster(
        self, tmp_path: Path, rc: int
    ) -> None:
        """Sourced under set -e, it reaches every node through do_nodes,
        records how that went, and auster carries on either way."""
        hook = tmp_path / "drop-cache.sh"
        hook.write_text(suite_run.DROP_CACHE_HOOK)
        script = (
            "set -e\n"
            "all_nodes() { echo n1,n2; }\n"
            'comma_list() { echo "$*"; }\n'
            f"do_nodes() {{ printf '%s\\n' \"$@\" > {tmp_path}/args; "
            f"return {rc}; }}\n"
            f". {hook} {tmp_path}/result\n"
            "echo after\n"
        )
        r = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, timeout=30
        )
        assert r.returncode == 0 and r.stdout == "after\n"
        nodes, command = (tmp_path / "args").read_text().split("\n", 1)
        assert nodes == "n1,n2"
        assert "[[ ! -e /run/ltvm-root-trimmed ]]" in command
        assert "timeout 10 fstrim /" in command
        assert "sync -f /; echo 1 > /proc/sys/vm/drop_caches" in command
        assert re.fullmatch(
            rf"rc={rc} ms=\d+\n", (tmp_path / "result").read_text()
        )

    def test_reuse_checks_then_falls_back_to_the_cleanup(self) -> None:
        s = suite_run.run_script(
            RID,
            "/usr/lib64/lustre",
            "sanity",
            suite_run.RunOptions(
                env=["SHARED_KEY=true"], keep_mounted=True, reuse=True
            ),
        )
        lines = s.splitlines()
        check = next(i for i, x in enumerate(lines) if "init_test_env" in x)
        cleanup = next(
            i for i, x in enumerate(lines) if "llmountcleanup.sh" in x
        )
        auster = next(i for i, x in enumerate(lines) if "auster -k" in x)
        assert check < cleanup < auster
        assert lines[cleanup].lstrip().startswith("{ echo no >")
        # the check sees the suite's environment
        assert any(
            x.lstrip().startswith("SHARED_KEY=true bash -c") for x in lines
        )

    @pytest.mark.parametrize(
        "kw",
        [{}, {"keep_mounted": True}, {"keep_mounted": True, "reuse": True}],
    )
    def test_every_run_exports_the_default_debug_buffer(
        self, tmp_path: Path, kw: dict[str, bool]
    ) -> None:
        """DEBUG_SIZE is libcfs's default, 5 MB per possible CPU, on
        every run, so test-framework puts back a buffer a test resized
        (sanity 63c: 512 MB) instead of leaving it."""
        s = suite_run.run_script(
            RID, "/usr/lib64/lustre", "sanity", suite_run.RunOptions(**kw)
        )
        lines = s.splitlines()
        export = suite_run.DEBUG_SIZE_EXPORT.splitlines()
        i = lines.index(export[0])
        assert lines[i : i + len(export)] == export
        auster = next(j for j, x in enumerate(lines) if "auster -k" in x)
        assert i < auster
        possible = tmp_path / "possible"
        script = suite_run.DEBUG_SIZE_EXPORT.replace(
            "/sys/devices/system/cpu/possible", str(possible)
        )
        for text, size in (
            ("0-3\n", "20"),
            ("0\n", "5"),
            ("0-1,4-5\n", "20"),
            (None, ""),
        ):
            if text is None:
                possible.unlink()
            else:
                possible.write_text(text)
            r = subprocess.run(
                ["bash", "-c", script + '\necho "${DEBUG_SIZE-}"'],
                capture_output=True,
                text=True,
                check=True,
                env={"PATH": "/usr/bin:/bin"},
            )
            assert r.stdout.strip() == size

    def test_a_given_debug_size_wins(self) -> None:
        s = suite_run.run_script(
            RID,
            "/usr/lib64/lustre",
            "sanity",
            suite_run.RunOptions(env=["DEBUG_SIZE=64"]),
        )
        assert any(
            x.startswith("DEBUG_SIZE=64 ") and "auster -k" in x
            for x in s.splitlines()
        )

    def test_reuse_check_exports_the_mapper_devices(
        self, tmp_path: Path
    ) -> None:
        """The exports auster's own setup leaves (export_dm_dev),
        checked against a stand-in for the framework."""
        (tmp_path / "test-framework.sh").write_text(
            "init_test_env() { MOUNT=/mnt/lustre; LFS=true; }\n"
            "is_mounted() { [[ $1 == /mnt/lustre ]]; }\n"
            "combined_mgs_mds() { true; }\n"
            "get_facets() { echo ost1,ost2,mds1; }\n"
            "dm_facet_devpath() { echo /dev/mapper/${1}_flakey; }\n"
            "is_dm_dev() { [[ $1 != ost2 ]]; }\n"
            "facet_device_alias() { echo $1; }\n"
            "facet_device() { echo /dev/raw-$1; }\n"
        )
        r = subprocess.run(
            ["bash", "-c", suite_run.REUSE_CHECK],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin", "mds1failover_dev": "/dev/raw-mds1"},
        )
        assert r.returncode == 0, r.stderr
        assert r.stdout.splitlines() == [
            "export mgsfailover_dev=/dev/raw-mds1",
            "export ost1_dev_saved=/dev/raw-ost1 ost1_dev=/dev/mapper/ost1_flakey",
            "export ost1failover_dev_saved=/dev/raw-ost1"
            " ost1failover_dev=/dev/mapper/ost1_flakey",
            "export mds1_dev_saved=/dev/raw-mds1 mds1_dev=/dev/mapper/mds1_flakey",
            "export mds1failover_dev_saved=/dev/raw-mds1"
            " mds1failover_dev=/dev/mapper/mds1_flakey",
        ]

    def test_reuse_check_fails_when_unmounted(self, tmp_path: Path) -> None:
        (tmp_path / "test-framework.sh").write_text(
            "init_test_env() { MOUNT=/mnt/lustre; LFS=true; }\n"
            "is_mounted() { false; }\n"
        )
        r = subprocess.run(
            ["bash", "-c", suite_run.REUSE_CHECK],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert r.returncode == 1
        assert r.stdout == ""

    def test_no_reformat_keeps_h(self) -> None:
        s = suite_run.run_script(
            RID,
            "/usr/lib64/lustre",
            "sanity",
            suite_run.RunOptions(reformat=False),
        )
        argv = shlex.split(_auster_line(s))
        assert "-r" not in argv
        assert "-H" in argv

    def test_slow_is_a_flag_and_the_suite_stays_positional(self) -> None:
        s = suite_run.run_script(
            RID, "/usr/lib64/lustre", "sanity", suite_run.RunOptions(slow=True)
        )
        argv = shlex.split(_auster_line(s))
        assert argv[:7] == [
            "bash",
            f"/root/ltvm-suite/{RID}/auster",
            "-k",
            "-v",
            "-s",
            "-r",
            "-H",
        ]
        assert argv[argv.index("-s") + 1] != "sanity"
        assert argv[-1] == "sanity"

    def test_only_is_one_quoted_word(self) -> None:
        s = suite_run.run_script(
            RID,
            "/usr/lib64/lustre",
            "sanity",
            suite_run.RunOptions(only="42a 39r"),
        )
        line = _auster_line(s)
        assert line.endswith("sanity --only '42a 39r'")
        argv = shlex.split(line)
        assert argv[-2:] == ["--only", "42a 39r"]

    def test_stop_on_error_follows_the_suite(self) -> None:
        s = suite_run.run_script(
            RID,
            "/usr/lib64/lustre",
            "sanity",
            suite_run.RunOptions(only="56x 56y", stop_on_error="56x,56y"),
        )
        argv = shlex.split(_auster_line(s))
        assert argv[-5:] == [
            "sanity",
            "--only",
            "56x 56y",
            "--stop-on-error",
            "56x,56y",
        ]

    def test_range_and_except_are_auster_options(self) -> None:
        s = suite_run.run_script(
            RID,
            "/usr/lib64/lustre",
            "sanity",
            suite_run.RunOptions(
                except_="39r 42a", start_at="56", stop_at="130"
            ),
        )
        argv = shlex.split(_auster_line(s))
        i = argv.index("sanity")
        assert argv[i + 1 :] == [
            "--except",
            "39r 42a",
            "--start-at",
            "56",
            "--stop-at",
            "130",
        ]

    def test_selection_env_is_taken_out(self) -> None:
        rest, sel = suite_run.split_selection(
            [
                "START_AT=56",
                "SHARED_KEY=true",
                "STOP_AT=130",
                "ONLY=1 2",
                "EXCEPT=3",
                "START_AT_X=1",
            ]
        )
        assert rest == ["SHARED_KEY=true", "START_AT_X=1"]
        assert sel == {
            "start_at": "56",
            "stop_at": "130",
            "only": "1 2",
            "except_": "3",
        }

    def test_empty_selection_env_is_dropped(self) -> None:
        rest, sel = suite_run.split_selection(["ONLY="])
        assert rest == [] and sel == {}

    def test_env_prefixes_auster_quoted(self) -> None:
        s = suite_run.run_script(
            RID,
            "/usr/lib64/lustre",
            "sanity-sec",
            suite_run.RunOptions(env=["SHARED_KEY=true", "ODD=a b;c"]),
        )
        line = _auster_line(s)
        assert line.startswith(
            f"SHARED_KEY=true ODD='a b;c' bash /root/ltvm-suite/{RID}/auster "
        )

    def test_debian_libdir(self) -> None:
        s = suite_run.run_script(RID, "/usr/lib/lustre", "sanity")
        assert "cd /usr/lib/lustre/tests ||" in s

    def test_bad_env_is_refused(self) -> None:
        with pytest.raises(SystemExit):
            suite_run.env_assignments(["NOEQUALS"])
        with pytest.raises(SystemExit):
            suite_run.env_assignments(["1X=y"])

    @pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
    @needs_gnu_sed
    def test_script_runs_the_recipe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Run the generated run.sh against a fake tests dir: the sed
        rewrites an old CLEANUP_DM_DEV=true, cleanup runs first, auster
        gets exactly the argv and env, and done records its status."""
        root = tmp_path / "suite"
        monkeypatch.setattr(suite_run, "SUITE_ROOT", str(root))
        libdir = tmp_path / "lustre"
        tests = libdir / "tests"
        (tests / "cfg").mkdir(parents=True)
        (tests / "cfg" / "local.sh").write_text(
            "OSTCOUNT=2\nCLEANUP_DM_DEV=true\n"
        )
        (tests / "llmountcleanup.sh").write_text(
            f"echo cleanup >> {tmp_path}/order\n"
        )
        auster = tests / "auster"
        auster.write_text(
            "#!/bin/bash\n"
            f"echo auster >> {tmp_path}/order\n"
            f'printf "%s\\n" "$@" > {tmp_path}/argv\n'
            f'echo "$SHARED_KEY" > {tmp_path}/env\n'
            "exit 3\n"
        )
        auster.chmod(0o755)
        d = root / RID
        d.mkdir(parents=True)
        # Not this host's: run.sh asks it for the clients to unmount.
        lctl = tmp_path / "bin" / "lctl"
        lctl.parent.mkdir()
        lctl.write_text("#!/bin/sh\n")
        lctl.chmod(0o755)
        script = suite_run.run_script(
            RID,
            str(libdir),
            "sanity",
            suite_run.RunOptions(only="42a 39r", env=["SHARED_KEY=true"]),
        )
        (d / "run.sh").write_text(script)
        subprocess.run(
            ["bash", str(d / "run.sh")],
            check=True,
            timeout=30,
            env={**os.environ, "PATH": f"{lctl.parent}:{os.environ['PATH']}"},
        )

        assert (tests / "cfg" / "local.sh").read_text() == (
            "OSTCOUNT=2\nCLEANUP_DM_DEV=false\n"
        )
        assert (tmp_path / "order").read_text() == "cleanup\nauster\n"
        assert (tmp_path / "argv").read_text().splitlines() == [
            "-k",
            "-v",
            "-r",
            "-H",
            "-d",
            f"{d}/logs",
            "sanity",
            "--only",
            "42a 39r",
        ]
        assert (tmp_path / "env").read_text() == "true\n"
        assert (d / "done").read_text() == "rc=3\n"
        assert (d / "pid").read_text().strip().isdigit()


class TestLaunchCommand:
    def test_detached_under_a_session_keyring(self) -> None:
        cmd = suite_run.launch_command(RID)
        d = f"/root/ltvm-suite/{RID}"
        assert (
            f"setsid nohup keyctl session - bash {d}/run.sh "
            f"> {d}/out 2>&1 < /dev/null &"
        ) in cmd
        # a fresh directory: an existing run is never overwritten
        assert f"\nmkdir {d}\n" in cmd
        assert f"cat > {d}/run.sh" in cmd
        assert f"date +%s > {d}/started" in cmd


# -- where it runs ----------------------------------------------------------


def _cluster(*nodes: tuple[str, list[str]]) -> ClusterInfo:
    return ClusterInfo(
        name="co9", nodes=[{"name": n, "roles": r} for n, r in nodes]
    )


class TestTarget:
    def test_local_node_is_the_first_client(self) -> None:
        c = _cluster(
            ("co9-mds", ["mgs", "mds"]),
            ("co9-oss", ["oss"]),
            ("co9-c1", ["client"]),
            ("co9-c2", ["client"]),
        )
        assert c.local_node().name == "co9-c1"

    def test_local_node_without_clients_is_the_mgs(self) -> None:
        c = _cluster(("co9-oss", ["oss"]), ("co9-mds", ["mgs", "mds"]))
        assert c.local_node().name == "co9-mds"

    def test_cluster_runs_on_its_first_client(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        c = _cluster(
            ("co9-mds", ["mgs", "mds"]),
            ("co9-oss", ["oss"]),
            ("co9-c1", ["client"]),
        )
        monkeypatch.setattr(suite_run.ClusterInfo, "load", lambda name: c)
        t = suite_run.resolve_target("co9")
        assert (t.kind, t.exec_node) == ("cluster", "co9-c1")
        assert t.nodes == ["co9-mds", "co9-oss", "co9-c1"]

    def test_single_vm(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def no_cluster(name: str) -> ClusterInfo:
            raise ClusterNotFound(name)

        monkeypatch.setattr(suite_run.ClusterInfo, "load", no_cluster)
        monkeypatch.setattr(
            suite_run.VMInfo, "load", lambda name: suite_run.VMInfo(name, "x")
        )
        t = suite_run.resolve_target("co1-single")
        assert (t.kind, t.exec_node, t.nodes) == (
            "vm",
            "co1-single",
            ["co1-single"],
        )

    def test_neither(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def no_cluster(name: str) -> ClusterInfo:
            raise ClusterNotFound(name)

        def no_vm(name: str) -> Any:
            raise VMNotFound(name)

        monkeypatch.setattr(suite_run.ClusterInfo, "load", no_cluster)
        monkeypatch.setattr(suite_run.VMInfo, "load", no_vm)
        with pytest.raises(suite_run.TargetNotFound):
            suite_run.resolve_target("nope")


# -- results.yml ------------------------------------------------------------


class TestResults:
    def test_parse(self) -> None:
        suites = suite_run.parse_results(FIXTURE.read_text())
        assert [s["name"] for s in suites] == ["sanity", "sanity-compr"]
        sanity = suites[0]
        assert sanity["status"] == "FAIL"
        assert sanity["duration"] == "62"
        by_name = {t["name"]: t for t in sanity["subtests"]}
        assert by_name["test_39r"] == {
            "name": "test_39r",
            "status": "FAIL",
            "duration": "12",
            "return_code": "1",
            "error": "atime not updated on disk",
        }
        assert by_name["test_78"]["error"] == "local OST"

    def test_nested_suite_status_goes_to_the_outer_test(self) -> None:
        compr = suite_run.parse_results(FIXTURE.read_text())[1]
        subs = compr["subtests"]
        assert [t["name"] for t in subs] == [
            "test_sanity",
            "test_setup",
            "test_cleanup",
            "test_1000",
            "test_2",
        ]
        assert subs[0]["status"] == "PASS"
        assert subs[0]["duration"] == "6"
        assert subs[2]["duration"] == "0"
        assert "status" not in subs[4]

    def test_summarize(self, tmp_path: Path) -> None:
        logs = tmp_path / "logs" / "2026-10-08" / "120000"
        logs.mkdir(parents=True)
        shutil.copy(FIXTURE, logs / "results.yml")
        s = suite_run.summarize(tmp_path)
        # setup and cleanup rows, the nested suite's included, apart.
        assert s["counts"] == {"PASS": 2, "FAIL": 1, "SKIP": 2}
        assert s["framework"] == {"PASS": 4}
        assert [(f["suite"], f["name"]) for f in s["failures"]] == [
            ("sanity", "test_39r")
        ]
        assert [(u["suite"], u["name"]) for u in s["unfinished"]] == [
            ("sanity-compr", "test_2")
        ]
        assert s["results_files"] == [str(logs / "results.yml")]

    def test_summarize_without_results(self, tmp_path: Path) -> None:
        s = suite_run.summarize(tmp_path)
        assert s["counts"] == {} and s["results_files"] == []

    def test_rsync_skips_debug_logs(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(
            suite_run.VMInfo,
            "load",
            lambda name: suite_run.VMInfo(name, "10.0.0.9"),
        )
        t = suite_run.SuiteTarget("co1", "vm", "co1", ["co1"])
        argv = suite_run.rsync_argv(t, RID, tmp_path)
        assert argv[argv.index("--exclude") + 1] == "*.debug_log.*"
        assert argv[-2] == f"root@10.0.0.9:/root/ltvm-suite/{RID}/"
        assert argv[-1] == f"{tmp_path}/"
        argv = suite_run.rsync_argv(t, RID, tmp_path, debug_logs=True)
        assert "--exclude" not in argv

    def test_collect_rsync_has_an_io_timeout(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Without an overall timeout too: the queue's usual copy."""
        monkeypatch.setattr(
            suite_run.VMInfo,
            "load",
            lambda name: suite_run.VMInfo(name, "10.0.0.9"),
        )
        argvs: list[list[str]] = []

        def run(argv: list[str], **kw: Any) -> Any:
            argvs.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(suite_run.subprocess, "run", run)
        t = suite_run.SuiteTarget("co1", "vm", "co1", ["co1"])
        suite_run.collect(t, RID, tmp_path, count=False)
        suite_run.collect(t, RID, tmp_path, count=False, timeout=60)
        assert [a.count("--timeout=300") for a in argvs] == [1, 1]

    def test_collect_counts_the_debug_logs_it_left(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(
            suite_run.VMInfo,
            "load",
            lambda name: suite_run.VMInfo(name, "10.0.0.9"),
        )
        monkeypatch.setattr(
            suite_run.subprocess,
            "run",
            lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""),
        )
        finds: list[str] = []

        def fake_ssh(node: str, command: str, **kw: Any) -> Any:
            finds.append(command)
            out = f"{3 * 2**20}\n{2**20}\n"
            return subprocess.CompletedProcess([], 0, out, "")

        monkeypatch.setattr(suite_run, "_ssh", fake_ssh)
        t = suite_run.SuiteTarget("co1", "vm", "co1", ["co1"])
        skipped = suite_run.collect(t, RID, tmp_path)
        assert skipped == (2, 4 * 2**20)
        assert "*.debug_log.*" in finds[0]
        suite_run.print_summary(
            suite_run.RunStatus(RID, "done", rc=0),
            suite_run.summarize(tmp_path),
            tmp_path,
            skipped,
        )
        out = capsys.readouterr().out
        assert "2 debug log(s) (4 MiB) not copied; --debug-logs" in out

        finds.clear()
        assert suite_run.collect(t, RID, tmp_path, debug_logs=True) is None
        assert finds == []
        assert suite_run.collect(t, RID, tmp_path, count=False) is None
        assert finds == []


# -- status -----------------------------------------------------------------


def _run(rc: str = "", alive: bool = False, started: int = 1000) -> dict:
    return {
        "id": RID,
        "rc": rc,
        "alive": alive,
        "started": started,
        "current": "",
    }


class TestClassify:
    def test_done(self) -> None:
        s = suite_run.classify(_run(rc="0"), 2000, {"co1": 5000})
        assert (s.state, s.rc, s.age) == ("done", 0, 1000)
        assert s.label() == "done rc=0"

    def test_running(self) -> None:
        s = suite_run.classify(_run(alive=True), 2000, {"co1": 5000})
        assert s.state == "running"
        assert s.rebooted == [] and s.warnings() == []

    def test_died(self) -> None:
        s = suite_run.classify(_run(), 2000, {"co1": 5000})
        assert s.state == "died"
        assert s.rebooted == []

    def test_died_in_a_reboot(self) -> None:
        s = suite_run.classify(_run(), 2000, {"co1": 300})
        assert s.state == "died"
        assert s.rebooted == ["co1"]
        assert "crash-collect co1" in s.warnings()[0]

    def test_a_server_rebooted_under_a_running_suite(self) -> None:
        s = suite_run.classify(
            _run(alive=True),
            2000,
            {"co2-c1": 9000, "co2-oss": 120, "co2-mds": None},
        )
        assert s.state == "running"
        assert s.rebooted == ["co2-oss"]
        assert s.unreachable == ["co2-mds"]

    def test_a_power_cycle_from_the_suite_is_not_a_crash(self) -> None:
        run = _run(alive=True) | {
            "boots": {"co2-mds": "a", "co2-oss": "b"},
            "powered": {"co2-mds"},
        }
        s = suite_run.classify(
            run,
            2000,
            {"co2-mds": 120, "co2-oss": 120},
            {"co2-mds": "x", "co2-oss": "y"},
        )
        assert s.rebooted == ["co2-oss"]

    def test_a_forked_node_is_powered_by_its_guests_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The guests of a cluster fork keep the template's names.
        for node, guest in (("vf1-c1", "t-c1"), ("vf1-mds", "t-mds")):
            VMInfo(
                node, "10.77.0.100", fork_ram="ram", fork_hostname=guest
            ).save()

        def ssh(node: str, command: str, **kw: Any) -> Any:
            out = "9000\nnew\n"
            if node == "vf1-c1":
                out = (
                    "node\t2000\t9000\tc\npower\t1500\tt-mds\n"
                    f"run\t{RID}\t\t1\t1000\t\tvf1-c1=c vf1-mds=old\n"
                )
            return subprocess.CompletedProcess([], 0, out, "")

        monkeypatch.setattr(suite_run, "_ssh", ssh)
        t = suite_run.SuiteTarget(
            "vf1", "cluster", "vf1-c1", ["vf1-c1", "vf1-mds"]
        )
        assert suite_run.query(t, RID)[0].rebooted == []

    def test_power_lines_count_from_the_start_of_the_run(self) -> None:
        out = (
            "node\t2000\t9000\tid\n"
            "power\t900\tco2-oss\n"
            "power\t1500\tco2-mds\n"
            "run\tsanity-a\t\t1\t1000\t\n"
        )
        runs = suite_run.parse_probe(out)[2]
        assert runs[0]["powered"] == {"co2-mds"}
        assert runs[0]["crashed_off"] == set()

    def test_a_node_crashed_for_want_of_power_control_is_reported(
        self,
    ) -> None:
        """ltvm-power's fallback: no crash of the node's own, but not the
        power cut that the run asked for either."""
        out = (
            "node\t2000\t9000\tid\n"
            "power\t1500\tco2-mds\thost\n"
            "power\t1500\tco2-mds\tcrash\n"
            "power\t1600\tco2-oss\thost\n"
            "run\tsanity-a\t\t1\t1000\t\tco2-mds=old co2-oss=old\n"
        )
        now, _, runs = suite_run.parse_probe(out)
        s = suite_run.classify(
            runs[0], now, {}, {"co2-mds": "new", "co2-oss": "new"}
        )
        assert s.rebooted == []
        assert s.crashed_off == ["co2-mds"]
        (warning,) = s.warnings()
        assert "co2-mds was crashed, not powered off" in warning

    def test_a_reboot_after_the_run_finished_is_not_a_crash(self) -> None:
        s = suite_run.classify(_run(rc="1"), 2000, {"co1": 300})
        assert (s.state, s.rc, s.rebooted) == ("done", 1, [])

    def test_parse_probe(self) -> None:
        out = (
            "node\t2000\t5000\n"
            f"run\t{RID}\t\t1\t1000\t== sanity test 42a: x ===\n"
            "run\tsanity-old\t0\t0\t10\t\n"
        )
        now, up, runs = suite_run.parse_probe(out)
        assert (now, up) == (2000, 5000)
        assert runs[0] == {
            "id": RID,
            "rc": "",
            "alive": True,
            "started": 1000,
            "current": "== sanity test 42a: x ===",
            "boots": {},
            "clock_stopped": False,
            "progress": {},
            "powered": set(),
            "crashed_off": set(),
        }
        assert runs[1]["rc"] == "0" and not runs[1]["alive"]

    def test_parse_probe_boot_ids(self) -> None:
        out = (
            "node\t2000\t5000\tb-now\n"
            f"run\t{RID}\t\t1\t1000\t\tco2-c1=b-c1 co2-oss=b-oss \n"
        )
        assert suite_run.probe_boot_id(out) == "b-now"
        runs = suite_run.parse_probe(out)[2]
        assert runs[0]["boots"] == {"co2-c1": "b-c1", "co2-oss": "b-oss"}

    def test_a_node_booted_just_before_the_run_did_not_crash(self) -> None:
        """Regression: after `cluster start`, a clock step in the guest
        made the run look older than the nodes, and status called two
        healthy nodes crashed."""
        run = dict(_run(alive=True), boots={"co2-oss": "b1", "co2-c2": "b2"})
        s = suite_run.classify(
            run,
            9000,
            {"co2-oss": 120, "co2-c2": 120},
            {"co2-oss": "b1", "co2-c2": "b2"},
        )
        assert s.rebooted == [] and s.warnings() == []

    def test_a_new_boot_id_is_a_crash(self) -> None:
        run = dict(_run(), boots={"co2-oss": "b1", "co2-c2": "b2"})
        s = suite_run.classify(
            run,
            2000,
            {"co2-oss": 9000, "co2-c2": None},
            {"co2-oss": "b1-new", "co2-c2": None},
        )
        assert s.rebooted == ["co2-oss"]
        assert s.unreachable == ["co2-c2"]

    def test_launch_records_boot_ids(self, tmp_path: Path) -> None:
        cmd = suite_run.launch_command(RID, {"co2-c1": "b-c1", "co2-oss": "b2"})
        d = f"/root/ltvm-suite/{RID}"
        line = next(x for x in cmd.splitlines() if x.endswith("/boots"))
        line = line.replace(d, str(tmp_path))
        subprocess.run(["bash", "-c", line], check=True)
        assert (tmp_path / "boots").read_text() == "co2-c1=b-c1\nco2-oss=b2\n"

    @pytest.mark.skipif(
        not Path("/proc/self/cmdline").exists(), reason="needs /proc"
    )
    def test_probe_script_against_real_processes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "suite"
        monkeypatch.setattr(suite_run, "SUITE_ROOT", str(root))
        for rid in ("a-done", "b-running", "c-died"):
            (root / rid).mkdir(parents=True)
            (root / rid / "started").write_text("100\n")
        (root / "a-done" / "done").write_text("rc=0\n")
        os.utime(root / "a-done" / "done", (400, 400))
        (root / "a-done" / "pid").write_text("1\n")
        run_sh = root / "b-running" / "run.sh"
        run_sh.write_text("sleep 60\n")
        (root / "b-running" / "out").write_text(
            "== sanity test 1: one == 12:00:00 (150)\nPASS 1 (3s)\n"
            "== sanity test 1a: a (b) == 12:00:03 (153)\nFAIL 1a (12s)\n"
            "SKIP 1b (0s)\nPASS or not (4s)\n"
            "== sanity test 2: two == 12:00:20 (170)\nnoise\n"
        )
        proc = subprocess.Popen(["bash", str(run_sh)])
        dead = subprocess.Popen(["true"])
        dead.wait()
        try:
            (root / "b-running" / "pid").write_text(f"{proc.pid}\n")
            (root / "c-died" / "pid").write_text(f"{dead.pid}\n")
            r = subprocess.run(
                ["bash", "-c", suite_run.probe_script(None)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            single = subprocess.run(
                ["bash", "-c", suite_run.probe_script("c-died")],
                capture_output=True,
                text=True,
                timeout=30,
            )
        finally:
            proc.kill()
            proc.wait()
        assert r.returncode == 0, r.stderr
        now, up, runs = suite_run.parse_probe(r.stdout)
        assert now and up is not None
        states = {x["id"]: suite_run.classify(x, now, {}).label() for x in runs}
        assert states == {
            "a-done": "done rc=0",
            "b-running": "running",
            "c-died": "died",
        }
        b = next(x for x in runs if x["id"] == "b-running")
        assert b["current"] == "== sanity test 2: two == 12:00:20 (170)"
        s = suite_run.classify(b, 200, {})
        assert (s.took, s.test_took) == (100, 30)
        assert (s.passed, s.skipped, s.failed) == (1, 1, ["1a (12s)"])
        assert s.counts() == "1 passed, 1 failed, 1 skipped"
        a = next(x for x in runs if x["id"] == "a-done")
        s = suite_run.classify(a, 9000, {})
        # What it took, however long ago it ended.
        assert (s.took, s.age, s.test_took) == (300, 8900, None)
        assert s.counts() == ""
        assert [x["id"] for x in suite_run.parse_probe(single.stdout)[2]] == [
            "c-died"
        ]

    def test_probe_rereads_done_once_run_sh_is_gone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # run.sh writes done and exits between the probe's two looks: the
        # first read of done finds nothing, then run.sh is not alive.
        root = tmp_path / "suite"
        monkeypatch.setattr(suite_run, "SUITE_ROOT", str(root))
        (root / "r").mkdir(parents=True)
        (root / "r" / "done").write_text("rc=0\n")
        (root / "r" / "pid").write_text("1\n")
        late = (
            "cat() { if [[ $1 == */done && ! -e $1.seen ]]; then "
            ': > "$1.seen"; return 1; fi; command cat "$@"; }\n'
        )
        r = subprocess.run(
            ["bash", "-c", late + suite_run.probe_script("r")],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r.returncode == 0, r.stderr
        now, _, runs = suite_run.parse_probe(r.stdout)
        assert suite_run.classify(runs[0], now, {}).label() == "done rc=0"

    def test_probe_with_no_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(suite_run, "SUITE_ROOT", str(tmp_path / "none"))
        r = subprocess.run(
            ["bash", "-c", suite_run.probe_script(None)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r.returncode == 0
        assert suite_run.parse_probe(r.stdout)[2] == []


# -- the commands, with ssh mocked -------------------------------------------


class FakeGuest:
    """Answers the commands suite_run sends, per node."""

    def __init__(self, probe: str = "node\t2000\t5000\n") -> None:
        self.probe = probe
        self.calls: list[tuple[str, str, str | None]] = []

    def __call__(
        self,
        node: str,
        command: str,
        *,
        stdin: str | None = None,
        timeout: int = 60,
    ) -> subprocess.CompletedProcess:
        self.calls.append((node, command, stdin))
        out = ""
        if command.startswith("printf 'node"):
            out = self.probe
        elif command.startswith("cut -d. -f1 /proc/uptime"):
            out = "5000\n"
        return subprocess.CompletedProcess([], 0, out, "")


_REQUIRE_UP = lustre_mount.require_up


def _nodes(monkeypatch: pytest.MonkeyPatch, state: str, **of: str) -> None:
    """Every node is in *state*, but those *of* another."""
    monkeypatch.setattr(lustre_mount, "require_up", _REQUIRE_UP)
    monkeypatch.setattr(
        lustre_mount, "_node_state", lambda name: of.get(name, state)
    )


@pytest.fixture
def vm_target(monkeypatch: pytest.MonkeyPatch) -> suite_run.SuiteTarget:
    t = suite_run.SuiteTarget("co1-single", "vm", "co1-single", ["co1-single"])
    monkeypatch.setattr(suite_run, "resolve_target", lambda name, **kw: t)
    monkeypatch.setattr(
        suite_run.VMInfo,
        "load",
        lambda name: suite_run.VMInfo(
            name,
            ip="10.0.0.5",
            os_id="rocky9",
            mdt_disks=2,
            ost_disks=4,
            ost_pi="",
            disk_prealloc="",
            disk_size=3 << 30,
        ),
    )
    import ltvm_pkg.deploy as dp
    import ltvm_pkg.vm_commands as vc

    monkeypatch.setattr(vc, "_os_family_for_vm", lambda vm, ctx="": "rhel")
    disks: list[tuple] = []
    monkeypatch.setattr(
        dp,
        "write_local_sh",
        lambda ip, os_family, blocks, **kw: (
            disks.append((ip, os_family, blocks)) or ""
        ),
    )
    t.disks = disks  # type: ignore[attr-defined]
    return t


def _run_args(**kw: Any) -> argparse.Namespace:
    base: dict[str, Any] = dict(
        target="co1-single",
        suite="sanity",
        only=None,
        env=None,
        slow=False,
        no_reformat=False,
        wait=False,
        timeout=None,
        results_dir=None,
        json=False,
    )
    base.update(kw)
    return argparse.Namespace(**base)


class TestTheNodesAreInHand:
    """A suite's start writes each node's settings, takes its Lustre down
    and starts to mount it, which held no lock: a mount, a deploy or a
    snapshot went on meanwhile."""

    @pytest.fixture(params=["vm", "cluster"])
    def t(
        self,
        request: pytest.FixtureRequest,
        vm_target: suite_run.SuiteTarget,
    ) -> suite_run.SuiteTarget:
        if request.param == "vm":
            return vm_target
        _cluster(("co9-mds", ["mgs", "mds"]), ("co9-c1", ["client"])).save()
        return suite_run.SuiteTarget(
            "co9", "cluster", "co9-c1", ["co9-mds", "co9-c1"]
        )

    def test_by_something_else(
        self, t: suite_run.SuiteTarget, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        guest = FakeGuest()
        monkeypatch.setattr(suite_run, "_ssh", guest)
        for node in t.nodes:
            with vm_claim.deploy_lock(node, doing="snapshot"):
                with pytest.raises(vm_claim.DeployInProgress) as e:
                    suite_run.start(t, RID, "sanity", suite_run.RunOptions())
            assert f"{node} is busy: a snapshot of it" in str(e.value)
        assert not guest.calls

    def test_by_the_start(
        self, t: suite_run.SuiteTarget, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        guest, held = FakeGuest(), []

        def ssh(node: str, *a: Any, **kw: Any) -> Any:
            for name in t.nodes:
                with pytest.raises(
                    vm_claim.DeployInProgress, match="a suite start of it"
                ):
                    with vm_claim.deploy_lock(name, doing="mount"):
                        pass
                held.append(name)
            return guest(node, *a, **kw)

        monkeypatch.setattr(suite_run, "_ssh", ssh)
        suite_run.start(t, RID, "sanity", suite_run.RunOptions())
        assert set(held) == set(t.nodes)
        assert guest.calls[-1][2]  # run.sh, which the launch waits for
        for name in t.nodes:
            with vm_claim.deploy_lock(name, doing="mount"):
                pass


class TestAMachineThatWasThere:
    """suite run, and suite flake --on, put a suite on a machine that
    they did not make."""

    @pytest.fixture(params=["run", "flake"])
    def start(
        self,
        request: pytest.FixtureRequest,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> Callable[[], int]:
        """The command, which ends with 77 where it would start."""

        def started(*a: Any, **kw: Any) -> None:
            sys.exit(77)

        monkeypatch.setattr(suite_run, "_ssh", FakeGuest())
        monkeypatch.setattr(suite_run, "results_dest", started)
        monkeypatch.setattr(suite_flake.Farm, "run", started)
        argv = {
            "run": ["run", "co1-single", "sanity"],
            "flake": ["flake", "sanity", "56x", "--on", "co1-single"]
            + ["--dir", str(tmp_path / "farm")],
        }[request.param]
        args = load_ltvm().build_parser().parse_args(["suite", *argv])

        def run() -> int:
            try:
                return int(args.func(args))
            except SystemExit as e:
                return int(str(e.code))

        return run

    def test_free(self, start: Callable[[], int]) -> None:
        assert start() == 77

    def test_claimed_by_another_session(
        self, start: Callable[[], int], capsys: pytest.CaptureFixture[str]
    ) -> None:
        vm_claim.claim("co1-single", owner="claude:other")
        assert start() == 1
        assert "claude:other" in capsys.readouterr().err

    def test_down(
        self,
        start: Callable[[], int],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _nodes(monkeypatch, "down")
        assert start() == suite_run.EXIT_UNREACHABLE
        assert "not running" in capsys.readouterr().err

    def test_a_suite_runs_there(
        self,
        start: Callable[[], int],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        going = suite_run.RunStatus("sanityn-1", "running")
        monkeypatch.setattr(suite_run, "query", lambda t: [going])
        assert start() == 1
        assert "sanityn-1 is still running on" in capsys.readouterr().err


class TestCmdRun:
    def test_launches_with_the_script_on_stdin(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        guest = FakeGuest()
        monkeypatch.setattr(suite_run, "_ssh", guest)
        claimed: list[list[str]] = []
        monkeypatch.setattr(
            suite_run.vm_claim,
            "require_all",
            lambda vms, verb: claimed.append(list(vms)),
        )
        rc = suite_run.cmd_suite_run(
            _run_args(only=["42a", "39r"], env=["SHARED_KEY=true"])
        )
        assert rc == 0
        assert claimed == [["co1-single"]]
        node, cmd, stdin = next(c for c in guest.calls if "keyctl" in c[1])
        assert node == "co1-single"
        assert "keyctl session -" in cmd
        assert stdin is not None
        line = _auster_line(stdin)
        assert re.match(
            r"SHARED_KEY=true bash /root/ltvm-suite/\S+/auster -k -v -r -H -d ",
            line,
        )
        assert line.endswith(" sanity --only '42a 39r'")
        run_id = capsys.readouterr().out.strip()
        assert run_id.startswith("sanity-") and run_id in cmd

    def test_writes_the_vm_disk_block_first(
        self, vm_target: suite_run.SuiteTarget, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A VM from a fetched image has no disk block until deploy."""
        guest = FakeGuest()
        monkeypatch.setattr(suite_run, "_ssh", guest)
        monkeypatch.setattr(
            suite_run.vm_claim, "require_all", lambda vms, verb: None
        )
        assert suite_run.cmd_suite_run(_run_args()) == 0
        ((ip, family, blocks),) = vm_target.disks  # type: ignore[attr-defined]
        assert (ip, family) == ("10.0.0.5", "rhel")
        (text,) = blocks.values()
        assert "MDSCOUNT=${_ltvm_env_MDSCOUNT:-2}\nMDSSIZE=3145728\n" in text
        assert "OSTCOUNT=${_ltvm_env_OSTCOUNT:-4}\nOSTSIZE=3145728\n" in text
        assert "MDSDEV2=/dev/vdc\n" in text and "OSTDEV4=/dev/vdg\n" in text

    def test_writes_a_vms_own_lnet_too(
        self, vm_target: suite_run.SuiteTarget, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: only a deploy and llmount did, so the suites of a
        --shmrdma VM from a fetched image mounted an MGS NID that its
        LNet has no route to."""
        vm = suite_run.VMInfo.load("co1-single")
        vm.shmrdma = "auto"
        monkeypatch.setattr(suite_run.VMInfo, "load", lambda name: vm)
        monkeypatch.setattr(suite_run, "_ssh", FakeGuest())
        monkeypatch.setattr(
            suite_run.vm_claim, "require_all", lambda vms, verb: None
        )
        config = Mock(return_value="")
        monkeypatch.setattr(deploy, "configure_vm", config)
        assert suite_run.cmd_suite_run(_run_args()) == 0
        config.assert_called_once_with(
            vm,
            "rhel",
            before=timewarp.NOT_ON + timewarp.AHEAD,
            lnet_required=False,
        )

    @pytest.mark.parametrize(
        ("rc", "status", "said"),
        [
            (
                255,
                suite_run.EXIT_UNREACHABLE,
                "co2-c1 is unreachable: No route",
            ),
            (1, suite_run.EXIT_ERROR, "has no cluster configuration"),
        ],
    )
    def test_an_unreachable_node_is_not_one_without_a_cluster_block(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        rc: int,
        status: int,
        said: str,
    ) -> None:
        target = suite_run.SuiteTarget("co2", "cluster", "co2-c1", ["co2-c1"])
        r = subprocess.CompletedProcess([], rc, "", "No route to host\n")
        monkeypatch.setattr(suite_run, "_ssh", lambda *a, **kw: r)
        with pytest.raises(SystemExit) as exc:
            suite_run._ensure_layout(target, SimpleNamespace(), "rhel", "/l")  # type: ignore[arg-type]
        assert exc.value.code == status
        assert said in capsys.readouterr().err

    def test_cluster_trim_keeps_rpc_config_available_on_each_node(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ltvm_pkg import cluster_failover, vm_commands

        nodes = ["co2-c1", "co2-mds", "co2-oss"]
        target = suite_run.SuiteTarget("co2", "cluster", nodes[0], nodes)
        monkeypatch.setattr(suite_run.ClusterInfo, "load", lambda _: object())
        monkeypatch.setattr(
            cluster_failover, "require_no_moved_facets", lambda *_: None
        )
        monkeypatch.setattr(
            suite_run.VMInfo,
            "load",
            lambda name: SimpleNamespace(
                name=name, ost_pi="", disk_prealloc=""
            ),
        )
        monkeypatch.setattr(
            vm_commands, "_os_family_for_vm", lambda vm, _: vm.name
        )
        monkeypatch.setattr(
            suite_run, "lustre_libdir", lambda name: str(tmp_path / name)
        )
        hook = "\n".join(suite_trim.install_lines())
        for node in nodes:
            cfg = tmp_path / node / "tests/cfg"
            cfg.mkdir(parents=True)
            (cfg / "site.sh").write_text(". cfg/local.sh\n")
            (cfg / "local.sh").write_text(f"NODE_ROLE={node}\n")

        def ssh(
            node: str,
            command: str,
            *,
            stdin: str | None = None,
            timeout: int = 60,
        ) -> subprocess.CompletedProcess:
            if stdin is not None:
                assert node == target.exec_node
                assert hook in stdin
                assert _auster_line(stdin).startswith(
                    "CONFIG=cfg/site.sh LTVM_TRIM_TARGETS=1 bash "
                )
                assert "export CONFIG=" not in stdin
                command = hook
            if hook in command:
                return subprocess.run(
                    ["bash", "-ec", command],
                    cwd=tmp_path / node / "tests",
                    capture_output=True,
                    text=True,
                )
            return subprocess.CompletedProcess([], 0, "boot-id\n", "")

        monkeypatch.setattr(suite_run, "_ssh", ssh)
        suite_run.start(
            target,
            RID,
            "sanity",
            suite_run.RunOptions(only="51b", env=["CONFIG=cfg/site.sh"]),
        )

        for node in nodes:
            tests = tmp_path / node / "tests"
            assert suite_trim.MARK in (tests / "cfg/local.sh").read_text()
            rpc = subprocess.run(
                [
                    "bash",
                    "-ec",
                    'CONFIG=cfg/site.sh; . "$CONFIG"; printf "%s\n" "$NODE_ROLE"',
                ],
                cwd=tests,
                capture_output=True,
                text=True,
                check=True,
            )
            assert rpc.stdout.strip() == node

    @pytest.mark.parametrize(
        "kw, unmounts",
        [
            ({}, True),
            ({"keep_mounted": True}, True),
            ({"keep_mounted": True, "reuse": True}, False),
            ({"fork_mount": "mounted.env"}, False),
            ({"fresh_mount": True}, False),
        ],
    )
    def test_cluster_clients_are_unmounted_before_the_run(
        self,
        monkeypatch: pytest.MonkeyPatch,
        kw: dict[str, Any],
        unmounts: bool,
    ) -> None:
        """On every other node, before run.sh stops a server, unless the
        run takes over the mount or there is none.  run.sh unmounts its
        own, and does not leave a program on it running."""
        from ltvm_pkg import cluster_failover, vm_commands

        nodes = ["co2-c1", "co2-c2", "co2-mds"]
        did: list[Any] = []

        def ssh(
            node: str,
            command: str,
            *,
            stdin: str | None = None,
            timeout: int = 60,
        ) -> subprocess.CompletedProcess:
            if stdin is not None:
                did.append("run.sh")
            return subprocess.CompletedProcess([], 0, "boot-id\n", "")

        monkeypatch.setattr(suite_run, "_ssh", ssh)
        monkeypatch.setattr(suite_run.ClusterInfo, "load", lambda _: object())
        monkeypatch.setattr(
            cluster_failover, "require_no_moved_facets", lambda *_: None
        )
        monkeypatch.setattr(
            suite_run.VMInfo,
            "load",
            lambda name: SimpleNamespace(
                name=name, ost_pi="", disk_prealloc="full"
            ),
        )
        monkeypatch.setattr(
            vm_commands, "_os_family_for_vm", lambda vm, _: "rhel"
        )
        monkeypatch.setattr(
            "ltvm_pkg.deploy.unmount_clients", lambda n: did.append(list(n))
        )
        suite_run.start(
            suite_run.SuiteTarget("co2", "cluster", nodes[0], nodes),
            RID,
            "sanity",
            suite_run.RunOptions(**kw),
        )
        assert did == [["co2-c2", "co2-mds"], "run.sh"][not unmounts :]

    def test_refuses_a_cluster_never_deployed(
        self, vm_target: suite_run.SuiteTarget, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        t = suite_run.SuiteTarget(
            "co2", "cluster", "co2-c1", ["co2-mds", "co2-c1"]
        )
        monkeypatch.setattr(suite_run, "resolve_target", lambda name: t)
        _nodes(monkeypatch, "up")
        ClusterInfo("co2", [{"name": n, "roles": []} for n in t.nodes]).save()
        calls: list[str] = []

        def no_block(node, command, *, stdin=None, timeout=60):  # type: ignore[no-untyped-def]
            calls.append(command)
            rc = 1 if command.endswith(lustre_mount.HAS_BLOCK) else 0
            return subprocess.CompletedProcess([], rc, "", "")

        monkeypatch.setattr(suite_run, "_ssh", no_block)
        monkeypatch.setattr(
            suite_run.vm_claim, "require_all", lambda vms, verb: None
        )
        with pytest.raises(SystemExit):
            suite_run.cmd_suite_run(_run_args(target="co2"))
        assert any(c.endswith(lustre_mount.HAS_BLOCK) for c in calls)
        assert not any("keyctl" in c for c in calls)

    def test_refuses_while_another_run_is_going(
        self, vm_target: suite_run.SuiteTarget, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        guest = FakeGuest("node\t2000\t5000\nrun\tsanity-old\t\t1\t1000\t\n")
        monkeypatch.setattr(suite_run, "_ssh", guest)
        monkeypatch.setattr(
            suite_run.vm_claim, "require_all", lambda vms, verb: None
        )
        with pytest.raises(SystemExit):
            suite_run.cmd_suite_run(_run_args())
        assert not any("keyctl" in c for _, c, _ in guest.calls)

    def test_refuses_a_stopped_vm(
        self, vm_target: suite_run.SuiteTarget, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        guest = FakeGuest()
        monkeypatch.setattr(suite_run, "_ssh", guest)
        monkeypatch.setattr(
            suite_run.vm_claim, "require_all", lambda vms, verb: None
        )
        _nodes(monkeypatch, "down")
        with pytest.raises(SystemExit) as e:
            suite_run.cmd_suite_run(_run_args())
        assert e.value.code == suite_run.EXIT_UNREACHABLE
        assert guest.calls == []

    def test_refuses_a_claimed_vm(
        self, vm_target: suite_run.SuiteTarget, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        guest = FakeGuest()
        monkeypatch.setattr(suite_run, "_ssh", guest)

        def held(vms: list[str], verb: str) -> None:
            sys.exit(1)

        monkeypatch.setattr(suite_run.vm_claim, "require_all", held)
        with pytest.raises(SystemExit):
            suite_run.cmd_suite_run(_run_args())
        assert guest.calls == []

    def test_cluster_nodes_down(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _cluster(("co9-mds", ["mgs", "mds"]), ("co9-c1", ["client"])).save()
        _nodes(monkeypatch, "up", **{"co9-mds": "down"})
        monkeypatch.setattr(
            suite_run.vm_claim, "require_all", lambda vms, verb: None
        )
        with pytest.raises(SystemExit) as e:
            suite_run.cmd_suite_run(_run_args(target="co9"))
        assert e.value.code == suite_run.EXIT_UNREACHABLE

    def test_timeout_needs_wait(self) -> None:
        with pytest.raises(SystemExit):
            suite_run.cmd_suite_run(_run_args(timeout=60))

    def test_bad_suite_name(self) -> None:
        with pytest.raises(SystemExit):
            suite_run.cmd_suite_run(_run_args(suite="../x"))

    def test_wait_collects_and_fails_on_a_failed_subtest(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(suite_run, "_ssh", FakeGuest())
        monkeypatch.setattr(
            suite_run.vm_claim, "require_all", lambda vms, verb: None
        )
        cwd = tmp_path / "work"
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        states = iter(
            [
                [],  # the busy check before launch
                [suite_run.RunStatus(RID, "running", current="== t 1 ==")],
                [suite_run.RunStatus(RID, "done", rc=0)],
            ]
        )
        monkeypatch.setattr(
            suite_run, "query", lambda t, rid=None, **kw: next(states)
        )
        monkeypatch.setattr(suite_run.time, "sleep", lambda s: None)

        dests: list[Path] = []

        def fake_collect(
            t: Any,
            run_id: str,
            dest: Path,
            debug_logs: bool = False,
            dest_checked: bool = False,
        ) -> None:
            dests.append(dest)
            logs = dest / "logs" / "x"
            logs.mkdir(parents=True)
            shutil.copy(FIXTURE, logs / "results.yml")

        monkeypatch.setattr(suite_run, "collect", fake_collect)
        rc = suite_run.cmd_suite_run(_run_args(wait=True))
        assert rc == suite_run.EXIT_ERROR
        out = capsys.readouterr().out
        assert "== t 1 ==" in out
        assert "2 pass, 1 fail, 2 skip" in out
        assert "FAIL sanity test_39r (12s): atime not updated on disk" in out
        # Under the working directory, named in full at both ends.
        (dest,) = dests
        assert dest.parent == cwd / "ltvm-suite" / "co1-single"
        assert dest.is_absolute()
        assert out.count(str(dest)) == 2
        assert f"results will be collected to {dest}" in out

    def test_wait_with_results_dir(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import json

        monkeypatch.setattr(suite_run, "_ssh", FakeGuest())
        monkeypatch.setattr(
            suite_run.vm_claim, "require_all", lambda vms, verb: None
        )
        states = iter([[], [suite_run.RunStatus(RID, "done", rc=0)]])
        monkeypatch.setattr(
            suite_run, "query", lambda t, rid=None, **kw: next(states)
        )
        dests: list[Path] = []
        monkeypatch.setattr(
            suite_run,
            "collect",
            lambda t, rid, dest, debug_logs=False, dest_checked=False, final=True: (
                dests.append(dest)
            ),
        )
        mine = tmp_path / "mine"
        rc = suite_run.cmd_suite_run(
            _run_args(wait=True, results_dir=str(mine), json=True)
        )
        assert rc == 0
        assert dests == [mine]
        cap = capsys.readouterr()
        assert json.loads(cap.out)["dest"] == str(mine)
        assert f"results will be collected to {mine}" in cap.err

    def test_results_dir_needs_wait(self, tmp_path: Path) -> None:
        with pytest.raises(SystemExit):
            suite_run.cmd_suite_run(_run_args(results_dir=str(tmp_path)))

    def test_an_unwritable_results_dir_stops_the_run_before_it_starts(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        guest = FakeGuest()
        monkeypatch.setattr(suite_run, "_ssh", guest)
        monkeypatch.setattr(
            suite_run.vm_claim, "require_all", lambda vms, verb: None
        )
        a_file = tmp_path / "file"
        a_file.write_text("")
        with pytest.raises(SystemExit):
            suite_run.cmd_suite_run(
                _run_args(wait=True, results_dir=str(a_file / "sub"))
            )
        assert not any("keyctl" in c for _, c, _ in guest.calls)

    def test_without_wait_names_where_collect_puts_results(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import json

        monkeypatch.setattr(suite_run, "_ssh", FakeGuest())
        monkeypatch.setattr(
            suite_run.vm_claim, "require_all", lambda vms, verb: None
        )
        assert suite_run.cmd_suite_run(_run_args(json=True)) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["results_dir"] == str(
            suite_run.default_dest("co1-single", data["run_id"])
        )


class TestResultsPlace:
    def test_default_is_under_the_working_directory(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "st"))
        monkeypatch.chdir(tmp_path)
        assert suite_run.default_dest("co2", RID) == (
            tmp_path / "ltvm-suite" / "co2" / RID
        )

    def test_state_root(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "st"))
        assert suite_run.state_root() == tmp_path / "st" / "ltvm" / "suite"
        monkeypatch.delenv("XDG_STATE_HOME")
        monkeypatch.setenv("HOME", str(tmp_path))
        assert suite_run.state_root() == (
            tmp_path / ".local" / "state" / "ltvm" / "suite"
        )

    def test_explicit_dir_is_made_absolute(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.chdir(tmp_path)
        assert suite_run.results_dest("out", "co2", RID) == tmp_path / "out"
        assert suite_run.results_dest(None, "co2", RID) == (
            suite_run.default_dest("co2", RID)
        )

    def test_collected_dir_finds_the_working_directory_then_state(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "st"))
        cwd = tmp_path / "work"
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        assert suite_run.collected_dir("co2", RID) is None
        state = suite_run.state_root() / "co2" / RID
        state.mkdir(parents=True)
        assert suite_run.collected_dir("co2", RID) == state
        here = cwd / "ltvm-suite" / "co2" / RID
        here.mkdir(parents=True)
        assert suite_run.collected_dir("co2", RID) == here

    def test_with_the_working_directory_gone(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "st"))
        gone = tmp_path / "gone"
        gone.mkdir()
        monkeypatch.chdir(gone)
        gone.rmdir()
        assert suite_run.collected_dir("co2", RID) is None
        state = suite_run.state_root() / "co2" / RID
        state.mkdir(parents=True)
        assert suite_run.collected_dir("co2", RID) == state
        with pytest.raises(SystemExit):
            suite_run.default_dest("co2", RID)
        assert suite_run.results_dest("/r", "co2", RID) == Path("/r")


class TestCutShort:
    """`suite run --wait` when the run hangs or a node goes away."""

    NODES = ["co2-c1", "co2-mds", "co2-oss"]

    @pytest.fixture(autouse=True)
    def _guest(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.t = suite_run.SuiteTarget(
            "co2", "cluster", self.NODES[0], self.NODES
        )
        self.dest = tmp_path / "results"
        self.captured: list[dict[str, Any]] = []
        self.panicked: set[str] = set()
        self.now = 0.0

        def collect(t: Any, rid: str, dest: Path, *a: Any, **kw: Any) -> None:
            assert kw["final"] is False
            logs = dest / "logs" / "x"
            logs.mkdir(parents=True)
            shutil.copy(FIXTURE, logs / "results.yml")

        def pause(t: Any, rid: str, seconds: int) -> None:
            self.now += seconds

        monkeypatch.setattr(
            suite_run.suite_watch, "usual_seconds", lambda suite, test: None
        )
        monkeypatch.setattr(suite_run, "collect", collect)
        monkeypatch.setattr(suite_run.run_record, "write", lambda *a: None)
        monkeypatch.setattr(suite_run.run_console, "save", lambda *a: {})
        monkeypatch.setattr(
            "ltvm_pkg.failure_capture.capture",
            lambda t, rid, dest, **kw: self.captured.append(kw),
        )
        monkeypatch.setattr(suite_run, "_pause", pause)
        monkeypatch.setattr(
            suite_run,
            "time",
            SimpleNamespace(
                monotonic=lambda: self.now,
                time=lambda: 1000 + self.now,
                strftime=lambda f: "12:00:00",
            ),
        )
        self.monkeypatch = monkeypatch

    def _wait(
        self, json: bool = False, unreachable: Any = list, **status: Any
    ) -> int:
        if isinstance(unreachable, list):
            nodes = unreachable
            unreachable = lambda: nodes  # noqa: E731

        def query(t: Any, rid: str, **kw: Any) -> list[suite_run.RunStatus]:
            return [
                suite_run.RunStatus(
                    RID,
                    "running",
                    current="== sanity test 1: x ==",
                    unreachable=unreachable(),
                    **status,
                )
            ]

        self.monkeypatch.setattr(suite_run, "query", query)
        watch = suite_run.suite_watch.Watch(
            [], "sanity", minutes=5, clock=lambda: self.now
        )
        watch.panicked = self.panicked
        return suite_run._wait_and_collect(
            self.t, RID, None, json, self.dest, watch=watch
        )

    def test_a_hang_saves_the_nodes_and_ends_the_wait(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import json

        assert self._wait(failed=["0a (3s)"]) == suite_run.EXIT_HUNG
        assert 300 < self.now <= 300 + suite_run.POLL_SECONDS
        assert self.captured == [{"stuck": True, "rebooted": []}]
        out, err = capsys.readouterr()
        assert "12:00:00 FAIL 0a (3s)" in out
        assert "sanity test 1 has run for 5m" in err
        assert "`ltvm cluster stop co2`" in err
        assert "2 pass, 1 fail, 2 skip" in out
        session = json.loads((self.dest / "results.json").read_text())[
            "session"
        ]
        assert session["fail_reasons"] == ["sanity test 1 has run for 5m"]

    def test_a_server_that_crashed_ends_the_wait_at_once(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The run is on a client, which goes on."""
        assert self._wait(rebooted=["co2-oss"]) == suite_run.EXIT_ERROR
        assert self.now == 0
        assert self.captured == [{"stuck": True, "rebooted": ["co2-oss"]}]
        err = capsys.readouterr().err
        assert "co2-oss crashed under the run" in err
        assert "crash-collect co2-oss" in err

    def test_a_server_that_stays_silent(self) -> None:
        self.monkeypatch.setattr(suite_run.suite_watch, "LOST_SECONDS", 120)
        rc = self._wait(unreachable=["co2-mds"])
        assert rc == suite_run.EXIT_UNREACHABLE
        assert 120 < self.now < 300

    def test_a_server_that_panics_and_stays_down_crashed(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self.panicked = {"co2-oss"}
        rc = self._wait(unreachable=["co2-oss"])
        assert (rc, self.now) == (suite_run.EXIT_ERROR, 0)
        assert "co2-oss crashed under the run" in capsys.readouterr().err

    def test_a_node_the_run_powered_off_is_not_silent(self) -> None:
        self.monkeypatch.setattr(suite_run.suite_watch, "LOST_SECONDS", 120)
        rc = self._wait(unreachable=["co2-mds"], powered=["co2-mds"])
        assert rc == suite_run.EXIT_HUNG

    def test_servers_down_in_turn_are_not_silent(self) -> None:
        self.monkeypatch.setattr(suite_run.suite_watch, "LOST_SECONDS", 60)
        down = itertools.cycle(["co2-mds", "co2-oss"])
        rc = self._wait(unreachable=lambda: [next(down)])
        assert rc == suite_run.EXIT_HUNG

    def test_json(self, capsys: pytest.CaptureFixture[str]) -> None:
        import json

        assert self._wait(json=True) == suite_run.EXIT_HUNG
        data = json.loads(capsys.readouterr().out)
        assert data["cut_short"] == "sanity test 1 has run for 5m"
        assert data["status"]["state"] == "timeout"


class TestCmdStatus:
    def test_says_how_a_run_is_going(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        failed = "".join(f"{i} (1s)," for i in range(12))
        guest = FakeGuest(
            "node\t4000\t9000\n"
            f"progress\tsanity-a\t1500\t1600\t7\t2\t{failed}\n"
            "run\tsanity-a\t1\t0\t1000\t\n"
            "progress\tsanity-b\t3900\t\t3\t0\t\n"
            "run\tsanity-b\t\t1\t3400\t== sanity test 5: x ==\n"
        )
        monkeypatch.setattr(suite_run, "_ssh", guest)
        suite_run.cmd_suite_status(
            argparse.Namespace(target="co1-single", run_id=None, json=False)
        )
        a, fails, b, current = capsys.readouterr().out.splitlines()
        assert a.split() == (
            "sanity-a done rc=1 10m 7 passed, 12 failed, 2 skipped".split()
        )
        assert fails.startswith("  failed: 0 (1s), 1 (1s), ")
        assert fails.endswith("9 (1s) and 2 more")
        assert b.split() == "sanity-b running 10m 3 passed".split()
        assert current == "  == sanity test 5: x == (for 100s)"

    def test_lists_runs(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        guest = FakeGuest(
            "node\t4000\t200\n"
            "run\tsanity-a\t0\t0\t1000\t\n"
            "run\tsanity-b\t\t0\t3400\t== sanity test 5 ==\n"
        )
        monkeypatch.setattr(suite_run, "_ssh", guest)
        rc = suite_run.cmd_suite_status(
            argparse.Namespace(target="co1-single", run_id=None, json=False)
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "sanity-a" in out and "done rc=0" in out
        b = next(x for x in out.splitlines() if x.startswith("sanity-b"))
        assert "died" in b
        assert "co1-single rebooted" in out and "crash-collect" in out
        assert "collected to" not in out

    def test_names_where_runs_were_collected(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The working directory, and the state directory a run was
        collected to while it was the default."""
        import json

        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "st"))
        cwd = tmp_path / "work"
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        new = cwd / "ltvm-suite" / "co1-single" / "sanity-a"
        new.mkdir(parents=True)
        old = suite_run.state_root() / "co1-single" / "sanity-b"
        old.mkdir(parents=True)
        probe = (
            "node\t4000\t5000\n"
            "run\tsanity-a\t0\t0\t1000\t\n"
            "run\tsanity-b\t0\t0\t2000\t\n"
            "run\tsanity-c\t0\t0\t3000\t\n"
        )
        monkeypatch.setattr(suite_run, "_ssh", FakeGuest(probe))
        args = argparse.Namespace(target="co1-single", run_id=None, json=False)
        assert suite_run.cmd_suite_status(args) == 0
        out = capsys.readouterr().out
        assert f"collected to {new}" in out
        assert f"collected to {old}" in out
        assert out.count("collected to") == 2
        args.json = True
        assert suite_run.cmd_suite_status(args) == 0
        data = json.loads(capsys.readouterr().out)
        dirs = {r["run_id"]: r["results_dir"] for r in data["runs"]}
        assert dirs == {
            "sanity-a": str(new),
            "sanity-b": str(old),
            "sanity-c": None,
        }
        assert data["results_root"] == str(new.parent)

    def test_unknown_run(
        self, vm_target: suite_run.SuiteTarget, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(suite_run, "_ssh", FakeGuest())
        with pytest.raises(SystemExit) as e:
            suite_run.cmd_suite_status(
                argparse.Namespace(target="co1-single", run_id=RID, json=False)
            )
        assert e.value.code == suite_run.EXIT_NOT_FOUND


class TestCmdCollect:
    def test_json_summary(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import json

        monkeypatch.setattr(
            suite_run,
            "_ssh",
            FakeGuest(f"node\t2000\t5000\nrun\t{RID}\t0\t0\t1000\t\n"),
        )
        seen: list[list[str]] = []

        def fake_rsync(argv: list[str], **kw: Any) -> Any:
            seen.append(argv)
            logs = Path(argv[-1]) / "logs" / "x"
            logs.mkdir(parents=True)
            shutil.copy(FIXTURE, logs / "results.yml")
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(suite_run.subprocess, "run", fake_rsync)
        dest = tmp_path / "out"
        rc = suite_run.cmd_suite_collect(
            argparse.Namespace(
                target="co1-single",
                run_id=RID,
                results_dir=str(dest),
                json=True,
            )
        )
        assert rc == 0
        assert seen[0][0] == "rsync"
        cap = capsys.readouterr()
        data = json.loads(cap.out)
        assert data["status"]["state"] == "done"
        assert data["counts"] == {"PASS": 2, "FAIL": 1, "SKIP": 2}
        assert data["failures"][0]["name"] == "test_39r"
        assert data["dest"] == str(dest)
        assert f"collecting {RID} to {dest}" in cap.err

    def test_default_is_the_working_directory(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(
            suite_run,
            "_ssh",
            FakeGuest(f"node\t2000\t5000\nrun\t{RID}\t0\t0\t1000\t\n"),
        )
        dests: list[Path] = []
        monkeypatch.setattr(
            suite_run,
            "collect",
            lambda t, rid, dest, debug_logs=False, dest_checked=False, final=True: (
                dests.append(dest)
            ),
        )
        cwd = tmp_path / "work"
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        rc = suite_run.cmd_suite_collect(
            argparse.Namespace(
                target="co1-single", run_id=RID, results_dir=None, json=False
            )
        )
        assert rc == 0
        assert dests == [cwd / "ltvm-suite" / "co1-single" / RID]
        out = capsys.readouterr().out
        assert out.splitlines()[0] == f"collecting {RID} to {dests[0]}"
        assert f"results in {dests[0]}" in out


@pytest.mark.parametrize("command", ["run --wait", "collect"])
@pytest.mark.parametrize(
    ("kind", "nodes", "options", "key"),
    [
        ("vm", "co1-single", {}, "ldiskfs"),
        ("cluster", "co9-c1 co9-oss1", {}, None),
        # A cluster's run, collected by the name of its node.
        ("vm", "co9-c1 co9-oss1", {}, None),
        # As the queue files a shape with slow=1.
        ("vm", "co1-single", {"slow": True}, "ldiskfs@single:slow=1"),
        ("vm", "co1-single", {"env": ["SLOW=yes"]}, "ldiskfs@single:slow=1"),
    ],
)
def test_times_go_where_a_queues_plan_looks_for_them(
    vm_target: suite_run.SuiteTarget,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    command: str,
    kind: str,
    nodes: str,
    options: dict[str, Any],
    key: str | None,
) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))
    monkeypatch.chdir(tmp_path)
    vm_target.kind = kind
    if kind == "cluster":
        ClusterInfo("co1-single", [{"name": "co9-c1", "roles": []}]).save()
    monkeypatch.setattr(suite_run, "_ssh", FakeGuest())
    done = suite_run.RunStatus(RID, "done", rc=0)
    monkeypatch.setattr(suite_run, "query", lambda t, rid=None, **kw: [done])

    def collect(t: Any, rid: str, dest: Path, *a: Any, **kw: Any) -> None:
        (dest / "logs").mkdir(parents=True)
        shutil.copy(FIXTURE, dest / "logs" / "results.yml")
        boots = "".join(f"{n}=b0\n" for n in nodes.split())
        (dest / "boots").write_text(boots)
        (dest / "run.sh").write_text(
            suite_run.run_script(
                rid, "/lib", "sanity", suite_run.RunOptions(**options)
            )
        )

    monkeypatch.setattr(suite_run, "collect", collect)
    if command == "collect":
        suite_run.cmd_suite_collect(
            argparse.Namespace(
                target="co1-single", run_id=RID, results_dir=None, json=False
            )
        )
    else:
        monkeypatch.setattr(suite_run, "require_free", lambda *a: None)
        monkeypatch.setattr(suite_run, "start", lambda *a, **kw: None)
        suite_run.cmd_suite_run(_run_args(wait=True))
    got = suite_plan.TimingStore().load()["fstypes"]
    assert list(got) == ([key] if key else [])
    if key:
        assert got[key]["sanity"]["39r"] == [12]


def test_cli_maps_a_missing_target_to_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ltvm_pkg.cli import cmd_suite_status

    def missing(name: str) -> Any:
        raise suite_run.TargetNotFound(f"no VM or cluster named '{name}'")

    monkeypatch.setattr(suite_run, "resolve_target", missing)
    rc = cmd_suite_status(
        argparse.Namespace(target="nope", run_id=None, json=False)
    )
    assert rc == suite_run.EXIT_NOT_FOUND


class TestWaitFor:
    def test_waits_in_the_guest_for_done_or_the_pid(self) -> None:
        cmd = suite_run.wait_command(RID, 120)
        d = f"/root/ltvm-suite/{RID}"
        assert f"[[ -s {d}/done ]] && exit 0" in cmd
        assert f"/{RID}/run.sh" in cmd and "sleep 2" in cmd
        assert "end=$((SECONDS + 120))" in cmd

    def test_ssh_failure_is_unreachable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        t = suite_run.SuiteTarget("v", "vm", "v", ["v"])
        monkeypatch.setattr(
            suite_run,
            "_ssh",
            lambda node, cmd, timeout=60: subprocess.CompletedProcess(
                [], 255, "", "no route"
            ),
        )
        with pytest.raises(suite_run.Unreachable):
            suite_run.wait_for(t, RID, 5)

    def test_failed_wait_preserves_guest_progress(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = suite_run.SuiteTarget("v", "vm", "v", ["v"])
        line = "== sanity test 51f: started\n"

        def ssh(
            node: str, cmd: str, timeout: int
        ) -> subprocess.CompletedProcess:
            assert "tail --pid" in cmd
            return subprocess.CompletedProcess([], 255, line, "connection lost")

        monkeypatch.setattr(suite_run, "_ssh", ssh)
        with pytest.raises(suite_run.Unreachable) as exc:
            suite_run.wait_for(target, RID, 5, progress=True)
        assert exc.value.stdout == line

    @pytest.mark.skipif(
        sys.platform == "darwin", reason="guest wait uses GNU tail"
    )
    def test_wait_script_reports_the_test_marker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(suite_run, "run_dir", lambda _: str(tmp_path))
        marker = "== sanity test 51f: started\n"
        (tmp_path / "out").write_text(marker + "test output\n" * 10000)
        (tmp_path / "pid").write_text("2147483647\n")
        cmd = suite_run.wait_command(RID, 5, progress=True)
        r = subprocess.run(
            ["bash", "-c", cmd], capture_output=True, text=True, check=True
        )
        assert r.stdout == marker

    @pytest.mark.skipif(
        sys.platform == "darwin", reason="guest wait uses GNU tail"
    )
    def test_wait_script_keeps_the_time_and_the_cleanup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Which put what is seen in order, and say when a subtest is no
        longer the one to blame."""
        monkeypatch.setattr(suite_run, "run_dir", lambda _: str(tmp_path))
        long = f"== sanity test 51f: {'x' * 120} ==== 12:00:01 (1798000001)\n"
        end = "=== sanity: start cleanup 12:00:02 (1798000002) ===\n"
        (tmp_path / "out").write_text(f"{long}PASS 51f (1s)\n{end}")
        (tmp_path / "pid").write_text("2147483647\n")
        cmd = suite_run.wait_command(RID, 5, progress=True)
        r = subprocess.run(
            ["bash", "-c", cmd], capture_output=True, text=True, check=True
        )
        assert r.stdout == long + end

    def test_run_sh_records_the_fstype(self) -> None:
        s = suite_run.run_script(RID, "/usr/lib64/lustre", "sanity")
        assert f"> /root/ltvm-suite/{RID}/fstype" in s


class TestClusterRaceEnv:
    def test_adds_the_suites_except(self) -> None:
        env = suite_run.cluster_race_env("replay-single", ["A=1"], None)
        assert env == ["A=1", "REPLAY_SINGLE_EXCEPT=20b"]

    def test_other_suites_unchanged(self) -> None:
        assert suite_run.cluster_race_env("sanity", ["A=1"], None) == ["A=1"]

    def test_callers_own_except_wins(self) -> None:
        env = ["REPLAY_SINGLE_EXCEPT="]
        assert suite_run.cluster_race_env("replay-single", env, None) == env

    def test_only_naming_the_subtest_runs_it(self) -> None:
        assert (
            suite_run.cluster_race_env("replay-single", None, "20a 20b") == []
        )

    def test_only_naming_others_still_skips(self) -> None:
        env = suite_run.cluster_race_env("replay-single", None, "0a,1")
        assert env == ["REPLAY_SINGLE_EXCEPT=20b"]


class TestMdtSkipNote:
    """A hand-made VM with one MDT: say how many subtests skip for it."""

    def _setup(
        self, monkeypatch: pytest.MonkeyPatch, mdts: int, count: str
    ) -> list[str]:
        seen: list[str] = []
        monkeypatch.setattr(
            suite_run.VMInfo,
            "load",
            lambda name: SimpleNamespace(
                name=name, mdt_disks=mdts, os_id="rocky9"
            ),
        )
        monkeypatch.setattr(
            "ltvm_pkg.vm_commands._os_family_for_vm", lambda vm, why: "rhel"
        )

        def ssh(node: str, command: str, **kw: Any) -> Any:
            seen.append(command)
            return SimpleNamespace(returncode=0, stdout=count, stderr="")

        monkeypatch.setattr(suite_run, "_ssh", ssh)
        return seen

    def _target(self) -> suite_run.SuiteTarget:
        return suite_run.SuiteTarget("v1", "vm", "v1", ["v1"])

    def test_one_mdt(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = self._setup(monkeypatch, 1, "67\n")
        note = suite_run.mdt_skip_note(self._target(), "replay-single", [])
        assert note is not None
        assert "v1 has 1 MDT: about 67 of replay-single's" in note
        assert "--mdt-disks 2" in note
        assert "replay-single.sh" in seen[0]
        assert "/usr/lib64/lustre/tests" in seen[0]

    def test_no_guards(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._setup(monkeypatch, 1, "0\n")
        assert (
            suite_run.mdt_skip_note(self._target(), "sanity-lnet", []) is None
        )

    def test_two_mdts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = self._setup(monkeypatch, 2, "67\n")
        assert (
            suite_run.mdt_skip_note(self._target(), "replay-single", []) is None
        )
        assert seen == []

    def test_mdscount_given(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._setup(monkeypatch, 1, "67\n")
        env = ["MDSCOUNT=2"]
        assert suite_run.mdt_skip_note(self._target(), "x", env) is None

    def test_cluster(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._setup(monkeypatch, 1, "67\n")
        t = suite_run.SuiteTarget("c", "cluster", "c-c1", ["c-mds", "c-c1"])
        assert suite_run.mdt_skip_note(t, "replay-single", []) is None


def test_a_suites_ssh_keeps_its_own_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its own process group, so that Ctrl-C at a queue does not kill it,
    and no second try: a node that does not answer may have crashed."""
    vm = SimpleNamespace(ssh_host="10.0.0.5")
    monkeypatch.setattr(suite_run.VMInfo, "load", lambda name: vm)
    refused = "ssh: connect to host 10.0.0.5 port 22: Connection refused\n"
    runs: list[tuple[list[str], dict[str, Any]]] = []

    def run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        runs.append((cmd, kw))
        return subprocess.CompletedProcess(cmd, 255, "", refused)

    monkeypatch.setattr(vm_net, "run", run)
    assert suite_run._ssh("n1", "cat", stdin="x", timeout=7).returncode == 255
    ((cmd, kw),) = runs
    assert kw["start_new_session"] is True
    assert (kw["input"], kw["timeout"]) == ("x", 7)
    # ssh takes the first value of an option.
    first = {o.split("=")[0]: o for o in reversed(cmd) if "=" in o}
    assert first["ConnectTimeout"] == "ConnectTimeout=10"
    assert first["ServerAliveInterval"] == "ServerAliveInterval=15"
