"""The commands that build a Lustre tree in a build container take the same
options and build the same Lustre with them."""

from __future__ import annotations

import argparse
import ast
from collections import defaultdict
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from ltvm_pkg import cli as cli_mod
from ltvm_pkg import target_config
from ltvm_pkg.cli import build as build_mod
from ltvm_pkg.cli import make as make_mod
from ltvm_pkg.lustre_compat import ValidationResult
from ltvm_pkg.target_config import LustreMode
from tests.test_build_commands import _make_tc
from tests.test_module_build import _functions
from tests.test_parser_coverage import _leaf_and_group_parsers, ltvm

COMMANDS = (
    ["build", "all", "rocky9"],
    ["target", "build", "rocky9"],
    ["build", "lustre", "rocky9"],
    ["make-install"],
    ["make-reinstall"],
)
OK = ValidationResult(
    status="ok", mode=None, kernel_version=None, matched_in=None, message=""
)


@pytest.fixture
def build(
    tmp_targets: Path, lustre_tree: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., dict[str, Any] | None]:
    """Runs a command with options; what it gave build_lustre."""
    tc = _make_tc(tmp_targets)
    (tc.kernel_output_dir() / "build-tree").mkdir(parents=True, exist_ok=True)
    made = MagicMock(return_value={"staging": "/s"})
    container = MagicMock()
    for name, value in {
        "TargetConfig": MagicMock(return_value=tc),
        "validate_target": MagicMock(return_value=OK),
        "_do_build_container": container,
        "build_kernel": MagicMock(return_value={}),
        "build_lustre": made,
        "snapshot_lustre": MagicMock(),
        "build_image": MagicMock(return_value={}),
    }.items():
        monkeypatch.setattr(cli_mod, name, value)
    monkeypatch.setattr(target_config, "TargetConfig", lambda *a, **kw: tc)
    for name in ("_preflight_podman", "_preflight_container"):
        monkeypatch.setattr(build_mod, name, lambda *a, **kw: None)
    zfs = (Path("/zfs/src"), Path("/zfs/staging"), "2.3.4")
    monkeypatch.setattr(
        "ltvm_pkg.zfs_build.ensure_zfs", MagicMock(return_value=zfs)
    )
    monkeypatch.setattr(
        "ltvm_pkg.lnd_deps.ensure_kfabric",
        MagicMock(return_value=Path("/kfi")),
    )
    monkeypatch.setattr("ltvm_pkg.dkms_build.problem", lambda *a: None)
    image = MagicMock(target="rocky9", kernel=tc.default_kernel)

    def run(command: list[str], *options: str) -> dict[str, Any] | None:
        made.reset_mock()
        container.reset_mock()
        args = ltvm.build_parser().parse_args(
            [*command, "--lustre-tree", str(lustre_tree), "--json", *options]
        )
        args.target = "rocky9"
        if command[0].startswith("make-"):
            _meta, rc = make_mod._build_lustre_locally(
                args, image, lustre_tree, True
            )
        else:
            rc = args.func(args)
        assert bool(rc) is not made.called
        if rc:
            # A refusal comes before the first thing it would build.
            container.assert_not_called()
            return None
        return dict(made.call_args.kwargs)

    return run


@pytest.mark.parametrize("command", COMMANDS, ids=" ".join)
def test_an_option_reaches_the_build(
    build: Callable[..., dict[str, Any] | None], command: list[str]
) -> None:
    got = build(command)
    assert got is not None
    assert got["enable_server"] and not got["dkms"]
    assert (got["zfs_version"], got["lnd_dirs"], got["jobs"]) == (
        None,
        None,
        None,
    )
    plain = got["extra_configure"]

    got = build(command, "--jobs", "3", "--lnds", "kfi", "--dkms")
    assert got is not None
    assert (got["jobs"], got["dkms"]) == (3, True)
    assert got["lnd_dirs"] == {"kfi": Path("/kfi")}
    # The DKMS packages of a server need ZFS.
    assert got["zfs_version"] == "2.3.4"

    got = build(command, "--configure=--enable-x '--y=a b'")
    assert got is not None
    assert got["extra_configure"] == [*plain, "--enable-x", "--y=a b"]

    got = build(command, "--disable-server")
    assert got is not None and not got["enable_server"]


