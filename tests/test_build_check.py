"""ltvm build check: compile a Lustre tree for several targets (CI)."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ltvm_pkg import build_check as bc
from ltvm_pkg import host_memory, meminfo

GIB = bc.GIB


# ── what to build ───────────────────────────────────────────────────────────


class TestParseSpecs:
    def test_commas_kernels_and_repeats(self) -> None:
        specs = bc.parse_specs(
            ["rocky9,rocky10:6.12-rhel10.2", "ubuntu2404, rocky9"]
        )
        assert specs == [
            bc.Spec("rocky9"),
            bc.Spec("rocky10", "6.12-rhel10.2"),
            bc.Spec("ubuntu2404"),
        ]
        assert specs[1].label == "rocky10:6.12-rhel10.2"

    def test_nothing(self) -> None:
        with pytest.raises(bc.BuildCheckError, match="no targets"):
            bc.parse_specs([",", ""])

    def test_kernel_without_target(self) -> None:
        with pytest.raises(bc.BuildCheckError, match="no target"):
            bc.parse_specs([":6.12-rhel10.2"])


class TestPlan:
    def _plan(self, **kw: object) -> bc.Plan:
        plan = bc.Plan(
            bc.Spec("rocky10", "6.12-rhel10.3"),
            "x86_64",
            kernel="6.12-rhel10.3",
            build_tree=Path("/a/build-tree"),
            container_tag="ltvm-build-rocky10",
        )
        for k, v in kw.items():
            setattr(plan, k, v)
        return plan

    def test_nothing_missing(self) -> None:
        plan = self._plan(container_ok=True, kernel_ok=True)
        assert plan.missing() == []
        assert plan.prepare_commands(Path("/t")) == []

    def test_missing_kernel_says_where(self) -> None:
        plan = self._plan(container_ok=True)
        assert plan.missing() == [
            "kernel 6.12-rhel10.3 has no build tree at /a/build-tree"
        ]
        assert plan.prepare_commands(Path("/t")) == [
            [
                "build",
                "kernel",
                "rocky10",
                "--kernel",
                "6.12-rhel10.3",
                "--arch",
                "x86_64",
                "--lustre-tree",
                "/t",
            ]
        ]

    def test_partial_kernel_forced_and_compat_passed(self) -> None:
        plan = self._plan(container_ok=True, kernel_partial=True)
        assert plan.missing() == [
            "kernel 6.12-rhel10.3 build tree at /a/build-tree has no "
            "Module.symvers"
        ]
        (cmd,) = plan.prepare_commands(Path("/t"), force_compat=True)
        assert cmd[-2:] == ["--force", "--force-compat"]

    def test_kernel_built_as_asked_not_as_resolved(self) -> None:
        plan = self._plan(container_ok=True, kernel="6.18.1-6.18.1")
        plan.spec = bc.Spec("mainline", "6.18.1")
        (cmd,) = plan.prepare_commands(Path("/t"))
        assert cmd[cmd.index("--kernel") + 1] == "6.18.1"
        plan.spec = bc.Spec("mainline")
        (cmd,) = plan.prepare_commands(Path("/t"))
        assert "--kernel" not in cmd

    def test_dedupe_same_build(self) -> None:
        a = self._plan()
        b = bc.Plan(bc.Spec("rocky10"), "x86_64", kernel="6.12-rhel10.3")
        c = bc.Plan(bc.Spec("rocky10"), "aarch64", kernel="6.12-rhel10.3")
        assert bc.dedupe([a, b, c]) == [a, c]

    def test_container_before_kernel_never_an_image(self) -> None:
        cmds = self._plan().prepare_commands(Path("/t"))
        assert [c[:2] for c in cmds] == [
            ["build", "container"],
            ["build", "kernel"],
        ]
        assert not any("image" in c or "all" in c for c in cmds)

    def test_name_is_file_safe(self) -> None:
        plan = self._plan(kernel="6.12/odd name")
        assert plan.name == "rocky10-6.12_odd_name-x86_64"


class TestResolve:
    def test_ready(self, tmp_path: Path) -> None:
        tree = tmp_path / "k" / "build-tree"
        tree.mkdir(parents=True)
        (tree / "Module.symvers").write_text("")
        tc = SimpleNamespace(
            resolve_kernel=lambda k: "5.14-rhel9.7",
            kernel_output_dir=lambda kernel: tmp_path / "k",
            container_tag="ltvm-build-rocky9",
            lustre_mode="client",
        )
        with (
            patch("ltvm_pkg.target_config.TargetConfig", return_value=tc),
            patch.object(bc, "container_present", return_value=True),
        ):
            plan = bc.resolve(bc.Spec("rocky9"), "x86_64")
        assert plan.error is None
        assert plan.kernel_ok and plan.container_ok
        assert plan.server is False

    def test_container_loaded_from_artifacts(self, tmp_path: Path) -> None:
        tc = SimpleNamespace(
            resolve_kernel=lambda k: "k",
            kernel_output_dir=lambda kernel: tmp_path,
            container_tag="ltvm-build-rocky9",
            lustre_mode="server_ldiskfs",
        )
        loaded = []
        with (
            patch("ltvm_pkg.target_config.TargetConfig", return_value=tc),
            patch.object(bc, "container_present", return_value=False),
        ):
            plan = bc.resolve(
                bc.Spec("rocky9"),
                "x86_64",
                load_saved=lambda t: loaded.append(t) or True,
            )
        assert loaded == [tc]
        assert plan.container_ok and not plan.kernel_ok

    def test_undeclared_unbuilt_kernel_is_an_error(
        self, tmp_path: Path
    ) -> None:
        tc = SimpleNamespace(
            resolve_kernel=lambda k: k,
            kernel_output_dir=lambda kernel: tmp_path / kernel,
            container_tag="ltvm-build-rocky9",
            lustre_mode="server_ldiskfs",
            declared_kernels=lambda: ["5.14-rhel9.7", "5.14-rhel9.8"],
            is_upstream=False,
        )
        with (
            patch("ltvm_pkg.target_config.TargetConfig", return_value=tc),
            patch.object(bc, "container_present", return_value=True),
        ):
            bad = bc.resolve(bc.Spec("rocky9", "5.99"), "x86_64")
            later = bc.resolve(
                bc.Spec("rocky9", "5.14-rhel9.8-5.14.0-1.el9_8"), "x86_64"
            )
        assert bad.error is not None and "declared: 5.14-rhel9.7" in bad.error
        # declared but not built: not-ready, which --prepare can fix
        assert later.error is None and not later.kernel_ok
        # kernel.org takes any version
        tc.is_upstream = True
        with (
            patch("ltvm_pkg.target_config.TargetConfig", return_value=tc),
            patch.object(bc, "container_present", return_value=True),
        ):
            exact = bc.resolve(bc.Spec("mainline", "6.18.1"), "x86_64")
        assert exact.error is None

    def test_unknown_kernel_is_an_error(self) -> None:
        def bad(k: str | None) -> str:
            raise ValueError("no kernel 9.9")

        tc = SimpleNamespace(resolve_kernel=bad)
        with patch("ltvm_pkg.target_config.TargetConfig", return_value=tc):
            plan = bc.resolve(bc.Spec("rocky9", "9.9"), "x86_64")
        assert plan.error == "rocky9:9.9: no kernel 9.9"


# ── tree copies ─────────────────────────────────────────────────────────────


def _git(tree: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(tree), *args],
        check=True,
        capture_output=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
            "HOME": str(tree),
            "PATH": "/usr/bin:/bin",
        },
    )


class TestCopyTree:
    def test_git_tree_copies_the_working_tree(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        (src / "lustre").mkdir(parents=True)
        (src / ".gitignore").write_text("*.o\n")
        (src / "lustre" / "a.c").write_text("old\n")
        (src / "gone.c").write_text("x\n")
        _git(src, "init", "-q")
        _git(src, "add", ".")
        _git(src, "commit", "-q", "-m", "c")
        _git(src, "tag", "-a", "-m", "t", "2.17.0")
        (src / "lustre" / "a.c").write_text("edited\n")
        (src / "new.c").write_text("new\n")
        (src / "lustre" / "a.o").write_text("built\n")
        (src / "gone.c").unlink()
        (src / ".ltvm-last-build").write_text("rocky9\n")
        (src / ".ltvm-staging" / "x").mkdir(parents=True)
        (src / ".ltvm-staging" / "x" / "f").write_text("")

        dst = tmp_path / "trees" / "one"
        assert bc.copy_tree(src, dst) == "git"
        assert (dst / "lustre" / "a.c").read_text() == "edited\n"
        assert (dst / "new.c").read_text() == "new\n"
        assert not (dst / "lustre" / "a.o").exists()
        assert not (dst / "gone.c").exists()
        assert not (dst / ".ltvm-last-build").exists()
        assert not (dst / ".ltvm-staging").exists()
        assert not (dst / ".git").exists()
        # the copy cannot describe itself, so it carries the version
        version = (dst / "LUSTRE-VERSION-FILE").read_text()
        assert version.startswith("LUSTRE_VERSION = 2.17.0")
        assert version.strip().endswith("_dirty")
        # the file list is not left beside the copy
        assert sorted(p.name for p in dst.parent.iterdir()) == ["one"]

    def test_plain_tree_copied_whole_less_ltvm_state(
        self, tmp_path: Path
    ) -> None:
        src = tmp_path / "src"
        (src / "lustre").mkdir(parents=True)
        (src / "lustre" / "a.c").write_text("x\n")
        (src / ".ltvm-configure-rocky9-x86_64").write_text("h\n")
        dst = tmp_path / "dst"
        assert bc.copy_tree(src, dst) == "plain"
        assert (dst / "lustre" / "a.c").exists()
        assert not (dst / ".ltvm-configure-rocky9-x86_64").exists()

    def test_existing_destination_refused(self, tmp_path: Path) -> None:
        (tmp_path / "src").mkdir()
        (tmp_path / "dst").mkdir()
        with pytest.raises(FileExistsError):
            bc.copy_tree(tmp_path / "src", tmp_path / "dst")


# ── how many at once ────────────────────────────────────────────────────────


class TestPlanSlots:
    def test_one_per_four_cpus_capped_by_targets(self) -> None:
        big = 1024 * GIB
        assert bc.plan_slots(3, 32, big) == bc.Slots(3, 10)
        assert bc.plan_slots(20, 32, big) == bc.Slots(8, 4)

    def test_no_memory_figure_one_at_a_time(self) -> None:
        slots = bc.plan_slots(4, 12, None)
        assert (slots.jobs, slots.make_jobs) == (1, 12)
        assert "--jobs" in slots.note

    def test_jobs_and_make_jobs_asked_for(self) -> None:
        assert bc.plan_slots(5, 32, None, jobs=2) == bc.Slots(2, 16)
        assert bc.plan_slots(5, 32, None, jobs=2, make_jobs=3) == bc.Slots(2, 3)

    def test_memory_cuts_builds_and_says_so(self) -> None:
        slots = bc.plan_slots(4, 16, 6 * GIB)
        assert slots.jobs < 4
        assert slots.jobs * bc.build_bytes(slots.make_jobs) <= 6 * GIB
        assert "6.0 GiB" in slots.note

    def test_one_build_shrinks_make_jobs(self) -> None:
        slots = bc.plan_slots(1, 64, 2 * GIB)
        assert slots.jobs == 1
        assert bc.build_bytes(slots.make_jobs) <= 2 * GIB

    def test_budget_caps_only_the_default_make_jobs(self) -> None:
        big = 1024 * GIB
        assert bc.plan_slots(1, 32, big, max_make_jobs=8) == bc.Slots(1, 8)
        assert bc.plan_slots(
            1, 32, big, make_jobs=20, max_make_jobs=8
        ) == bc.Slots(1, 20)

    def test_no_builds(self) -> None:
        assert bc.plan_slots(0, 8, None).jobs == 0


# ── errors from a log ───────────────────────────────────────────────────────

LOG_COMPILE = """\
$ ltvm build lustre rocky9 --compile-only
  CC [M]  /lustre/lustre/llite/file.o
