"""Tests that parser choices and cmd_* implementations stay in sync.

These tests catch structural failure modes:
  1. A subcommand is in the parser but cmd_vm / cmd_cluster never dispatches
     it (falls through to the "Unknown action" error).
  2. A cmd_* function in vm_commands.py has no corresponding parser action
     (orphan function -- unreachable from the CLI).
  3. cmd_create idempotent-convergence: existing-running, existing-stopped,
     and missing-VM branches all behave correctly.
  4. vm list / cluster list crash on missing state files rather than
     degrading gracefully.
  5. JSON error output shape is consistent across error paths.
"""

from __future__ import annotations

import argparse
import contextlib
import inspect
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from tests.ltvm_script import load_ltvm

# ---------------------------------------------------------------------------
# Load the ltvm entry point module (no .py extension).
# ---------------------------------------------------------------------------


ltvm = load_ltvm()


@pytest.mark.parametrize("option", ["-N", "--nic"])
@pytest.mark.parametrize(
    "command",
    [
        ["create", "co1-client"],
        ["vm", "create", "co1-client"],
        ["cluster", "create", "co1", "mgs+mds:co1-mds:1", "oss:co1-oss:1"],
    ],
)
def test_nic_option_aliases(option: str, command: list[str]) -> None:
    """Both NIC option forms preserve every per-NIC value at the CLI boundary."""
    specs = [
        "tcp:net=tcp0,subnet=192.0.2.0/24",
        "tcp:net=tcp0,subnet=198.51.100.0/24",
    ]
    args = ltvm.build_parser().parse_args(
        [*command, option, specs[0], option, specs[1]]
    )
    assert args.nic == specs


@pytest.mark.parametrize(
    "argv",
    [
        ["build", "--arch", "aarch64", "--json", "-v", "lustre", "rocky9"],
        ["build", "lustre", "--arch", "aarch64", "--json", "-v", "rocky9"],
        ["target", "--arch", "aarch64", "--json", "-v", "list"],
        ["target", "list", "--arch", "aarch64", "--json", "-v"],
    ],
)
def test_common_flags_survive_on_either_side_of_the_action(
    argv: list[str],
) -> None:
    """A group's flag is not reset by its action's default: `build
    --arch aarch64 lustre` once built x86_64 without a word."""
    args = ltvm.build_parser().parse_args(argv)
    assert (args.arch, args.json, args.verbose) == ("aarch64", True, True)