@pytest.mark.parametrize("command", COMMANDS, ids=" ".join)
@pytest.mark.parametrize(
    "options,why",
    [
        (["--zfs", "--disable-server"], "client-only"),
        (["--configure=--x='"], "--configure: No closing quotation"),
    ],
)
def test_options_that_cannot_work_are_refused_first(
    build: Callable[..., dict[str, Any] | None],
    command: list[str],
    options: list[str],
    why: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert build(command, *options) is None
    assert why in capsys.readouterr().err


@pytest.mark.parametrize("command", COMMANDS, ids=" ".join)
def test_the_gate_checks_the_lustre_that_is_built(
    build: Callable[..., dict[str, Any] | None], command: list[str]
) -> None:
    gate: MagicMock = cli_mod.validate_target  # type: ignore[assignment]
    build(command)
    assert gate.call_args.kwargs.get("mode") is None
    build(command, "--disable-server")
    assert gate.call_args.kwargs["mode"] == LustreMode.CLIENT


# Why an option is not on every command of COMMANDS.
NOT_EVERYWHERE = {
    "skip_lustre": "build all without its Lustre",
    "compile_only": "the others need the installed Lustre",
    "rebuild": "--force of make-install",
    "yes": "build all asks before it builds the whole target",
    "no_unload": "make-reinstall removes the old Lustre first",
    "mofed_version": "make-install builds for the machine it runs on",
    "_target_flag": "make-install has --target alone",
}


def _parsers() -> dict[str, argparse.ArgumentParser]:
    return dict(_leaf_and_group_parsers(ltvm.build_parser()))


def test_the_commands_take_the_same_options() -> None:
    parsers = _parsers()
    taken: list[set[str]] = [
        {
            a.dest
            for a in parsers[
                " ".join(["ltvm", *(w for w in command if w != "rocky9")])
            ]._actions
        }
        for command in COMMANDS
    ]
    differ = set[str].union(*taken) - set[str].intersection(*taken)
    assert differ == set(NOT_EVERYWHERE), (
        "give the option to shared_args' lustre parser, or a reason here"
    )


# Arguments a handler reads although this command does not declare them: it
# gets a default, and some other command that runs the same code has it.
# (function, argument): the commands.
READ_UNDECLARED = {
    ("_gate_lustre", "compile_only"): "only build lustre has it",
    ("_build_lustre_as_asked", "compile_only"): "only build lustre has it",
    ("_confirm_removal", "kernel"): "target clean removes every kernel",
    ("_confirm_removal", "variant"): "target clean removes every variant",
    ("_confirm_removal", "yes"): "target clean does not take --yes",
    ("_load_target_args", "variant"): "the base variant",
    ("_load_target_args", "mofed_version"): "needs a variant",
    ("of", "timeout"): "a mount's; a deploy has --mount-timeout",
    ("of", "no_format"): "a mount's; a deploy formats",
    ("of", "server_only"): "deploy_options.VM_WHITEOUTS says why",
    ("cmd_telemetry", "quiet"): "only telemetry send has it",
}


def _args_used(fn: ast.FunctionDef) -> tuple[set[str], set[str], set[str]]:
    """What *fn* reads from ``args``, what it sets, whom it gives it."""
    reads: set[str] = set()
    sets: set[str] = set()
    calls: set[str] = set()
    for node in ast.walk(fn):
        if (
            isinstance(node, ast.Attribute)
            and ast.unparse(node.value) == "args"
        ):
            (reads if isinstance(node.ctx, ast.Load) else sets).add(node.attr)
        if not isinstance(node, ast.Call):
            continue
        words = [ast.unparse(a) for a in node.args]
        if "args" not in words:
            continue
        name = ast.unparse(node.func)
        if name == "getattr" and isinstance(node.args[1], ast.Constant):
            reads.add(str(node.args[1].value))
        elif name.startswith("_cli_attr("):
            calls.add(name[len("_cli_attr('") : -len("')")])
        else:
            calls.add(name.rsplit(".", 1)[-1])
    return reads, sets, calls


def _read_by(handler: Any, functions: dict[str, Any]) -> Iterator[Any]:
    """(function, argument) of all that a command's handler reads."""
    by_name = defaultdict(list)
    for full in functions:
        by_name[full.rsplit(".", 1)[1]].append(full)
    module = handler.__module__.removeprefix("ltvm_pkg.")
    todo, seen, found, sets = [f"{module}.{handler.__name__}"], set(), [], set()
    while todo:
        full = todo.pop()
        if full in seen or full not in functions:
            continue
        seen.add(full)
        reads, sets_here, calls = _args_used(functions[full])
        sets |= sets_here
        module, name = full.rsplit(".", 1)
        found += [(name, r) for r in reads]
        for called in calls:
            here = f"{module}.{called}"
            # Two functions of one name elsewhere: not followed.
            one = [here] if here in functions else by_name[called]
            todo += one if len(one) == 1 else []
    return ((n, r) for n, r in found if r not in sets)


def test_a_handler_reads_only_what_its_parser_declares() -> None:
    """`build all` read args.jobs, and had no --jobs."""
    functions = dict(_functions())
    undeclared: dict[Any, list[str]] = defaultdict(list)
    for path, parser in _parsers().items():
        handler = parser.get_default("func")
        if not getattr(handler, "__module__", "").startswith("ltvm_pkg"):
            continue
        declared = {a.dest for a in parser._actions} | set(parser._defaults)
        for name, argument in _read_by(handler, functions):
            if argument not in declared:
                undeclared[name, argument].append(path)
    unknown = {k: v for k, v in undeclared.items() if k not in READ_UNDECLARED}
    assert unknown == {}
    assert set(READ_UNDECLARED) <= set(undeclared)