/lustre/lustre/llite/file.c: In function 'll_file_read':
/lustre/lustre/llite/file.c:123:9: error: 'bogus' undeclared (first use in this function)
/lustre/lustre/llite/file.c:123:9: error: 'bogus' undeclared (first use in this function)
/lustre/lustre/llite/file.c:130:2: error: unused variable 'x' [-Werror=unused-variable]
cc1: all warnings being treated as errors
make[4]: *** [scripts/Makefile.build:243: /lustre/lustre/llite/file.o] Error 1
make[1]: *** [Makefile:1923: /lustre] Error 2
error: Lustre build failed: Container build failed (rc=2)
"""

LOG_CONFIGURE = """\
checking whether to build Lustre server support... yes
configure: error: Kernel o2ib support could not be found
--- last 3 lines of /lustre/config.log ---
conftest.c:12:5: error: implicit declaration of function 'foo'
configure: error: Kernel o2ib support could not be found
--- end /lustre/config.log ---

error: Lustre build failed: Container build failed (rc=1)
"""


class TestExtractErrors:
    def test_compile_errors_relative_and_once(self) -> None:
        errs = bc.extract_errors(LOG_COMPILE)
        assert [(e.kind, e.file, e.line) for e in errs] == [
            ("compile", "lustre/llite/file.c", 123),
            ("compile", "lustre/llite/file.c", 130),
        ]
        assert errs[0].text.startswith("lustre/llite/file.c:123:9: error:")
        assert errs[0].message == (
            "'bogus' undeclared (first use in this function)"
        )
        assert errs[0].as_dict()["file"] == "lustre/llite/file.c"

    def test_configure_error_not_the_quoted_probes(self) -> None:
        errs = bc.extract_errors(LOG_CONFIGURE)
        assert [e.kind for e in errs] == ["configure"]
        assert errs[0].message == "Kernel o2ib support could not be found"

    def test_make_line_only_when_nothing_else(self) -> None:
        log = "make[2]: *** [Makefile:10: all] Error 2\n"
        errs = bc.extract_errors(log)
        assert [e.kind for e in errs] == ["make"]
        assert [e.kind for e in bc.extract_errors(LOG_COMPILE)] == [
            "compile",
            "compile",
        ]

    def test_link_modpost_and_compat(self) -> None:
        log = (
            "ld: liblustreapi.a(x.o): undefined reference to `foo'\n"
            'ERROR: modpost: "ldiskfs_foo" [/lustre/osd/osd_ldiskfs.ko] '
            "undefined!\n"
            "[refuse] kernel 6.4.0 is not listed in lustre/ChangeLog\n"
            "conftest.o: undefined reference to `bar'\n"
        )
        errs = bc.extract_errors(log)
        assert [e.kind for e in errs] == ["link", "modpost", "compat"]
        assert "[osd/osd_ldiskfs.ko]" in errs[1].text

    def test_limit(self) -> None:
        log = "".join(f"/lustre/a.c:{i}:1: error: e{i}\n" for i in range(30))
        assert len(bc.extract_errors(log, limit=4)) == 4

    def test_single_dash_disable_modules(self) -> None:
        from ltvm_pkg.lustre_build import configure_builds_modules

        assert not configure_builds_modules("./configure -disable-modules")

    def test_ld_relocation_error(self) -> None:
        log = (
            "/usr/bin/ld: foo.o: relocation R_X86_64_32 against `.rodata' "
            "can not be used when making a shared object; recompile with "
            "-fPIC\n"
            "make[2]: *** [libfoo.so] Error 1\n"
        )
        errs = bc.extract_errors(log)
        assert errs[0].kind == "link" and "-fPIC" in errs[0].text

    def test_compiler_errors_without_location(self) -> None:
        log = (
            "cc1: error: '-Wno-error=foo': no option '-Wfoo'\n"
            "make[3]: *** [x.o] Error 1\n"
        )
        errs = bc.extract_errors(log)
        assert [e.kind for e in errs] == ["compile"]
        assert errs[0].message == "'-Wno-error=foo': no option '-Wfoo'"

    def test_zero_limit(self) -> None:
        assert bc.extract_errors(LOG_COMPILE, limit=0) == []

    def test_ltvm_message_is_the_last(self) -> None:
        assert bc.ltvm_message(LOG_COMPILE) == (
            "Lustre build failed: Container build failed (rc=2)"
        )
        assert bc.ltvm_message("all good\n") is None


class TestReport:
    def test_table_then_failures(self) -> None:
        ok = bc.Plan(bc.Spec("rocky9"), "x86_64", kernel="k9")
        bad = bc.Plan(bc.Spec("ubuntu2404"), "x86_64", kernel="k24")
        bad.server = False
        absent = bc.Plan(bc.Spec("rocky10", "k10"), "x86_64", kernel="k10")
        text = bc.report(
            [
                bc.Result(ok, bc.PASS, 125.0),
                bc.Result(
                    bad,
                    bc.FAIL,
                    61.0,
                    log=Path("/l/u.log"),
                    errors=bc.extract_errors(LOG_COMPILE)[:1],
                ),
                bc.Result(absent, bc.NOT_READY, message="kernel k10 missing"),
            ]
        )
        lines = text.splitlines()
        assert lines[0].split() == [
            "TARGET",
            "KERNEL",
            "ARCH",
            "BUILD",
            "RESULT",
            "TIME",
        ]
        assert lines[1].split() == [
            "rocky9",
            "k9",
            "x86_64",
            "server",
            "PASS",
        ] + ["2m05s"]
        assert lines[2].split()[3:] == ["client", "FAIL", "1m01s"]
        assert lines[3].split()[4:] == ["NOT-READY", "-"]
        assert "  lustre/llite/file.c:123:9: error: 'bogus' undeclared" in text
        assert "  log: /l/u.log" in text
        assert "rocky10:k10 (x86_64): not-ready" in text
        assert "rocky9 (x86_64)" not in text


# ── the command ─────────────────────────────────────────────────────────────


def _args(tmp_path: Path, **kw: object) -> argparse.Namespace:
    base = dict(
        json=False,
        arch="x86_64",
        targets=["rocky9,ubuntu2404"],
        lustre_tree=str(tmp_path / "lustre"),
        enable_server=False,
        disable_server=False,
        configure=None,
        jobs=None,
        make_jobs=None,
        prepare=False,
        max_errors=10,
        work_dir=str(tmp_path / "work"),
        log_dir=None,
        keep_trees=False,
        force_compat=False,
    )
    base.update(kw)
    return argparse.Namespace(**base)


class TestChildArgs:
    def test_compile_only_on_the_copy(self, tmp_path: Path) -> None:
        from ltvm_pkg.cli.check import _child_args

        plan = bc.Plan(bc.Spec("rocky9"), "x86_64", kernel="k9")
        argv = _child_args(_args(tmp_path), plan, Path("/c"), 6)
        assert argv[:3] == ["build", "lustre", "rocky9"]
        for flag in ("--compile-only", "--force", "--enable-server"):
            assert flag in argv
        assert argv[argv.index("--lustre-tree") + 1] == "/c"
        assert argv[argv.index("--kernel") + 1] == "k9"
        assert argv[argv.index("--jobs") + 1] == "6"
        assert not any(a.startswith("--configure") for a in argv)

    def test_configure_client_arch(self, tmp_path: Path) -> None:
        import shlex

        from ltvm_pkg.cli.check import _child_args

        plan = bc.Plan(bc.Spec("rocky9"), "aarch64", kernel="k9")
        plan.server = False
        args = _args(
            tmp_path,
            configure="--with-o2ib=no CFLAGS='-O2 -g'",
            force_compat=True,
        )
        argv = _child_args(args, plan, Path("/c"), 2)
        assert "--disable-server" in argv and "--force-compat" in argv
        assert argv[argv.index("--arch") + 1] == "aarch64"
        cfg = next(a for a in argv if a.startswith("--configure="))
        assert shlex.split(cfg.split("=", 1)[1]) == [
            "--with-o2ib=no",
            "CFLAGS=-O2 -g",
        ]


def _lustre_tree(tmp_path: Path) -> Path:
    tree = tmp_path / "lustre"
    (tree / "lustre" / "kernel_patches").mkdir(parents=True)
    (tree / "lustre" / "llite").mkdir()
    (tree / "lustre" / "llite" / "file.c").write_text("int x;\n")
    return tree


def _fake_resolve(missing: set[str]):
    def resolve(spec, arch, load_saved=None):
        plan = bc.Plan(
            spec,
            arch,
            kernel=f"{spec.target}-k",
            build_tree=Path(f"/a/{spec.target}/build-tree"),
            container_tag=f"ltvm-build-{spec.target}",
            container_ok=True,
            kernel_ok=spec.target not in missing,
        )
        return plan

    return resolve


def _run(tmp_path: Path, args: argparse.Namespace, logs: dict, rcs: dict):
    """cmd_build_check with the per-target builds faked: each writes
    *logs[target]* and returns *rcs[target]*."""
    from ltvm_pkg.cli import check

    calls: list[list[str]] = []

    def fake_run(self, slot, argv, log):
        calls.append(argv)
        target = argv[2]
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a") as f:
            f.write(logs.get(target, ""))
        return rcs.get(target, 0)

    with (
        patch.object(bc, "resolve", side_effect=_fake_resolve({"rocky10"})),
        patch("ltvm_pkg.cli.build._preflight_podman", return_value=None),
        patch("ltvm_pkg.release_build.Runner.run", fake_run),
        patch.object(bc, "mem_available", return_value=None),
    ):
        rc = check.cmd_build_check(args)
    return rc, calls


class TestCmdBuildCheck:
    def test_pass_fail_and_not_ready(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _lustre_tree(tmp_path)
        args = _args(
            tmp_path, targets=["rocky9,ubuntu2404", "rocky10"], json=True
        )
        rc, calls = _run(
            tmp_path,
            args,
            logs={
                "rocky9": "--- Compile complete: 97 kernel modules, nothing "
                "installed\n",
                "ubuntu2404": LOG_COMPILE,
            },
            rcs={"ubuntu2404": 1},
        )
        assert rc == 1
        out = json.loads(capsys.readouterr().out)
        by = {r["target"]: r for r in out["results"]}
        assert [r["target"] for r in out["results"]] == [
            "rocky9",
            "ubuntu2404",
            "rocky10",
        ]
        assert by["rocky9"]["status"] == "pass"
        assert by["rocky9"]["modules"] == 97
        assert by["ubuntu2404"]["status"] == "fail"
        assert by["ubuntu2404"]["errors"][0]["file"] == "lustre/llite/file.c"
        assert by["ubuntu2404"]["message"].startswith("Lustre build failed")
        assert by["rocky10"]["status"] == "not-ready"
        assert "ltvm build kernel rocky10" in by["rocky10"]["message"]
        assert out["passed"] is False
        # nothing was built for the target that is not ready
        assert sorted(c[2] for c in calls) == ["rocky9", "ubuntu2404"]
        # each build had its own copy, and none is left
        trees = {c[c.index("--lustre-tree") + 1] for c in calls}
        assert len(trees) == 2
        assert not any(Path(t).exists() for t in trees)
        summary = Path(out["log_dir"]) / "summary.json"
        assert json.loads(summary.read_text())["passed"] is False
        log = Path(by["ubuntu2404"]["log"])
        assert "error: 'bogus' undeclared" in log.read_text()

    def test_all_pass_exits_zero_and_keeps_trees(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _lustre_tree(tmp_path)
        rc, calls = _run(
            tmp_path, _args(tmp_path, keep_trees=True), logs={}, rcs={}
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "PASS" in out and "FAIL" not in out
        for c in calls:
            copy = Path(c[c.index("--lustre-tree") + 1])
            assert (copy / "lustre" / "llite" / "file.c").exists()

    def test_prepare_builds_what_is_missing_first(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _lustre_tree(tmp_path)
        args = _args(tmp_path, targets=["rocky10"], prepare=True)
        built: set[str] = set()

        def resolve(spec, arch, load_saved=None):
            plan = _fake_resolve(set())(spec, arch)
            plan.kernel_ok = "kernel" in built
            return plan

        from ltvm_pkg.cli import check

        calls: list[list[str]] = []

        logs: dict[str, Path] = {}

        def fake_run(self, slot, argv, log):
            calls.append(argv)
            built.add(argv[1])
            logs[argv[1]] = log
            return 0

        with (
            patch.object(bc, "resolve", side_effect=resolve),
            patch("ltvm_pkg.cli.build._preflight_podman", return_value=None),
            patch("ltvm_pkg.release_build.Runner.run", fake_run),
        ):
            rc = check.cmd_build_check(args)
        assert rc == 0
        assert [c[:2] for c in calls] == [
            ["build", "kernel"],
            ["build", "lustre"],
        ]
        assert calls[0][calls[0].index("--arch") + 1] == "x86_64"
        # the kernel build reads the source tree; only Lustre gets a copy
        src = str(tmp_path / "lustre")
        assert calls[0][calls[0].index("--lustre-tree") + 1] == src
        assert calls[1][calls[1].index("--lustre-tree") + 1] != src
        # the kernel build's errors are not read as the Lustre build's
        assert logs["kernel"].name.endswith(".prepare.log")
        assert logs["lustre"].name.endswith("x86_64.log")

    def test_log_dir_inside_tree_refused(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        tree = _lustre_tree(tmp_path)
        rc, calls = _run(
            tmp_path,
            _args(tmp_path, log_dir=str(tree / "logs")),
            logs={},
            rcs={},
        )
        assert rc == 1 and calls == []
        assert "--log-dir" in capsys.readouterr().err

    def test_json_stdout_kept_from_preflight_children(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        from ltvm_pkg.cli import check

        with check._stdout_to_stderr(True):
            subprocess.run(["echo", "machine started"], check=True)
        print("result")
        out, err = capfd.readouterr()
        assert out == "result\n" and "machine started" in err

    def test_no_user_name_falls_back_to_uid(self, tmp_path: Path) -> None:
        from ltvm_pkg.cli import check

        with patch("getpass.getuser", side_effect=OSError("no user")):
            work = check._work_dir(argparse.Namespace(work_dir=None))
        assert work.name == f"uid{os.getuid()}"

    def test_work_dir_inside_tree_refused(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        tree = _lustre_tree(tmp_path)
        rc, calls = _run(
            tmp_path,
            _args(tmp_path, work_dir=str(tree / "bc")),
            logs={},
            rcs={},
        )
        assert rc == 1 and calls == []
        assert "inside the Lustre tree" in capsys.readouterr().err

    def test_bad_counts_refused(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _lustre_tree(tmp_path)
        for kw in ({"jobs": 0}, {"make_jobs": -1}, {"max_errors": -1}):
            rc, calls = _run(tmp_path, _args(tmp_path, **kw), logs={}, rcs={})
            assert rc == 1 and calls == []
        assert "--make-jobs must be at least 1" in capsys.readouterr().err

    def test_reused_log_dir_starts_each_log_afresh(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _lustre_tree(tmp_path)
        log_dir = tmp_path / "logs"
        args = _args(
            tmp_path, targets=["rocky9"], log_dir=str(log_dir), json=True
        )
        _run(tmp_path, args, logs={"rocky9": LOG_COMPILE}, rcs={"rocky9": 1})
        capsys.readouterr()
        rc, _ = _run(tmp_path, args, logs={}, rcs={})
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["results"][0]["status"] == "pass"
        assert (
            "bogus" not in (log_dir / "rocky9-rocky9-k-x86_64.log").read_text()
        )

    def test_unknown_target_fails_before_building(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from ltvm_pkg.cli import check

        _lustre_tree(tmp_path)

        def resolve(spec, arch, load_saved=None):
            return bc.Plan(spec, arch, error=f"{spec.label}: unknown target")

        with (
            patch.object(bc, "resolve", side_effect=resolve),
            patch("ltvm_pkg.cli.build._preflight_podman", return_value=None),
            patch("ltvm_pkg.release_build.Runner.run") as run,
        ):
            rc = check.cmd_build_check(_args(tmp_path, targets=["nope"]))
        assert rc == 1
        run.assert_not_called()
        assert "nope: unknown target" in capsys.readouterr().err

    def test_parser(self) -> None:
        from tests.test_parser_coverage import ltvm

        parser = ltvm.build_parser()
        ns = parser.parse_args(
            [
                "build",
                "check",
                "--targets",
                "rocky9,rocky10",
                "--disable-server",
                "--configure=--with-o2ib=no",
                "--jobs",
                "2",
            ]
        )
        assert ns.func.__name__ == "cmd_build_check"
        assert ns.targets == ["rocky9,rocky10"] and ns.disable_server
        assert ns.configure == "--with-o2ib=no"
        with pytest.raises(SystemExit):
            parser.parse_args(
                ["build", "check", "--enable-server", "--disable-server"]
            )


# ── build lustre --compile-only ─────────────────────────────────────────────


def _compile_only(
    tmp_path: Path,
    rc: int = 0,
    eof: bool = False,
    marker: bool = True,
    compile_only: bool = True,
) -> tuple[Path, dict]:
    """_build_in_container with a podman whose make leaves one module in
    the tree (and with *marker*, the compiled marker; without
    *compile_only*, an installed staging)."""
    from ltvm_pkg import lustre_build as lb

    lustre_tree = tmp_path / "lustre"
    (lustre_tree / "lustre" / "kernel_patches").mkdir(parents=True)
    (lustre_tree / "lnet").mkdir()
    build_tree = tmp_path / "kernel" / "build-tree"
    (build_tree / "include" / "config").mkdir(parents=True)
    (build_tree / "include" / "config" / "kernel.release").write_text("1.2.3")
    (build_tree / "Module.symvers").write_text("")
    (build_tree / ".config").write_text(
        "CONFIG_INFINIBAND=m\nCONFIG_INFINIBAND_ADDR_TRANS=y\n"
    )
    captured: dict = {}

    def fake_podman(cmd, **kw):
        captured["cmd"] = cmd
        (lustre_tree / "lnet" / "lnet.ko").write_text("")
        # written after the attempt began, beyond the clock's granularity
        later = time.time() + 5
        if marker:
            # what the script's echo writes: this build's token
            m = re.search(rf"echo (\w+) > {lb.COMPILED_MARKER}", cmd[-1])
            assert m
            (lustre_tree / lb.COMPILED_MARKER).write_text(m.group(1) + "\n")
        staging = [a for a in cmd if a.endswith(":/staging")]
        if staging:
            st = Path(staging[0].rsplit(":", 1)[0])
            ko = st / "lib" / "modules" / "1.2.3" / "extra" / "lnet.ko"
            ko.parent.mkdir(parents=True)
            ko.write_text("")
            os.utime(ko, (later, later))
            (st / "sbin").mkdir()
            (st / "sbin" / "mount.lustre").write_text("")
        return SimpleNamespace(returncode=rc, cleanup_eof=eof)

    # an x86_64 host, so the script is a native build on any CI runner
    with (
        patch.object(lb, "run_podman_with_cleanup", side_effect=fake_podman),
        patch.object(lb, "_show_configure_log", return_value=False),
        patch("platform.machine", return_value="x86_64"),
    ):
        captured["result"] = lb._build_in_container(
            lustre_tree,
            build_tree,
            "ltvm-build-rocky9",
            "1.2.3",
            True,
            None,
            4,
            False,
            target="rocky9",
            compile_only=compile_only,
        )
    return lustre_tree, captured


class TestCompileOnly:
    def test_make_without_install_or_staging(self, tmp_path: Path) -> None:
        tree, got = _compile_only(tmp_path)
        cmd = got["cmd"]
        script = cmd[-1]
        assert 'make -j"$JOBS"' in script
        assert "/ltvm-install.sh" not in " ".join(cmd)
        assert "/staging" not in script
        assert not any(a.endswith(":/staging") for a in cmd)
        assert not (tree / ".ltvm-staging").exists()
        assert got["result"]["staging"] is None
        assert got["result"]["ko_count"] == 1
        # the tree's own stamps still record what it is configured for
        assert (tree / ".ltvm-configure-rocky9-x86_64").is_file()

    def test_failure_raises(self, tmp_path: Path) -> None:
        with pytest.raises(RuntimeError, match="Container build failed"):
            _compile_only(tmp_path, rc=2)

    def test_marker_written_only_after_make(self, tmp_path: Path) -> None:
        from ltvm_pkg.lustre_build import COMPILED_MARKER

        _, got = _compile_only(tmp_path)
        script = got["cmd"][-1]
        rm = script.index(f"rm -f {COMPILED_MARKER}")
        make = script.index('make -j"$JOBS"')
        touch = script.index(f"> {COMPILED_MARKER}")
        assert rm < make < touch

    def test_old_marker_is_not_this_builds(self, tmp_path: Path) -> None:
        from ltvm_pkg import lustre_build as lb

        tree = tmp_path / "lustre"
        tree.mkdir()
        # an earlier build's marker, dated ahead by a clock that moved
        (tree / lb.COMPILED_MARKER).write_text("0123456789abcdef\n")
        later = time.time() + 3600
        os.utime(tree / lb.COMPILED_MARKER, (later, later))
        with pytest.raises(RuntimeError, match="Container build failed"):
            _compile_only(tmp_path, rc=255, eof=True, marker=False)

    def test_no_modules_is_a_failure(self, tmp_path: Path) -> None:
        from ltvm_pkg import lustre_build as lb

        with (
            patch.object(lb, "built_modules", return_value=[]),
            pytest.raises(RuntimeError, match="built no kernel modules"),
        ):
            _compile_only(tmp_path)

    def test_cleanup_eof_needs_the_marker(self, tmp_path: Path) -> None:
        # modules from a make that failed part-way are not a pass
        with pytest.raises(RuntimeError, match="Container build failed"):
            _compile_only(tmp_path / "a", rc=255, eof=True, marker=False)
        _, got = _compile_only(tmp_path / "b", rc=255, eof=True)
        assert got["result"]["ko_count"] == 1

    def test_cleanup_eof_after_full_install_still_succeeds(
        self, tmp_path: Path
    ) -> None:
        _, got = _compile_only(
            tmp_path, rc=255, eof=True, marker=False, compile_only=False
        )
        assert got["result"]["staging"]

    def test_takes_no_staging_lock(self, tmp_path: Path) -> None:
        from ltvm_pkg import lustre_build as lb

        tree = tmp_path / "lustre"
        (tree / "lustre" / "kernel_patches").mkdir(parents=True)
        build_tree = tmp_path / "bt"
        build_tree.mkdir()
        (build_tree / "Module.symvers").write_text("")
        with (
            patch.object(lb, "_container_exists", return_value=True),
            patch.object(lb, "_build_in_container") as inner,
            patch.object(lb, "staging_lock") as lock,
        ):
            lb.build_lustre(
                tree,
                build_tree,
                container_tag="ltvm-build-rocky9",
                target="rocky9",
                kernel="k",
                compile_only=True,
            )
        lock.assert_not_called()
        assert inner.call_args.kwargs["compile_only"] is True


class TestRound3:
    def test_failed_copy_leaves_nothing(self, tmp_path: Path) -> None:
        src = _lustre_tree(tmp_path)
        subprocess.run(["git", "init", "-q", str(src)], check=True)
        dst = tmp_path / "copy"
        with (
            patch.object(bc, "_tracked_and_new", side_effect=OSError("full")),
            pytest.raises(OSError),
        ):
            bc.copy_tree(src, dst)
        assert not dst.exists()

    def test_unbalanced_configure_refused_up_front(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _lustre_tree(tmp_path)
        rc, calls = _run(
            tmp_path, _args(tmp_path, configure="--with-x='a"), logs={}, rcs={}
        )
        assert rc == 1 and calls == []
        assert "--configure" in capsys.readouterr().err


class TestRound3More:
    def test_server_flags_in_configure_refused(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _lustre_tree(tmp_path)
        rc, calls = _run(
            tmp_path,
            _args(tmp_path, configure="-disable-server --with-o2ib=no"),
            logs={},
            rcs={},
        )
        assert rc == 1 and calls == []
        assert "--disable-server to build check" in capsys.readouterr().err


class TestPrune:
    def test_old_ended_runs_go_kept_and_running_stay(
        self, tmp_path: Path
    ) -> None:
        trees = tmp_path / "trees"
        logs = tmp_path / "logs"
        now = time.time()
        old = now - bc.PRUNE_AGE - 60

        def make(p: Path, when: float, d: bool = True) -> Path:
            if d:
                p.mkdir(parents=True)
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("")
            os.utime(p, (when, when))
            return p

        ended = "20260101-000000-7-aaa111"
        make(trees / f"{ended}-rocky9-k-x86_64", old)
        make(trees / f"{ended}-rocky9-k-x86_64.files", old, d=False)
        make(trees / f"{ended}.lock", old, d=False)
        kept = trees / f"{ended}-rocky10-k-x86_64"
        kept.mkdir(parents=True)
        (kept / bc.KEEP_MARKER).touch()
        os.utime(kept, (old, old))
        make(trees / "20260101-000000-8-bbb222-rocky9-k-x86_64", now)
        # a run that is old but still going, holding its lock
        running = "20260101-000000-9-ccc333"
        make(trees / f"{running}-rocky9-k-x86_64", old)
        held = bc.run_lock(trees, running)
        os.utime(trees / f"{running}.lock", (old, old))
        make(trees / ".ltvm-ccache", old)
        for i in range(bc.KEEP_RUNS + 3):
            make(logs / f"2026010{i // 10}-0000{i % 10:02d}-7-aaa111", old)
        make(logs / "20260109-000000-9-ddd444", now)
        try:
            bc.prune(trees, logs, now=now)
        finally:
            held.close()
        assert {p.name for p in trees.iterdir()} == {
            ".ltvm-ccache",
            f"{ended}-rocky10-k-x86_64",
            "20260101-000000-8-bbb222-rocky9-k-x86_64",
            f"{running}-rocky9-k-x86_64",
            f"{running}.lock",
        }
        assert len(list(logs.iterdir())) == bc.KEEP_RUNS
        assert (logs / "20260109-000000-9-ddd444").is_dir()


class TestRound4:
    def test_cgroup_headroom_least_over_parents(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "cg"
        job = root / "ci" / "job"
        job.mkdir(parents=True)
        (root / "ci" / "memory.max").write_text(f"{16 * GIB}\n")
        (root / "ci" / "memory.current").write_text(f"{14 * GIB}\n")
        (root / "ci" / "memory.stat").write_text("anon 1\n")
        (job / "memory.max").write_text("max\n")
        proc = tmp_path / "cgroup"
        proc.write_text("0::/ci/job\n")
        file = tmp_path / "meminfo"
        file.write_text(
            f"MemTotal: {64 << 20} kB\nMemAvailable: {40 << 20} kB\n"
        )
        monkeypatch.setattr(meminfo, "MEMINFO", file)
        monkeypatch.setattr("platform.system", lambda: "Linux")
        monkeypatch.setattr(host_memory, "_CGROUP_ROOT", root)
        monkeypatch.setattr(host_memory.qemu_scope, "_PROC_SELF_CGROUP", proc)
        assert bc.mem_available() == 2 * GIB
        # Regression: of the page cache only the inactive part counted as
        # free, so once it was warm fewer builds ran than fit.
        (root / "ci" / "memory.stat").write_text(
            f"anon 1\ninactive_file {2 * GIB}\nactive_file {6 * GIB}\n"
            f"slab_reclaimable {GIB}\n"
        )
        assert bc.mem_available() == 11 * GIB
        proc.write_text("0::/\n")
        assert bc.mem_available() == 40 * GIB
        file.unlink()
        assert bc.mem_available() is None

    def test_short_kernel_prefers_a_complete_build(
        self, tmp_path: Path
    ) -> None:
        kernels = tmp_path / "kernels"
        newer = kernels / "5.14-rhel9.7-5.14.0-611.55.1.el9_7" / "build-tree"
        older = kernels / "5.14-rhel9.7-5.14.0-611.13.1.el9_7" / "build-tree"
        newer.mkdir(parents=True)
        older.mkdir(parents=True)
        (older / "Module.symvers").write_text("")
        tc = SimpleNamespace(
            resolve_kernel=lambda k: "5.14-rhel9.7-5.14.0-611.55.1.el9_7",
            kernel_output_dir=lambda kernel: kernels / kernel,
            container_tag="ltvm-build-rocky9",
            lustre_mode="server_ldiskfs",
            default_kernel="5.14-rhel9.7",
            is_upstream=False,
        )
        with (
            patch("ltvm_pkg.target_config.TargetConfig", return_value=tc),
            patch.object(bc, "container_present", return_value=True),
        ):
            plan = bc.resolve(bc.Spec("rocky9"), "x86_64")
        assert plan.kernel == "5.14-rhel9.7-5.14.0-611.13.1.el9_7"
        assert plan.kernel_ok and not plan.missing()

    def test_log_dir_in_use_refused(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import fcntl

        _lustre_tree(tmp_path)
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        with open(log_dir / ".ltvm-build-check.lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            rc, calls = _run(
                tmp_path, _args(tmp_path, log_dir=str(log_dir)), logs={}, rcs={}
            )
        assert rc == 1 and calls == []
        assert "another ltvm build check" in capsys.readouterr().err

    def test_specs_that_prepare_makes_one_build_once(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from ltvm_pkg.cli import check

        _lustre_tree(tmp_path)
        args = _args(
            tmp_path,
            targets=["rocky10", "rocky10:6.12-rhel10.0-full"],
            prepare=True,
            json=True,
        )
        built: set[str] = set()

        def resolve(spec, arch, load_saved=None):
            plan = _fake_resolve(set())(spec, arch)
            # before the kernel exists the two specs name different dirs
            plan.kernel = (
                "6.12-rhel10.0-full" if built or spec.kernel else "6.12"
            )
            plan.kernel_ok = "kernel" in built
            return plan

        calls: list[list[str]] = []

        def fake_run(self, slot, argv, log):
            calls.append(argv)
            built.add(argv[1])
            return 0

        with (
            patch.object(bc, "resolve", side_effect=resolve),
            patch("ltvm_pkg.cli.build._preflight_podman", return_value=None),
            patch("ltvm_pkg.release_build.Runner.run", fake_run),
        ):
            rc = check.cmd_build_check(args)
        assert rc == 0
        assert [c[1] for c in calls].count("lustre") == 1
        out = json.loads(capsys.readouterr().out)
        assert [r["status"] for r in out["results"]] == ["pass", "pass"]
