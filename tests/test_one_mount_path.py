"""One VM and a cluster are mounted by the same code, and stay so.

There were three copies of the mount and four of what goes around it, and
each fix reached one of them: a time limit, a panic watch, a check of what
was mounted.  The tests here fail when that starts again:

- what each command sends to the guest and prints, for one VM and for a
  cluster of one node;
- where the test framework's scripts may be named;
- that a suite run, which mounts in the guest and cannot call mount(),
  does each of its steps or has a reason not to.

test_deploy_options.py does the same for options.
"""

from __future__ import annotations

import ast
import copy
import inspect
import re
import subprocess
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import ltvm_pkg
from ltvm_pkg import (
    deploy,
    lustre_mount,
    mount_check,
    setup_archive,
    setup_import,
    suite_run,
    vm_claim,
    vm_cluster,
)
from tests.fake_guests import Guests, command, install
from tests.test_cluster_deploy_steps import Host
from tests.test_deploy_lustre_steps import Deploy

PKG = Path(ltvm_pkg.__file__).parent

# === the same for one VM and for a cluster of one node ===

Setup = Callable[[Guests], object]


def _answers(what: str, rc: int, out: str = "") -> Setup:
    """The guest answers a command that has *what* in it so."""

    def setup(g: Guests) -> None:
        r = subprocess.CompletedProcess([], rc, out, "Permission denied")
        g.instead = lambda name, cmd: r if what in cmd else None

    return setup


def _times_out(what: str) -> Setup:
    def setup(g: Guests) -> None:
        late = subprocess.TimeoutExpired("ssh", 1)
        g.instead = lambda name, cmd: late if what in cmd else None

    return setup


def _set(**values: Any) -> Setup:
    return lambda g: vars(g).update(copy.deepcopy(values))


def _script_ends(script: str, rc: int) -> Setup:
    return lambda g: g.status.update({script: rc})


NODES = {"v", "one-a"}
LOOK = "echo up"
COUNT = mount_check.DONE

# What the guest is like, and what is asked for.
CASES: dict[str, tuple[Setup, list[str]]] = {
    "plain": (_set(), []),
    "mounted": (_set(up=NODES), []),
    "zfs": (_set(counts="targets 1 2\nbackends ldiskfs zfs"), []),
    "no configuration to read": (_set(counts=""), []),
    "real NIDs": (_set(), ["--real-nids"]),
    "real NIDs, mounted": (_set(up=NODES), ["--real-nids"]),
    "real NIDs off": (_set(real_nids=NODES), ["--no-real-nids"]),
    "real NIDs of no use": (
        _set(up=NODES, real_nids=NODES, lu_21736=False),
        [],
    ),
    "the script fails": (_script_ends("llmount.sh", 5), []),
    "the cleanup fails": (_script_ends("llmountcleanup.sh", 1), []),
    "too few targets": (_answers(COUNT, 0, f"mounts 1 1\n{COUNT}"), []),
    "no client": (_answers(COUNT, 0, f"mounts 9 0\n{COUNT}"), []),
    "nothing counted": (_answers(COUNT, 255), []),
    "counted in part": (_answers(COUNT, 255, "mounts 3 1"), []),
    "the count hangs": (_times_out(COUNT), []),
    "unreachable": (_answers(LOOK, 255), []),
    "the look hangs": (_times_out(LOOK), []),
    "the sweep hangs": (_times_out("dmsetup"), []),
    "no format": (_set(), ["--no-format"]),
    "servers alone": (_set(), ["--server-only"]),
    "json": (_set(), ["--json"]),
    "json, a failure": (_script_ends("llmount.sh", 5), ["--json"]),
}
# Each is in deploy_options.py with the reason, or is about a mount's own
# JSON document.
NOT_FOR_DEPLOYS = {"no format", "servers alone", "json", "json, a failure"}


def _same_names(text: str) -> str:
    """*text* with the names, and the word for what was named, as one."""
    text = text.replace("`ltvm cluster llmount", "`ltvm llmount")
    text = re.sub(r"\bone-a\b|\bone\b|\bv\b", "NAME", text)
    text = re.sub(r"root@10\.0\.0\.\d+", "root@IP", text)
    return text.replace('"cluster": "NAME"', '"vm": "NAME"')


def _transcript(
    g: Guests, setup: Setup, argv: list[str], capsys: Any
) -> dict[str, Any]:
    """What a command sends from its first question on, and the rest of
    what somebody would see of it."""
    vars(g).update(vars(Guests()))
    setup(g)
    unlocked: list[str] = []
    answer = g.instead

    def instead(name: str, cmd: str) -> Any:
        if name not in vm_claim._held:
            unlocked.append(cmd)
        return answer(name, cmd)

    g.instead = instead
    try:
        rc = command(*argv)
    except SystemExit as e:
        rc = int(e.code or 0)
    out, err = capsys.readouterr()
    assert not vm_claim._held and not unlocked
    # An unmount asks nothing first.
    look = next((i for i, s in enumerate(g.sent) if LOOK in s[1]), 0)
    node, first, limit = g.sent[look]
    # A VM may never have been deployed to, so the look writes its disks
    # first.  A cluster's block names every node and is its deploy's.
    config, mark, rest = first.partition("if [ -d /sys/module/libcfs ]")
    if mark:
        assert bool(config) is (node == "v")
        g.sent[look] = (node, mark + rest, limit)
    return {
        "rc": rc,
        "sent": [(_same_names(cmd), t) for _, cmd, t in g.sent[look:]],
        "ran": [(script, limit) for script, _, _, limit in g.ran],
        "real NIDs": node in g.real_nids,
        "err": _same_names(err),
        "out": _same_names(out),
    }


