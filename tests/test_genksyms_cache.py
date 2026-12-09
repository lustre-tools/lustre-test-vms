"""The genksyms cache: when ltvm mounts it, and what the wrapper does."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from ltvm_pkg.lustre_build import genksyms_cache_mounts
from ltvm_pkg.target_config import TARGETS_DIR

WRAPPER = TARGETS_DIR / "common" / "genksyms-cache.sh"


def _tree(tmp_path: Path) -> Path:
    tree = tmp_path / "build-tree"
    real = tree / "scripts" / "genksyms" / "genksyms"
    real.parent.mkdir(parents=True)
    real.write_text("")
    return tree


class TestMounts:
    def test_native_bind_mount(self, tmp_path: Path) -> None:
        tree = _tree(tmp_path)
        mounts = genksyms_cache_mounts(tree, str(tree), None)
        assert mounts == [
            "-v",
            f"{tree}/scripts/genksyms/genksyms:/ltvm-genksyms.real:ro",
            "-v",
            f"{WRAPPER}:/kernel/scripts/genksyms/genksyms:ro",
        ]

    def test_off_for_cross_builds(self, tmp_path: Path) -> None:
        tree = _tree(tmp_path)
        assert genksyms_cache_mounts(tree, str(tree), tmp_path / "tools") == []

    def test_off_for_a_volume(self, tmp_path: Path) -> None:
        tree = _tree(tmp_path)
        assert genksyms_cache_mounts(tree, "ltvm-kernel-abc", None) == []

    def test_off_without_genksyms(self, tmp_path: Path) -> None:
        assert genksyms_cache_mounts(tmp_path, str(tmp_path), None) == []

    def test_off_by_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tree = _tree(tmp_path)
        monkeypatch.setenv("LTVM_GENKSYMS_CACHE", "0")
        assert genksyms_cache_mounts(tree, str(tree), None) == []


class TestWrapper:
    @pytest.fixture
    def env(self, tmp_path: Path) -> dict[str, str]:
        # A stand-in genksyms: counts its calls, warns, and prints a
        # line derived from its input; "fail" in the input fails it.
        real = tmp_path / "genksyms"
        real.write_text(
            "#!/bin/bash\n"
            f"echo x >> {tmp_path}/calls\n"
            "in=$(cat); [[ $in == *fail* ]] && exit 1\n"
            'echo "warned $*" >&2\n'
            'echo "#SYMVER $(echo "$in" | sha1sum | cut -c1-8) $*"\n'
        )
        real.chmod(0o755)
        return {
            **os.environ,
            "LTVM_GENKSYMS_REAL": str(real),
            "LTVM_GENKSYMS_DIR": str(tmp_path / "cache"),
        }

    def _run(
        self, env: dict[str, str], stdin: str, *args: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(WRAPPER), *args],
            input=stdin,
            capture_output=True,
            text=True,
            env=env,
        )

    def _calls(self, env: dict[str, str]) -> int:
        calls = Path(env["LTVM_GENKSYMS_DIR"]).parent / "calls"
        return len(calls.read_text().splitlines()) if calls.exists() else 0

    def test_same_input_is_served_from_the_cache(
        self, env: dict[str, str]
    ) -> None:
        first = self._run(env, "int a;\n", "-r", "/dev/null")
        second = self._run(env, "int a;\n", "-r", "/dev/null")
        assert first.returncode == second.returncode == 0
        assert first.stdout == second.stdout
        assert second.stderr == first.stderr == "warned -r /dev/null\n"
        assert self._calls(env) == 1

    def test_input_and_arguments_are_in_the_key(
        self, env: dict[str, str]
    ) -> None:
        self._run(env, "int a;\n", "-r", "/dev/null")
        self._run(env, "int b;\n", "-r", "/dev/null")
        self._run(env, "int a;\n", "-p", "-r", "/dev/null")
        assert self._calls(env) == 3

    def test_the_reference_file_is_in_the_key(
        self, env: dict[str, str], tmp_path: Path
    ) -> None:
        ref = tmp_path / "a.symref"
        ref.write_text("one\n")
        self._run(env, "int a;\n", "-r", str(ref))
        ref.write_text("two\n")
        self._run(env, "int a;\n", "-r", str(ref))
        assert self._calls(env) == 2

    def test_symtypes_calls_are_not_cached(
        self, env: dict[str, str], tmp_path: Path
    ) -> None:
        for _ in range(2):
            self._run(env, "int a;\n", "-T", str(tmp_path / "a.symtypes"))
        assert self._calls(env) == 2

    def test_a_failure_is_not_cached(self, env: dict[str, str]) -> None:
        assert self._run(env, "fail\n").returncode == 1
        assert self._run(env, "fail\n").returncode == 1
        assert self._calls(env) == 2
