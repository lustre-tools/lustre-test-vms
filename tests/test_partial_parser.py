"""A command loads only its own part of ltvm (parse_argv() in the script)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.ltvm_script import LTVM, load_ltvm

ltvm = load_ltvm()


def _commands(parser: argparse.ArgumentParser) -> dict[str, Any]:
    (sub,) = (
        a for a in parser._actions if isinstance(a, argparse._SubParsersAction)
    )
    return dict(sub.choices)


def test_the_table_names_what_each_function_registers() -> None:
    """A command missing there would only be found by the whole parser, and
    one under the wrong function by none."""
    named = [n for *_, names in ltvm._REGISTER for n in names]
    assert len(named) == len(set(named))
    everything = set(_commands(ltvm.build_parser()))
    assert everything - set(named) <= set(ltvm._VM_ALIASES)
    for *_, names in ltvm._REGISTER:
        assert set(_commands(ltvm.build_parser(set(names)))) >= set(names)


@pytest.mark.parametrize(
    "line",
    [
        "list --json",
        "vm exec co1 --timeout 5 -- ls -l /",
        "vm exec co1 true",
        "vm list --no-update",
        "vm create co1 --vcpus 2 --mem 2048",
        "create co1 --timewarp",
        "start co1",
        "destroy co1 co2",
        "cluster exec co2 oss lctl dl",
        "deploy-lustre co1 /tree --mount",
        "suite run co1 sanity --only 1",
        "host capacity",
        "target list",
    ],
)
def test_it_reads_a_command_line_as_the_whole_one_does(
    line: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv = line.split()
    whole = ltvm.parse_cli(ltvm.build_parser(), argv)
    built = []
    build = ltvm.build_parser
    monkeypatch.setattr(
        ltvm, "build_parser", lambda only=(): built.append(only) or build(only)
    )
    _, args = ltvm.parse_argv(argv)
    assert args == whole
    assert len(built) == 1 and built[0]


@pytest.mark.parametrize(
    "line",
    [
        "",
        "--help",
        "vm",
        "host",
        "cluster",
        "vm exec --help",
        "vm exec",
        "vm nope",
        "nope",
        "create co1 --nope",
        "host nope",
    ],
)
def test_help_and_errors_are_the_whole_parsers(
    line: str, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    def outcome() -> tuple[Any, str, str]:
        try:
            rc = ltvm.main()
        except SystemExit as e:
            rc = e.code
        return rc, *capfd.readouterr()

    monkeypatch.setenv("LTVM_NO_UPDATE", "1")
    monkeypatch.setattr(sys, "argv", ["ltvm", *line.split()])
    got = outcome()
    build = ltvm.build_parser

    def whole(argv: list[str]) -> Any:
        parser = build()
        return parser, ltvm.parse_cli(parser, argv)

    monkeypatch.setattr(ltvm, "parse_argv", whole)
    assert got == outcome()
    assert got[1] or got[2]


def _loaded_by(*argv: str) -> set[str]:
    """The modules of ltvm that are loaded when a command is about to run."""
    code = (
        "import json, runpy, sys\n"
        "sys.argv = sys.argv[1:]\n"
        "try:\n"
        "    runpy.run_path(sys.argv[0], run_name='__main__')\n"
        "except SystemExit:\n"
        "    print('\\n' + json.dumps(list(sys.modules)))\n"
    )
    r = subprocess.run(
        [sys.executable, "-c", code, str(LTVM), *argv],
        env={**os.environ, "LTVM_NO_UPDATE": "1", "LTVM_NO_TELEMETRY": "1"},
        capture_output=True,
        text=True,
    )
    return set(json.loads(r.stdout.splitlines()[-1]))


def test_exec_loads_little() -> None:
    """Every `vm exec` waits for what it imports, before its command starts.
    If this fails, import what is new where it is used."""
    loaded = _loaded_by("vm", "exec", "no-such-vm", "true")
    assert "ltvm_pkg.vm_exec" in loaded
    heavy = {
        "ltvm_pkg.qemu_run",
        "ltvm_pkg.vm_commands",
        "ltvm_pkg.suite_run",
        "ltvm_pkg.target_config",
        "ltvm_pkg.host_setup",
        "urllib.request",
        "ssl",
        "yaml",
        "asyncio",
    }
    assert not loaded & heavy
    assert len({m for m in loaded if m.startswith("ltvm_pkg")}) < 40


def test_every_lazy_name_is_there() -> None:
    from ltvm_pkg import cli

    for name in cli._MODULE_OF:
        assert getattr(cli, name) is not None
    with pytest.raises(AttributeError):
        cli.no_such_name  # noqa: B018


def test_bytecode_is_written_where_the_environment_says_not_to(
    tmp_path: Path,
) -> None:
    """Some programs that run ltvm set the variable for all they start, and
    compiling ltvm takes longer than most of its commands."""
    for name in ("ltvm", "ltvm_pkg"):
        (tmp_path / name).symlink_to(LTVM.parent / name)
    cache = tmp_path / "cache"
    subprocess.run(
        [sys.executable, str(tmp_path / "ltvm"), "--version"],
        env={
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPYCACHEPREFIX": str(cache),
        },
        check=True,
        capture_output=True,
    )
    assert list(cache.rglob("ltvm_pkg/*.pyc"))
