"""deploy_options.py's tables against the parsers made from them, and
against what a mount is given.

An option that a VM's command has and a cluster's lacks, or the other way
round, was how most of their differences began: nobody decided it, and
nothing said so.
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import fields
from pathlib import Path

import pytest

from ltvm_pkg import lustre_deploy
from ltvm_pkg.deploy_options import (
    CLUSTER_WHITEOUTS,
    DEPLOY_OPTIONS,
    MOUNT_OPTIONS,
    TIMEWARP_OPTIONS,
    VM_WHITEOUTS,
    given,
)
from ltvm_pkg.lustre_mount import MountOptions
from ltvm_pkg.vm_options import Option
from tests.test_parser_coverage import ltvm
from tests.test_vm_options import _options, _parser, _samples

COMMON = {"help", "json", "verbose", "arch", "no_update"}
KINDS = [(), ("cluster",)]


def _given(*words: str) -> MountOptions:
    return MountOptions.of(ltvm.parse_cli(_parser(), list(words)))


def test_both_deploys_take_every_option_or_say_why_not() -> None:
    vm, cluster = _options("deploy-lustre"), _options("cluster", "deploy")
    # The same flags; the handlers call it by two names.
    cluster["lustre_tree"] = cluster.pop("lustre_source")
    names = {option.name for option in DEPLOY_OPTIONS}
    assert names - vm.keys() == VM_WHITEOUTS.keys()
    assert names - cluster.keys() == CLUSTER_WHITEOUTS.keys()
    # One declared beside the table is one that the other would lack.
    assert vm.keys() - names == COMMON | {"target"}
    assert cluster.keys() - names == COMMON
    for both in names & vm.keys() & cluster.keys():
        mine, theirs = vm[both], cluster[both]
        assert set(mine.option_strings) == set(theirs.option_strings)
        assert mine.default == theirs.default


def test_both_mounts_take_every_option() -> None:
    names = {option.name for option in MOUNT_OPTIONS}
    # A cluster's nodes may not have it; `cluster llmount` says so.
    warp = {option.name for option in TIMEWARP_OPTIONS}
    for kind in KINDS:
        both = COMMON | {"timeout"} | (set() if kind else warp)
        assert _options(*kind, "llmount").keys() == names | both | {"cleanup"}
        assert _options(*kind, "llumount").keys() == both


@pytest.mark.parametrize("option", MOUNT_OPTIONS, ids=lambda o: o.name)
@pytest.mark.parametrize("kind", KINDS, ids=["vm", "cluster"])
def test_an_option_reaches_the_mount(
    kind: tuple[str, ...], option: Option
) -> None:
    """From a mount command, and from a deploy that takes it."""
    assert option.name in {f.name for f in fields(MountOptions)}
    deploys = {o.name for o in DEPLOY_OPTIONS}
    deploys -= (CLUSTER_WHITEOUTS if kind else VM_WHITEOUTS).keys()
    for value in _samples(option):
        want = MountOptions(**{option.name: value})
        assert want != MountOptions()
        words = option.words(value)
        assert _given(*kind, "llmount", "x", *words) == want
        if option.name in deploys:
            deploy = "deploy" if kind else "deploy-lustre"
            assert _given(*kind, deploy, "x", "--mount", *words) == want


@pytest.mark.parametrize("kind", KINDS, ids=["vm", "cluster"])
def test_a_time_limit_reaches_the_mount(kind: tuple[str, ...]) -> None:
    deploy = "deploy" if kind else "deploy-lustre"
    for words in (
        ["llmount", "x", "--timeout", "77"],
        [deploy, "x", "--mount", "--mount-timeout", "77"],
    ):
        assert _given(*kind, *words) == MountOptions(timeout=77)
    for words in (["llmount", "x"], [deploy, "x", "--mount"]):
        assert _given(*kind, *words) == MountOptions()


def test_a_deploy_reads_only_its_options() -> None:
    """given() has the table's options and a few more; what is read beside
    them would be missing at run time, or be one command's alone."""
    tree = ast.parse(Path(lustre_deploy.__file__).read_text())
    read = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and ast.unparse(node.value) == "a"
    }
    options = {option.name for option in DEPLOY_OPTIONS}
    given_too = vars(given(argparse.Namespace())).keys() - options
    assert given_too == {"target", "json"}
    assert read <= options | given_too
    # MountOptions.of() reads the first two, vm_cluster._backends() the rest.
    assert options - read == {
        "quick_mount",
        "mount_timeout",
        "mdt_fstype",
        "ost_fstype",
        "mgt_fstype",
        # Timewarp.of()
        "timewarp",
        "timewarp_budget",
    }