@pytest.fixture
def guests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Guests]:
    yield install(monkeypatch, tmp_path)


@pytest.mark.parametrize("case", CASES)
def test_a_mount_is_the_same_for_both(
    guests: Guests, case: str, capsys: pytest.CaptureFixture[str]
) -> None:
    setup, words = CASES[case]
    vm = _transcript(guests, setup, ["llmount", "v", *words], capsys)
    cluster = _transcript(
        guests, setup, ["cluster", "llmount", "one", *words], capsys
    )
    assert vm == cluster


@pytest.mark.parametrize("case", [c for c in CASES if c not in NOT_FOR_DEPLOYS])
def test_a_deploy_mounts_as_a_mount_does(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Whatever it did before, it ends as the mount command does."""
    vm_deploy = Deploy(tmp_path / "vm", monkeypatch)
    cluster_deploy = Host(tmp_path / "cluster", monkeypatch)
    cluster_deploy.fresh = True
    guests = install(monkeypatch, tmp_path)
    setup, words = CASES[case]
    for mount, words_of_deploy in (
        (["llmount", "v"], ["deploy-lustre", "v", str(vm_deploy.tree)]),
        (
            ["cluster", "llmount", "one"],
            ["cluster", "deploy", "one", str(cluster_deploy.tree)],
        ),
    ):
        *argv, tree = words_of_deploy
        want = _transcript(guests, setup, [*mount, *words], capsys)
        got = _transcript(
            guests,
            setup,
            [*argv, "--lustre-tree", tree, "--mount", *words],
            capsys,
        )
        for said in ("out", "err"):
            assert want.pop(said) in got.pop(said)
        assert got == want


@pytest.mark.parametrize(
    "case", ["plain", "mounted", "the cleanup fails", "json"]
)
def test_an_unmount_is_the_same_for_both(
    guests: Guests, case: str, capsys: pytest.CaptureFixture[str]
) -> None:
    setup, words = CASES[case]
    vm, cluster = (
        _transcript(guests, setup, [*argv, *words], capsys)
        for argv in (["llumount", "v"], ["cluster", "llumount", "one"])
    )
    assert vm == cluster


# === commands that start a mount as a command of its own ===

# What takes the locks that a deploy or a mount needs, and what starts
# another ltvm here.  One on another host (host_ltvm_argv) has its own.
HOLDS = {"working_on", "_in_hand", "deploy_lock", "deploy_locks"}
STARTS = {"_run", "_ltvm", "ltvm", "ltvm_argv", "must"}


def _sources() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(PKG.rglob("*.py")):
        yield path.relative_to(PKG).as_posix(), ast.parse(path.read_text())


def _calls(node: ast.AST) -> set[str]:
    """The names of what is called in *node*."""
    funcs = [n.func for n in ast.walk(node) if isinstance(n, ast.Call)]
    return {f.attr for f in funcs if isinstance(f, ast.Attribute)} | {
        f.id for f in funcs if isinstance(f, ast.Name)
    }


def test_no_ltvm_command_starts_under_the_locks_it_takes() -> None:
    """The second ltvm would refuse: the first is deploying to the VM."""
    holders = 0
    for name, tree in _sources():
        for node in ast.walk(tree):
            if not isinstance(node, ast.With):
                continue
            if HOLDS & set().union(
                *(_calls(item.context_expr) for item in node.items)
            ):
                holders += 1
                for statement in node.body:
                    bad = STARTS & _calls(statement)
                    assert not bad, f"{name}:{statement.lineno}: {bad}"
    assert holders


@pytest.mark.parametrize("name", ["v", "one"])
def test_an_import_lets_go_before_it_mounts(
    guests: Guests, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """It deploys in this process, and mounts with a command."""
    node = "v" if name == "v" else "one-a"
    kind = "vm" if name == "v" else "cluster"
    build = {"target": "rocky9", "lustre": {"kind": "bundle"}}
    doc = {
        "kind": kind,
        "builds": {"b1": build},
        "filesystem": {"backend": "ldiskfs", "mounted": True},
    }
    did: list[str] = []

    def busy(what: str) -> bool:
        did.append(what)
        try:
            # It opens the lock again, as another process would.
            vm_claim.require_no_deploy([node])
        except vm_claim.DeployInProgress:
            return True
        return False

    def deploy_to_vm(vm: Any, *a: Any, **kw: Any) -> None:
        assert busy("deploy")

    def run(cmd: list[str], **kw: Any) -> None:
        assert not busy(cmd[-2])

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(setup_archive, "materialize", lambda *a: None)
    monkeypatch.setattr(setup_archive, "deployed_id", lambda path: "")
    monkeypatch.setattr(
        setup_archive, "validate", lambda doc: [{"id": "n1", "build": "b1"}]
    )
    monkeypatch.setattr(setup_import, "_names", lambda *a: {"n1": node})
    monkeypatch.setattr(setup_import, "_run", run)
    monkeypatch.setattr(deploy, "deploy_to_vm", deploy_to_vm)
    monkeypatch.setattr(vm_cluster, "_configure_cluster", lambda *a, **kw: 0)
    monkeypatch.setattr(vm_cluster, "probe_mgs_lnet", lambda *a: None)
    with zipfile.ZipFile(tmp_path / "z", "w") as z:
        setup_archive.restore(
            z, doc, {"builds": {}}, name, ["create", name], False
        )
    assert did == ["create", "deploy", "llmount"]


# === where Lustre may be mounted ===

SCRIPTS = re.compile(
    r"llmount\.sh|llmountcleanup\.sh|\b(?:formatall|setupall|stopall)\b"
    r"|\bmkfs\.lustre\b|\bmount -t lustre\b|cfg/local\.sh"
)
# The files, besides lustre_mount.py, with one of those in a string that
# is no docstring and no option's help, and why.
CFG = "cfg/local.sh"
MAY_NAME = {
    ("deploy.py", CFG): "writes a VM's blocks",
    ("vm_cluster.py", CFG): "writes a cluster's block",
    ("ltsh_preflight.py", CFG): "one run's line, added in the guest",
    ("random_order.py", CFG): "one run's line, added in the guest",
    ("suite_trim.py", CFG): "one run's line, added in the guest",
    ("suite_run.py", CFG): "one run's settings, in the guest",
    ("suite_run.py", "formatall"): "auster's formatall, mended by a hook",
    ("wait_census.py", CFG): "sourced, to find a run's nodes",
    ("run_record.py", CFG): "sourced, to record a run's settings",
    ("nvme_pi.py", CFG): "an error message",
    ("deploy_options.py", CFG): "the reasons in its whiteouts",
    ("quick_mount.py", CFG): "an error message",
    ("quick_mount.py", "llmount.sh"): "messages: what to use instead",
    ("quick-mount.sh", "mkfs.lustre"): "lustre_mount's step without llmount.sh",
    ("quick-mount.sh", "mount -t lustre"): "the same",
    ("cli/deploy.py", "llmount.sh"): "a message: targets not formatted",
    ("cli/deploy.py", "mkfs.lustre"): "the same message",
}
HELP = {"help", "node_help", "node_note", "description", "epilog"}


def _strings(tree: ast.Module) -> Iterator[str]:
    skip = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg in HELP:
            skip |= {id(n) for n in ast.walk(node)}
        elif isinstance(node, ast.Expr):
            # A docstring, or a string used as a comment.
            skip.add(id(node.value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and id(node) not in skip:
            if isinstance(node.value, str):
                yield node.value


def _named() -> Iterator[tuple[str, str]]:
    for name, tree in _sources():
        for text in _strings(tree):
            yield from ((name, found) for found in SCRIPTS.findall(text))
    for path in PKG.rglob("*"):
        if path.is_file() and path.suffix not in (".py", ".pyc"):
            text = path.read_text(errors="replace")
            text = re.sub(r"^\s*#.*", "", text, flags=re.M)
            name = path.relative_to(PKG).as_posix()
            yield from ((name, found) for found in SCRIPTS.findall(text))


def test_lustre_is_mounted_in_one_place() -> None:
    """If this fails for a new place, call lustre_mount from it instead."""
    named = {n for n in _named() if n[0] != "lustre_mount.py"}
    assert named == MAY_NAME.keys()


# === a suite run does what a mount does ===

# For each of mount()'s steps, what suite_run.py does it with, or after a
# "no: " why it does not.
SUITE_RUN = {
    "whole": "no: a suite on a cluster's node has always run",
    "require_no_moved_facets": "require_no_moved_facets",
    "_family": "_os_family_for_vm",
    "lustre_libdir": "lustre_libdir",
    "_llmount": "no: auster mounts",
    "_look": "configure_vm",
    "_quick_steps": "no: a suite needs the test framework's mount",
    "_run_quick": "no: the same",
    "llmount_timeout": "no: a run has limits of its own",
    "_NodeWatch": "Watch",
    "_real_nids": "write_command",
    "_take_down": "take_down_script",
    "_run": "no: auster mounts",
    "_check": "mount_check",
    "_check_pi": "mount_check",
}


def test_a_suite_run_has_each_step_of_a_mount() -> None:
    """If this fails for a new step, a suite run most likely needs it too."""
    (mount,) = ast.parse(inspect.getsource(lustre_mount.mount)).body
    assert isinstance(mount, ast.FunctionDef)
    steps = set().union(*map(_calls, mount.body)) - {"print", "get_nodes"}
    assert steps == SUITE_RUN.keys()
    tree = ast.parse(inspect.getsource(suite_run))
    uses = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    uses |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    for step, how in SUITE_RUN.items():
        assert how.startswith("no: ") or how in uses, step