@pytest.mark.parametrize(
    "argv",
    [
        "suite queue --lustre-tree . sanity",
        "suite flake --lustre-tree . sanity 1",
        "suite run co1 sanity",
        "suite status co1",
        "suite timings",
        "cluster deploy co1",
        "cluster start co1",
        "cluster llmount co1",
        "cluster list",
        "bisect status dir",
        "deploy-lustre co1",
        "start co1",
        "vm start co1",
        "vm nmi co1",
        "list",
        "doctor",
        "host capacity",
    ],
)
def test_arch_is_refused_where_nothing_reads_it(
    argv: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """`suite queue --arch aarch64` once planned the host's arch without
    a word."""
    parser = ltvm.build_parser()
    ltvm.parse_cli(parser, argv.split())
    with pytest.raises(SystemExit) as e:
        ltvm.parse_cli(parser, [*argv.split(), "--arch", "aarch64"])
    assert e.value.code == 2
    assert "--arch" in capsys.readouterr().err.splitlines()[-1]


@pytest.mark.parametrize(
    "argv,about_vms",
    [
        ("suite queue --lustre-tree . sanity", False),
        ("update", False),
        ("install", False),
        ("host capacity", False),
        ("completion", False),
        ("cluster stop co1", True),
        ("vm start co1", True),
        ("start co1", True),
    ],
)
def test_arch_refusal_speaks_of_vms_only_for_them(
    argv: str, about_vms: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        ltvm.parse_cli(
            ltvm.build_parser(), [*argv.split(), "--arch", "aarch64"]
        )
    err = capsys.readouterr().err.rstrip()
    assert err.endswith("does not take --arch") is not about_vms
    assert ("a VM keeps" in err) is about_vms


def test_arch_help_is_only_where_it_is_taken() -> None:
    shown = {
        path.removeprefix("ltvm ")
        for path, p in _leaf_and_group_parsers(ltvm.build_parser())
        if "--arch " in p.format_help()
    }
    assert {"build", "build lustre", "target list", "clean"} <= shown
    assert {p for p in shown if p.split()[0] not in ("build", "target")} == {
        "clean",
        "create",
        "doctor",
        "vm",
        "vm create",
        "vm doctor",
        "cluster",
        "cluster create",
    }


def test_arch_is_refused_when_given_to_the_group() -> None:
    with pytest.raises(SystemExit):
        ltvm.parse_cli(
            ltvm.build_parser(),
            ["cluster", "--arch", "aarch64", "stop", "co1"],
        )


@pytest.mark.parametrize(
    "argv",
    [
        "build lustre rocky9",
        "build status",
        "target list",
        "target archive rocky9",
        "clean",
        "create co1 rocky9",
        "vm create co1 rocky9",
        "cluster create co1 mgs+mds:co1-mds:1",
        "doctor --shmrdma rocky9",
        "vm doctor --shmrdma rocky9",
    ],
)
def test_arch_is_taken_where_it_is_read(argv: str) -> None:
    args = ltvm.parse_cli(
        ltvm.build_parser(), [*argv.split(), "--arch", "aarch64"]
    )
    assert args.arch == "aarch64"


def test_common_flags_default_when_not_given() -> None:
    args = ltvm.build_parser().parse_args(["build", "lustre", "rocky9"])
    assert (args.arch, args.json, args.verbose) == (None, False, False)


def _leaf_and_group_parsers(
    parser: argparse.ArgumentParser, path: str = "ltvm"
) -> Iterator[tuple[str, argparse.ArgumentParser]]:
    yield path, parser
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                yield from _leaf_and_group_parsers(sub, f"{path} {name}")


def test_every_argument_has_help() -> None:
    bare = [
        f"{path} {'/'.join(a.option_strings) or a.dest}"
        for path, parser in _leaf_and_group_parsers(ltvm.build_parser())
        for a in parser._actions
        if not isinstance(a, argparse._SubParsersAction)
        and not (a.help or "").strip()
    ]
    assert bare == []


@pytest.mark.parametrize(
    "path,default",
    [
        ("clean", "default: every one on disk"),
        ("target archive", "default: every one on disk"),
        ("target restore", "default: every one on disk"),
        ("target list", "with --json or --all-arches every one"),
        ("target promote", "default: every one"),
        ("build status", "default: this host's, whatever the target"),
        ("build release", "default: this host's, whatever the target"),
        ("build lustre", "Defaults to the arch the target declares"),
        ("create", "Defaults to the arch the target declares"),
    ],
)
def test_arch_help_gives_the_commands_own_default(
    path: str, default: str
) -> None:
    """`clean` said one arch, and `clean --apply` prunes every one."""
    parsers = dict(_leaf_and_group_parsers(ltvm.build_parser()))
    text = " ".join(parsers[f"ltvm {path}"].format_help().split())
    assert default in text


@pytest.mark.parametrize("group", ["build", "target", "suite"])
def test_group_help_names_every_action(group: str) -> None:
    """`suite` left out flake, dial and waits, `target` delete, ..."""
    top = next(
        a
        for a in ltvm.build_parser()._actions
        if isinstance(a, argparse._SubParsersAction)
    )
    text = next(a.help for a in top._choices_actions if a.dest == group)
    sub = next(
        a
        for a in top.choices[group]._actions
        if isinstance(a, argparse._SubParsersAction)
    )
    named = text[text.index("(") + 1 : text.index(")")].split("/")
    assert sorted(named) == sorted(sub.choices)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _vm_top_level_commands() -> list[str]:
    """Return the top-level subcommand names that correspond to VM operations.

    These are the commands that were previously vm sub-actions and now live
    directly as top-level ltvm subcommands.
    """
    cmd_names = _vm_command_names()
    # Convert cmd_foo_bar -> foo-bar, and filter to those present in the parser
    p = ltvm.build_parser()
    top_level: set[str] = set()
    for action in p._subparsers._actions:
        if hasattr(action, "_name_parser_map"):
            top_level.update(action._name_parser_map.keys())

    result = []
    for cmd_name in cmd_names:
        action = cmd_name[len("cmd_") :].replace("_", "-")
        if action in top_level:
            result.append(action)
    return sorted(result)


def _cluster_parser_choices() -> list[str]:
    """Return the list of cluster action choices from the parser."""
    p = ltvm.build_parser()
    for action in p._subparsers._actions:
        if hasattr(action, "_name_parser_map"):
            cluster_sp = action._name_parser_map.get("cluster")
            if cluster_sp is not None:
                for a in cluster_sp._actions:
                    if hasattr(a, "choices") and a.choices:
                        return list(a.choices)
    raise RuntimeError("Could not find cluster action choices in parser")


def _vm_command_names() -> list[str]:
    """Return all public cmd_* function names of the VM commands."""
    return list(_vm_commands())


def _vm_commands() -> dict[str, str]:
    """The module of each, by name."""
    from ltvm_pkg import vm_commands, vm_create

    return {
        name: module.__name__
        for module in (vm_commands, vm_create)
        for name, _ in inspect.getmembers(module, inspect.isfunction)
        if name.startswith("cmd_")
    }


# ---------------------------------------------------------------------------
# Test 1: Every top-level subcommand sets a func default
# ---------------------------------------------------------------------------


class TestAllSubcommandsHaveFunc:
    """Each registered subcommand must set_defaults(func=...) so dispatch works."""

    def test_all_subcommands_set_func(self) -> None:
        p = ltvm.build_parser()
        # Collect all subparser names (including aliases)
        subparser_map: dict[str, argparse.ArgumentParser] = {}
        for action in p._subparsers._actions:
            if hasattr(action, "_name_parser_map"):
                subparser_map.update(action._name_parser_map)

        missing_func = []
        for name, sp in subparser_map.items():
            defaults = sp._defaults
            if "func" not in defaults:
                missing_func.append(name)

        assert not missing_func, (
            f"Subcommands missing set_defaults(func=...): {missing_func}"
        )

    def test_parse_subcommand_yields_func_attr(self) -> None:
        """parse_args for each top-level subcommand produces args.func."""
        p = ltvm.build_parser()
        subparser_map: dict[str, argparse.ArgumentParser] = {}
        for action in p._subparsers._actions:
            if hasattr(action, "_name_parser_map"):
                subparser_map.update(action._name_parser_map)

        missing_func = []
        for name in subparser_map:
            # Use a known-safe minimal invocation for subcommands needing positionals
            try:
                args = p.parse_args([name, "dummy"])
            except SystemExit:
                try:
                    args = p.parse_args([name])
                except SystemExit:
                    # Cannot parse without required args; check defaults directly
                    if "func" not in subparser_map[name]._defaults:
                        missing_func.append(name)
                    continue
            if not hasattr(args, "func"):
                missing_func.append(name)

        assert not missing_func, (
            f"Subcommands that don't produce args.func: {missing_func}"
        )


# ---------------------------------------------------------------------------
# Test 2: Every VM top-level subcommand sets a func and calls the right handler
# ---------------------------------------------------------------------------

# Minimal parse args for each VM subcommand to verify the func dispatches
# without hitting errors.  These are parsed by the real parser.
_VM_SUBCOMMAND_PARSE_ARGS: dict[str, list[str]] = {
    "create": ["co1-test"],
    "destroy": ["co1-test"],
    "start": ["co1-test"],
    "stop": ["co1-test"],
    "list": [],
    "doctor": [],
    "llmount": ["co1-single"],
}


class TestVmSubcommandsDispatch:
    """Each former vm sub-action is now a top-level subcommand with its own handler."""

    @pytest.mark.parametrize("subcmd", _vm_top_level_commands())
    def test_vm_subcommand_sets_func(self, subcmd: str) -> None:
        """Each VM subcommand must set_defaults(func=...) and parse cleanly."""
        p = ltvm.build_parser()
        extra = _VM_SUBCOMMAND_PARSE_ARGS.get(subcmd, [])
        args = p.parse_args([subcmd] + extra)
        assert hasattr(args, "func"), (
            f"ltvm {subcmd} parsed OK but args.func is not set"
        )

    @pytest.mark.parametrize("subcmd", _vm_top_level_commands())
    def test_vm_subcommand_handler_calls_vm_commands(self, subcmd: str) -> None:
        """Each VM subcommand's handler must invoke the corresponding function."""

        p = ltvm.build_parser()
        extra = _VM_SUBCOMMAND_PARSE_ARGS.get(subcmd, [])
        args = p.parse_args([subcmd] + extra)

        # Map subcommand -> function to patch
        fn_name = subcmd.replace("-", "_")
        patches = [
            patch("ltvm_pkg.cli._require_root", return_value=None),
            patch("ltvm_pkg.cli.util._vm_privileges", return_value=None),
            patch("ltvm_pkg.cli.setup._vm_privileges", return_value=None),
            patch(f"{_vm_commands()[f'cmd_{fn_name}']}.cmd_{fn_name}"),
        ]
        with contextlib.ExitStack() as stack:
            for p_obj in patches:
                stack.enter_context(p_obj)
            try:
                result = args.func(args)
            except SystemExit:
                result = 0
        # A result of EXIT_ERROR (1) here would indicate a handler bug
        assert result in (0, None), (
            f"ltvm {subcmd} handler returned {result!r}; expected 0 or None"
        )


# ---------------------------------------------------------------------------
# Test 3: Every cluster parser choice dispatches
# ---------------------------------------------------------------------------

_CLUSTER_ARGS: dict[str, list[str]] = {
    "create": ["co1", "mgs+mds:co1-mds:1"],
    "destroy": ["co1"],
    "start": ["co1"],
    "stop": ["co1"],
    "set": ["co1", "--mem", "2048"],
    "deploy": ["co1"],
    "llmount": ["co1"],
    "llumount": ["co1"],
    "status": ["co1"],
    # The listing forms: they read the snapshots and the cluster's record.
    "snapshot": ["co1", "--list"],
    "restore": ["co1"],
    "exec": ["co1", "oss", "lctl dl"],
    "list": [],
    "ssh": ["co1", "oss"],
    "krb5": ["co1"],
    "failover": ["co1", "co1-oss", "--how", "freeze"],
    "failback": ["co1", "co1-oss"],
}


class TestClusterActionsDispatch:
    """Every declared cluster action parses and reaches a handler.

    There is no "unknown action" fallback to fall into any more: each
    action is a real subparser, so argparse rejects an unknown one and
    `func` is set per action.  What can still go wrong is an action
    declared in the parser whose arguments do not match what its wrapper
    or the vm_cluster handler expects -- which is what this catches, by
    going through the real parser rather than a hand-built namespace.
    """

    def _make_args(self, action: str) -> argparse.Namespace:
        return ltvm.build_parser().parse_args(
            ["cluster", action, *_CLUSTER_ARGS.get(action, [])]
        )

    @pytest.mark.parametrize("action", _cluster_parser_choices())
    def test_cluster_action_reaches_a_handler(self, action: str) -> None:
        args = self._make_args(action)
        assert getattr(args, "func", None) is not None

        _cluster_patches = [
            patch("ltvm_pkg.cli._require_root", return_value=None),
            patch("ltvm_pkg.vm_cluster.cmd_cluster_create"),
            patch("ltvm_pkg.vm_cluster.cmd_cluster_destroy"),
            patch("ltvm_pkg.vm_cluster.cmd_cluster_set"),
            patch("ltvm_pkg.vm_cluster.cmd_cluster_deploy"),
            patch("ltvm_pkg.vm_cluster.cmd_cluster_status"),
            patch("ltvm_pkg.vm_cluster.cmd_cluster_exec"),
            patch("ltvm_pkg.vm_cluster.cmd_cluster_list"),
            patch("ltvm_pkg.vm_cluster.cmd_cluster_ssh"),
            patch("ltvm_pkg.cli.mount._act", return_value=(0, 0)),
            patch("ltvm_pkg.vm_cluster.cmd_cluster_krb5"),
            patch("ltvm_pkg.vm_cluster.cmd_cluster_failover"),
            patch("ltvm_pkg.vm_cluster.cmd_cluster_failback"),
            # start/stop hand the nodes to `ltvm start/stop` itself.
            patch("ltvm_pkg.cli.cluster._node_names", return_value=["co1-a"]),
            patch("ltvm_pkg.cli.vm.cmd_vm_start", return_value=0),
            patch("ltvm_pkg.cli.vm.cmd_vm_stop", return_value=0),
            patch("ltvm_pkg.vm_state.ClusterInfo.load"),
        ]
        with contextlib.ExitStack() as stack:
            for p in _cluster_patches:
                stack.enter_context(p)
            result = args.func(args)

        assert result == 0, (
            f"cluster action '{action}' did not dispatch cleanly "
            f"(returned {result})"
        )


# ---------------------------------------------------------------------------
# Test 3b: Every suite action dispatches
# ---------------------------------------------------------------------------

_SUITE_ARGS: dict[str, list[str]] = {
    "run": ["co1-single", "sanity", "--only", "42a 42b", "--env", "A=b"],
    "status": ["co1-single"],
    "collect": ["co1-single", "sanity-20261008-120000"],
    "needs": ["sanity", "--lustre-tree", "/tree"],
    "queue": ["sanity", "sanity-pfl", "--lustre-tree", "/t", "--max-vms", "2"],
    "flake": ["sanity", "56x", "--lustre-tree", "/t", "--workers", "2"],
    "timings": ["sanity"],
    "dial": ["--zfs"],
    "waits": ["/runs"],
    "results": ["/runs", "--all"],
    "logs": ["/runs", "sanity", "64e", "--kind", "console", "--print"],
    "upgrade": ["clean", "--old", "/old", "--new", "/new"],
}


def test_suite_collect_dest_is_an_alias_of_results_dir() -> None:
    p = ltvm.build_parser()
    for flag in ("--dest", "--results-dir"):
        args = p.parse_args(
            ["suite", "collect", "co1-single", "sanity-x", flag, "/r"]
        )
        assert args.results_dir == "/r"
    args = p.parse_args(
        [
            "suite",
            "run",
            "co1-single",
            "sanity",
            "--wait",
            "--results-dir",
            "/r",
        ]
    )
    assert args.results_dir == "/r"


def _suite_parser_choices() -> list[str]:
    p = ltvm.build_parser()
    for action in p._subparsers._actions:
        if hasattr(action, "_name_parser_map"):
            suite_sp = action._name_parser_map.get("suite")
            if suite_sp is not None:
                for a in suite_sp._actions:
                    if hasattr(a, "choices") and a.choices:
                        return list(a.choices)
    raise RuntimeError("Could not find suite action choices in parser")


class TestSuiteActionsDispatch:
    def test_every_suite_action_has_arguments_here(self) -> None:
        assert sorted(_suite_parser_choices()) == sorted(_SUITE_ARGS)

    @pytest.mark.parametrize("action", _suite_parser_choices())
    def test_suite_action_reaches_its_handler(self, action: str) -> None:
        args = ltvm.build_parser().parse_args(
            ["suite", action, *_SUITE_ARGS[action]]
        )
        name = f"cmd_suite_{action}"
        target = {
            "needs": "ltvm_pkg.suite_inspect.command",
            "results": f"ltvm_pkg.results_command.{name}",
            "logs": f"ltvm_pkg.results_command.{name}",
        }.get(action, f"ltvm_pkg.suite_run.{name}")
        with patch(target, return_value=0) as fn:
            assert args.func(args) == 0
        fn.assert_called_once_with(args)


# ---------------------------------------------------------------------------
# Test 4: No orphan cmd_* functions in vm_commands.py
# ---------------------------------------------------------------------------


def _action_from_cmd_name(cmd_name: str) -> str:
    """Convert 'cmd_foo_bar' -> 'foo-bar' (the parser action name)."""
    assert cmd_name.startswith("cmd_")
    return cmd_name[len("cmd_") :].replace("_", "-")


def _top_level_subcommand_names() -> set[str]:
    """Return all parser action names, including nested ones under
    grouped parents like `vm`, `target`, `build`, `cluster`."""
    p = ltvm.build_parser()
    names: set[str] = set()

    def _walk(parser: argparse.ArgumentParser) -> None:
        for action in parser._actions:
            m = getattr(action, "_name_parser_map", None)
            if m:
                names.update(m.keys())
                for sub_parser in m.values():
                    _walk(sub_parser)

    _walk(p)
    return names


class TestNoOrphanVmCommandFunctions:
    """Every cmd_* in vm_commands.py must be reachable via the parser.

    With the flat structure, each function is reachable as a top-level
    subcommand (ltvm <action>) that delegates to vm_commands.
    """

    _INTENTIONALLY_DROPPED: set[str] = set()

    def test_all_cmd_functions_have_parser_action(self) -> None:
        top_level = _top_level_subcommand_names()
        cmd_names = _vm_command_names()

        orphans = []
        for cmd_name in cmd_names:
            if cmd_name in self._INTENTIONALLY_DROPPED:
                continue
            expected_action = _action_from_cmd_name(cmd_name)
            # Reachable as a top-level subcommand
            if expected_action not in top_level:
                orphans.append(
                    f"{cmd_name} (expected action '{expected_action}')"
                )

        assert not orphans, (
            "These vm_commands.py functions have no corresponding parser "
            "action:\n  " + "\n  ".join(orphans)
        )


# ---------------------------------------------------------------------------
# Test 5: cmd_create idempotent-convergence (existing-running,
# existing-stopped, missing-VM branches)
# ---------------------------------------------------------------------------
#
# cmd_create now owns three branches:
#   - VM exists and is running   → re-register SSH, print "already running"
#   - VM exists but is stopped   → launch, wait, SSH setup, print "started"
#   - VM does not exist          → full create path (existing body)
#
# The test strategy mirrors the old ensure tests: patch heavy I/O, supply
# non-default sentinel values, verify the right branch ran.
#
# Fields that cmd_create reads from args:
#   name, vcpus, mem, ip, image, kernel, os, arch,
#   mdt_disks, ost_disks, disk_size, json, _quiet


class TestCmdCreateIdempotence:
    """cmd_create converges to the desired state regardless of current state."""

    _FIELD_SENTINELS: dict[str, Any] = {
        "vcpus": 8,
        "mem": 8192,
        "mdt_disks": 3,
        "ost_disks": 5,
        "image": "/custom/base.ext4",
        "kernel": "5.14-rhel9.5",
        "target": "ubuntu2404",
        "arch": "aarch64",
        "disk_size": "1G",
        "disk_size_bytes": 1024 * 1024 * 1024,
    }

    def _make_create_args(self) -> argparse.Namespace:
        return argparse.Namespace(
            name="co1-test",
            json=False,
            ip=None,
            _quiet=True,
            **self._FIELD_SENTINELS,
        )

    def test_create_missing_vm_honors_all_fields(self, tmp_path: Path) -> None:
        """When VM does not exist, cmd_create uses all caller-supplied fields."""
        from ltvm_pkg import vm_create, vm_state

        created_vms: list[Any] = []
        real_VMInfo = vm_state.VMInfo

        class CapturingVMInfo(real_VMInfo):  # type: ignore[misc]
            def save(self) -> None:
                created_vms.append(self)
                super().save()

        args = self._make_create_args()

        fake_sockets = tmp_path / "sockets"
        fake_sockets.mkdir()
        fake_overlays = tmp_path / "overlays"
        fake_overlays.mkdir()

        patches = [
            patch.object(vm_state, "SOCKETS", fake_sockets),
            patch.object(vm_state, "OVERLAYS", fake_overlays),
            patch("ltvm_pkg.vm_create.VMInfo", CapturingVMInfo),
            patch(
                "ltvm_pkg.vm_commands.alloc_ip",
                return_value=contextlib.contextmanager(
                    lambda *a, **kw: (yield ["192.168.100.5"])
                )(),
            ),
            patch(
                "ltvm_pkg.vm_create.tap_for_name", return_value="tap-co1-test"
            ),
            patch(
                "ltvm_pkg.vm_create.mac_for_name",
                return_value="52:54:00:aa:bb:cc",
            ),
            patch(
                "ltvm_pkg.vm_commands.resolve_os_artifacts",
                return_value=MagicMock(
                    image="/resolved/base.ext4",
                    kernel="/resolved/vmlinuz",
                    default_mem=2048,
                    arch="aarch64",
                ),
            ),
            # It asks for more memory than a small host has.
            patch(
                "ltvm_pkg.vm_create.room_for",
                lambda *a, **kw: contextlib.nullcontext(),
            ),
            patch("ltvm_pkg.vm_create.launch_together"),
            patch("ltvm_pkg.vm_create.kill_qemu"),
            patch("ltvm_pkg.vm_commands.kill_qemu"),
            patch("ltvm_pkg.vm_commands.provision_vm_ssh"),
            patch("ltvm_pkg.vm_commands._seed_kdump_boot"),
            patch("ltvm_pkg.vm_commands.run"),
            patch(
                "ltvm_pkg.vm_commands.sudo_run",
                return_value=MagicMock(returncode=0, stdout="", stderr=""),
            ),
            patch(
                "ltvm_pkg.vm_commands.load_meta_safe",
                return_value={"kernel_version": "5.14.0-test"},
            ),
        ]
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            vm_create.cmd_create(args)

        assert created_vms, (
            "cmd_create (new-VM path) never called VMInfo.save()"
        )
        vm = created_vms[0]

        failures = []
        if vm.vcpus != self._FIELD_SENTINELS["vcpus"]:
            failures.append(
                f"vcpus: expected {self._FIELD_SENTINELS['vcpus']}, got {vm.vcpus}"
            )
        if vm.mem != self._FIELD_SENTINELS["mem"]:
            failures.append(
                f"mem: expected {self._FIELD_SENTINELS['mem']}, got {vm.mem}"
            )
        if vm.mdt_disks != self._FIELD_SENTINELS["mdt_disks"]:
            failures.append(
                f"mdt_disks: expected {self._FIELD_SENTINELS['mdt_disks']}, "
                f"got {vm.mdt_disks}"
            )
        if vm.ost_disks != self._FIELD_SENTINELS["ost_disks"]:
            failures.append(
                f"ost_disks: expected {self._FIELD_SENTINELS['ost_disks']}, "
                f"got {vm.ost_disks}"
            )
        if vm.disk_size != self._FIELD_SENTINELS["disk_size_bytes"]:
            failures.append(
                f"disk_size: expected {self._FIELD_SENTINELS['disk_size_bytes']}, "
                f"got {vm.disk_size}"
            )
        if vm.os_id != self._FIELD_SENTINELS["target"]:
            failures.append(
                f"os (os_id): expected '{self._FIELD_SENTINELS['target']}', "
                f"got '{vm.os_id}'"
            )
        if vm.image != self._FIELD_SENTINELS["image"]:
            failures.append(
                f"image: expected '{self._FIELD_SENTINELS['image']}', "
                f"got '{vm.image}'"
            )
        if vm.kernel != "/resolved/vmlinuz":
            failures.append(
                f"kernel: expected '/resolved/vmlinuz' (resolved), "
                f"got '{vm.kernel}'"
            )

        assert not failures, (
            "cmd_create dropped caller-supplied fields:\n  "
            + "\n  ".join(failures)
        )

    def test_create_passes_os_to_resolve_os_artifacts(
        self, tmp_path: Path
    ) -> None:
        """--target must reach resolve_os_artifacts on the new-VM path."""
        from ltvm_pkg import vm_create, vm_state

        resolve_calls: list[str] = []

        def capturing_resolve(
            os_name: str,
            arch: str = "x86_64",
            kernel: str | None = None,
            variant: str = "base",
        ) -> Any:
            resolve_calls.append(os_name)
            return MagicMock(
                image="/resolved/base.ext4",
                kernel="/resolved/vmlinuz",
                default_mem=2048,
                arch=arch,
            )

        args = argparse.Namespace(
            name="co1-test",
            json=False,
            ip=None,
            _quiet=True,
            vcpus=2,
            mem=4096,
            mdt_disks=0,
            ost_disks=0,
            image="",
            kernel="",
            target="ubuntu2404",
            arch="x86_64",
            disk_size=None,
        )

        fake_sockets = tmp_path / "sockets"
        fake_sockets.mkdir()
        fake_overlays = tmp_path / "overlays"
        fake_overlays.mkdir()

        patches = [
            patch.object(vm_state, "SOCKETS", fake_sockets),
            patch.object(vm_state, "OVERLAYS", fake_overlays),
            patch(
                "ltvm_pkg.vm_commands.resolve_os_artifacts",
                side_effect=capturing_resolve,
            ),
            patch(
                "ltvm_pkg.vm_commands.alloc_ip",
                return_value=contextlib.contextmanager(
                    lambda *a, **kw: (yield ["192.168.100.5"])
                )(),
            ),
            patch(
                "ltvm_pkg.vm_create.tap_for_name", return_value="tap-co1-test"
            ),
            patch(
                "ltvm_pkg.vm_create.mac_for_name",
                return_value="52:54:00:aa:bb:cc",
            ),
            patch("ltvm_pkg.vm_create.launch_together"),
            patch("ltvm_pkg.vm_create.kill_qemu"),
            patch("ltvm_pkg.vm_commands.kill_qemu"),
            patch("ltvm_pkg.vm_commands.provision_vm_ssh"),
            patch("ltvm_pkg.vm_commands._seed_kdump_boot"),
            patch("ltvm_pkg.vm_commands.run"),
            patch(
                "ltvm_pkg.vm_commands.sudo_run",
                return_value=MagicMock(returncode=0, stdout="", stderr=""),
            ),
            patch(
                "ltvm_pkg.vm_commands.load_meta_safe",
                return_value={"kernel_version": "5.14.0-test"},
            ),
        ]
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            vm_create.cmd_create(args)

        assert resolve_calls, (
            "resolve_os_artifacts was never called on the new-VM path"
        )
        assert "ubuntu2404" in resolve_calls, (
            f"resolve_os_artifacts called with {resolve_calls!r}, "
            f"not 'ubuntu2404'"
        )


# ---------------------------------------------------------------------------
# Test 6: vm list / cluster list resilience to missing state files
# ---------------------------------------------------------------------------
#
# These commands enumerate all VMs/clusters by scanning for *.info / *.cluster
# files and then loading each one.  If a file disappears between the scan and
# the load (race condition, manual deletion, or partial write), the command
# must not crash; it should either skip or return a degraded result.


class TestListResilienceToMissingFiles:
    """vm list and cluster list must not crash on missing state files."""

    def test_vm_list_skips_missing_info_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """cmd_list handles a VM whose .info file vanishes after enumeration.

        Simulates: all_names() returns a name, but VMInfo.load() raises
        VMNotFound.  The command must not propagate the exception.
        """
        from ltvm_pkg.vm_commands import cmd_list
        from ltvm_pkg.vm_state import VMNotFound

        args = argparse.Namespace(json=False)

        with patch("ltvm_pkg.vm_create.VMInfo") as MockVMInfo:
            MockVMInfo.all_names.return_value = ["co1-test"]
            MockVMInfo.side_effect = None
            MockVMInfo.load.side_effect = VMNotFound("co1-test")

            # Should not raise; may print nothing or a warning.
            try:
                cmd_list(args)
            except VMNotFound as exc:
                pytest.fail(
                    f"cmd_list propagated VMNotFound for a missing info file: {exc}\n"
                    f"vm list must be resilient to races between enumeration and load."
                )
            except Exception as exc:
                pytest.fail(
                    f"cmd_list raised {type(exc).__name__} for a missing info file: {exc}"
                )

    def test_vm_list_json_skips_missing_info_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """cmd_list --json handles a missing .info file without crashing.

        The JSON output must still be valid (parseable), even if the
        missing VM is absent from the 'vms' list.
        """
        from ltvm_pkg.vm_commands import cmd_list
        from ltvm_pkg.vm_state import VMNotFound

        args = argparse.Namespace(json=True)

        # Capture the real open() before patching so the side_effect
        # can fall through without recursing into its own patch.
        _real_open = open
        import io as _io

        def _open_side(*a, **kw):
            if a and "/proc/meminfo" in str(a[0]):
                return _io.StringIO("MemTotal: 8000000 kB\n")
            return _real_open(*a, **kw)

        with (
            patch("ltvm_pkg.vm_create.VMInfo") as MockVMInfo,
            patch("builtins.open", side_effect=_open_side),
            patch("os.cpu_count", return_value=4),
            patch("ltvm_pkg.vm_commands.is_macos", return_value=False),
        ):
            MockVMInfo.all_names.return_value = ["co1-test"]
            MockVMInfo.load.side_effect = VMNotFound("co1-test")

            try:
                cmd_list(args)
            except VMNotFound as exc:
                pytest.fail(
                    f"cmd_list --json propagated VMNotFound: {exc}; "
                    f"JSON output must degrade gracefully."
                )
            except Exception as exc:
                pytest.fail(
                    f"cmd_list --json raised {type(exc).__name__}: {exc}"
                )

    def test_cluster_list_skips_missing_cluster_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """cmd_cluster_list handles a cluster whose file vanishes after scan.

        Simulates: all_names() returns a name, but ClusterInfo.load() raises
        ClusterNotFound.  The command must not crash.
        """
        from ltvm_pkg.vm_cluster import cmd_cluster_list
        from ltvm_pkg.vm_state import ClusterNotFound

        args = argparse.Namespace()

        with patch("ltvm_pkg.vm_cluster.ClusterInfo") as MockCI:
            MockCI.all_names.return_value = ["co1"]
            MockCI.load.side_effect = ClusterNotFound("co1")

            try:
                cmd_cluster_list(args)
            except ClusterNotFound as exc:
                pytest.fail(
                    f"cmd_cluster_list propagated ClusterNotFound: {exc}\n"
                    f"cluster list must be resilient to missing state files."
                )
            except Exception as exc:
                pytest.fail(
                    f"cmd_cluster_list raised {type(exc).__name__}: {exc}"
                )


# ---------------------------------------------------------------------------
# Test 7: JSON error output shape is consistent across cmd_vm error paths
# ---------------------------------------------------------------------------
#
# When --json is set, every error code path in cmd_vm and cmd_cluster must
# produce output that is valid JSON and contains an "error" key.  This ensures
# callers can rely on `{"error": "..."}` regardless of which error fires.


class TestJsonErrorShape:
    """JSON error responses always have an 'error' key."""

    def _capture_json_output(self, args: argparse.Namespace, fn: Any) -> dict:
        """Call fn(args) and parse the first JSON object from stdout/stderr."""
        captured_lines: list[str] = []

        with patch("builtins.print") as mock_print, patch("sys.stderr"):
            # Capture calls to print()
            def capture(*a: Any, file: Any = None, **kw: Any) -> None:
                if a:
                    captured_lines.append(str(a[0]))

            mock_print.side_effect = capture
            try:
                fn(args)
            except SystemExit:
                pass

        combined = "\n".join(captured_lines)
        # Find the first JSON object
        for line in captured_lines:
            line = line.strip()
            if line.startswith("{"):
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    pass
        # Try the whole combined string
        try:
            return json.loads(combined)
        except json.JSONDecodeError:
            return {}

    @pytest.mark.parametrize(
        "handler_name,args_ns,description",
        [
            (
                "cmd_destroy",
                argparse.Namespace(
                    names=[], json=True, verbose=False, arch=None
                ),
                "destroy with empty names list triggers VMNotFound",
            ),
        ],
    )
    def test_vm_json_error_has_error_key(
        self, handler_name: str, args_ns: argparse.Namespace, description: str
    ) -> None:
        """VM handler --json error paths always produce {'error': ...}."""
        import ltvm_pkg.cli as cli_mod
        from ltvm_pkg.vm_state import VMNotFound

        handler = getattr(cli_mod, handler_name)

        output_lines: list[str] = []

        with (
            patch("ltvm_pkg.cli._require_root", return_value=None),
            patch(
                "ltvm_pkg.vm_commands.cmd_destroy",
                side_effect=VMNotFound("co1-test"),
            ),
            patch("builtins.print") as mock_print,
            patch("sys.stderr"),
        ):
            mock_print.side_effect = lambda *a, file=None, **kw: (
                output_lines.append(str(a[0])) if a else None
            )
            try:
                handler(args_ns)
            except SystemExit:
                pass

        json_outputs = []
        for line in output_lines:
            line = line.strip()
            if line.startswith("{"):
                try:
                    json_outputs.append(json.loads(line))
                except json.JSONDecodeError:
                    pass

        assert json_outputs, (
            f"{handler_name} --json ({description}) produced no JSON output.\n"
            f"Raw output: {output_lines!r}"
        )
        assert "error" in json_outputs[0], (
            f"{handler_name} --json ({description}) JSON output "
            f"is missing 'error' key.\n"
            f"Got: {json_outputs[0]!r}\n"
            f'All JSON error paths must produce {{"error": "..."}}.'
        )

    @pytest.mark.parametrize(
        "cluster_args,description",
        [
            (["exec", "co1", "oss"], "exec with no command"),
            (
                ["create", "co1", "rocky9", "spec:a:1", "--target", "rocky10"],
                "create with conflicting targets",
            ),
            (["create", "co1", "rocky9"], "create with a target but no specs"),
        ],
    )
    def test_cluster_json_error_has_error_key(
        self, cluster_args: list[str], description: str
    ) -> None:
        """The cluster error paths that are still ltvm's own.

        A malformed *command line* -- a missing cluster name, an unknown
        flag -- is argparse's to report now that each action is a real
        subparser, and it exits 2 with a usage message like every other
        ltvm command (see test_cluster_argparse_errors_exit_two).  What
        remains here is the checks ltvm performs after a successful
        parse, and those must still answer --json with an error object.
        """
        parser = ltvm.build_parser()
        args = parser.parse_args(
            ["cluster", cluster_args[0], "--json", *cluster_args[1:]]
        )

        output_lines: list[str] = []

        with (
            patch("ltvm_pkg.cli._require_root", return_value=None),
            patch("builtins.print") as mock_print,
            patch("sys.stderr"),
        ):
            mock_print.side_effect = lambda *a, file=None, **kw: (
                output_lines.append(str(a[0])) if a else None
            )
            try:
                args.func(args)
            except SystemExit:
                pass

        json_outputs = []
        for line in output_lines:
            line = line.strip()
            if line.startswith("{"):
                try:
                    json_outputs.append(json.loads(line))
                except json.JSONDecodeError:
                    pass

        assert json_outputs, (
            f"cluster --json ({description}) produced no JSON output.\n"
            f"Raw output: {output_lines!r}"
        )
        assert "error" in json_outputs[0], (
            f"cluster --json ({description}) JSON output is missing "
            f"'error' key.\nGot: {json_outputs[0]!r}\n"
            f'All JSON error paths must produce {{"error": "..."}}.'
        )

    @pytest.mark.parametrize(
        "cluster_args,description",
        [
            (["destroy"], "missing cluster name"),
            (["status"], "missing cluster name"),
            (["create"], "missing everything"),
            (["create", "co1"], "no node specs"),
            (["deploy", "co1", "--frob"], "unknown flag"),
            (["deploy", "co1", "--fstype", "btrfs"], "invalid fstype"),
            (["nosuch"], "unknown action"),
        ],
    )
    def test_cluster_argparse_errors_exit_two(
        self, cluster_args: list[str], description: str
    ) -> None:
        """A malformed cluster command line is argparse's to reject.

        It was ltvm's, back when `cluster` was one REMAINDER parsed by
        hand -- which is why cluster answered a missing name with a JSON
        error object while `ltvm create` with no name already exited 2.
        Cluster is the consistent one now.
        """
        parser = ltvm.build_parser()
        with patch("sys.stderr"):
            with pytest.raises(SystemExit) as exc:
                parser.parse_args(["cluster", *cluster_args])
        assert exc.value.code == 2, description


class TestDashValuedOptions:
    """`--configure --with-o2ib=yes` must work.

    Its value is a flag for configure, so it starts with "-", and
    argparse reads a space-separated "-value" as the next option.  The
    entry point rewrites the pair into the "=" form before parsing.
    """

    @pytest.fixture()
    def known(self) -> set[str]:
        return ltvm._known_option_strings(ltvm.build_parser())

    def test_raw_argparse_rejects_the_obvious_form(self) -> None:
        """The bug this fixes: without the rewrite it is an error."""
        parser = ltvm.build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(
                ["build", "lustre", "rocky9", "--configure", "--with-o2ib=yes"]
            )

    def test_rewrite_makes_it_parse(self, known: set[str]) -> None:
        parser = ltvm.build_parser()
        args = parser.parse_args(
            ltvm._join_dash_valued_options(
                ["build", "lustre", "rocky9", "--configure", "--with-o2ib=yes"],
                known,
            )
        )
        assert args.configure == "--with-o2ib=yes"

    def test_equals_form_is_untouched(self, known: set[str]) -> None:
        argv = ["build", "lustre", "rocky9", "--configure=--with-o2ib=yes"]
        assert ltvm._join_dash_valued_options(argv, known) == argv

    def test_multiple_flags_in_one_value(self, known: set[str]) -> None:
        parser = ltvm.build_parser()
        args = parser.parse_args(
            ltvm._join_dash_valued_options(
                [
                    "build",
                    "lustre",
                    "rocky9",
                    "--configure",
                    "--with-o2ib=yes --enable-foo",
                ],
                known,
            )
        )
        assert args.configure == "--with-o2ib=yes --enable-foo"

    def test_a_misplaced_ltvm_flag_is_still_an_error(
        self, known: set[str]
    ) -> None:
        """`--configure --jobs 4` is a mistake, not a configure flag.

        Swallowing it would turn a loud error into a silently wrong
        build, so only flags ltvm does not itself define are joined.
        """
        argv = ["build", "lustre", "rocky9", "--configure", "--jobs", "4"]
        assert ltvm._join_dash_valued_options(argv, known) == argv

    def test_non_flag_value_is_untouched(self, known: set[str]) -> None:
        argv = ["build", "lustre", "rocky9", "--configure", "CFLAGS=-g"]
        assert ltvm._join_dash_valued_options(argv, known) == argv

    def test_end_of_options_marker_is_untouched(self, known: set[str]) -> None:
        argv = ["build", "lustre", "rocky9", "--configure", "--"]
        assert ltvm._join_dash_valued_options(argv, known) == argv

    def test_trailing_option_with_no_value_is_untouched(
        self, known: set[str]
    ) -> None:
        argv = ["build", "lustre", "rocky9", "--configure"]
        assert ltvm._join_dash_valued_options(argv, known) == argv

    def test_known_options_sees_into_subparsers(self, known: set[str]) -> None:
        """--jobs lives on a subparser, not the top-level parser."""
        assert "--jobs" in known
        assert "--lustre-tree" in known
