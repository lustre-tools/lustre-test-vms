"""Every command that takes a VM's or a cluster's name, given one it
cannot use: an exit code and one error message, JSON under --json."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterator

import pytest

from ltvm_pkg import rootless, vm_claim, vm_state
from ltvm_pkg.cli.util import split_json_error
from ltvm_pkg.vm_state import ClusterInfo, VMInfo
from tests.ltvm_script import load_ltvm

NAMED = {"name", "names", "vm"}

# What else a command needs, and the forms of it with handlers of their
# own, by the command's words.
MORE: dict[str, list[list[str]]] = {
    "suite run": [["sanity"]],
    "suite status": [[]],
    "suite collect": [["r1"]],
    "vm exec": [["true"]],
    "vm reimage": [["--target", "rocky9"]],
    "vm set": [["--vcpus", "4"]],
    "vm snapshot": [["t"], ["--list"], ["t", "--memory"], ["--delete", "t"]],
    "vm restore": [["t"], [], ["t", "--memory"]],
    "vm link": [[], ["eth1", "down"]],
    "vm timewarp": [[], ["off"]],
    "cluster deploy": [["--image-lustre"]],
    "cluster exec": [["oss", "true"]],
    "cluster ssh": [["oss"]],
    "cluster failover": [["n1"]],
    "cluster failback": [["n1"]],
    "cluster snapshot": [["t"], ["--list"], ["--delete", "t"]],
    "cluster restore": [["t"], []],
}

# They make the VM, or are about claims, which need no VM.
NOT_THESE = {
    *("create", "vm create", "cluster create"),
    *("claim", "vm claim", "release", "vm release"),
}

# A VM that is not there is what they are for, so they exit with 0.
GONE_IS_DONE = {
    *("stop", "vm stop", "destroy", "vm destroy"),
    "cluster destroy",
}

# Only the text of the record is wanted.
RAW = {"vm record"}

# They only read.
ANYONE_MAY = {
    *("vm console-log", "vm power", "vm record", "vm link", "export"),
    *("vm snapshot --list", "vm restore", "vm timewarp"),
    *("cluster status", "cluster ssh oss"),
    *("cluster snapshot --list", "cluster restore"),
    *("suite status", "suite collect r1"),
    # It asks whether the VM runs first, and this one does not.
    "vm link eth1 down",
}


def _leaves(
    parser: argparse.ArgumentParser, words: tuple[str, ...] = ()
) -> Iterator[tuple[str, set[str]]]:
    """Every command, with the names of its positionals."""
    below = [
        a for a in parser._actions if isinstance(a, argparse._SubParsersAction)
    ]
    if not below:
        given = {a.dest for a in parser._actions if not a.option_strings}
        yield " ".join(words), given
    for action in below:
        for word, child in action.choices.items():
            yield from _leaves(child, (*words, word))


def _commands() -> list[list[str]]:
    """The words before and after the name, of each."""
    out = []
    for command, given in _leaves(load_ltvm().build_parser()):
        if command in NOT_THESE or not (given & NAMED or command in MORE):
            continue
        out += [[command, *more] for more in MORE.get(command, [[]])]
    return out


COMMANDS = _commands()


def _run(
    command: list[str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    *flags: str,
) -> tuple[int, str, str]:
    """Run it for x1: the exit code, stdout and stderr."""
    words = [*command[0].split(), *flags, "x1", *command[1:]]
    monkeypatch.setattr(sys, "argv", ["ltvm", *words])
    monkeypatch.setattr(rootless, "ready", lambda: True)
    rc = load_ltvm().main()
    return rc, *capsys.readouterr()


def _one_error(
    command: list[str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> str:
    """Its error, which is the same text with and without --json, and all
    that it prints."""
    rc, out, err = _run(command, capsys, monkeypatch, "--json")
    rest, error = split_json_error(err)
    assert error and (rest, out) == ("", "")
    plain_rc, out, err = _run(command, capsys, monkeypatch)
    assert (out, err) == ("", f"error: {error}\n")
    assert rc == plain_rc != 0
    return error


@pytest.mark.parametrize("command", COMMANDS, ids=" ".join)
def test_a_name_there_is_not(
    command: list[str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if command[0] in GONE_IS_DONE:
        rc, out, err = _run(command, capsys, monkeypatch)
        assert (rc, err) == (0, "") and "x1 not found" in out
        return
    error = _one_error(command, capsys, monkeypatch)
    assert "x1" in error
    assert "not found" in error or "no VM or cluster named" in error


@pytest.mark.parametrize("command", COMMANDS, ids=" ".join)
def test_a_record_that_does_not_load(
    command: list[str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newer ltvm's NIC type, or half a file."""
    record = vm_state.SOCKETS / "x1.info"
    text = "NAME=x1\nIP=192.0.2.1\nNICS=quantum\n"
    if command[0].startswith("cluster"):
        record = vm_state.SOCKETS / "x1.cluster"
        text = '{"name": "x1", "nodes": ['
    record.write_text(text)
    if command[0] in RAW:
        assert _run(command, capsys, monkeypatch) == (0, text, "")
        return
    assert str(record) in _one_error(command, capsys, monkeypatch)


@pytest.mark.parametrize(
    "fields",
    [
        {"nodes": None},
        {"nodes": {}},
        {"nodes": ["x1"]},
        {"nodes": [{"name": 1, "roles": ["oss"]}]},
        {"nodes": [{"name": "x1", "roles": None}]},
        {"nodes": [{"name": "x1", "roles": ["oss"], "ost_disks": "two"}]},
        {"nodes": [], "ost_count": "two"},
        {"nodes": [], "fstypes": "zfs"},
    ],
    ids=str,
)
def test_a_field_of_the_wrong_type(
    fields: dict[str, object],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (vm_state.SOCKETS / "x1.cluster").write_text(json.dumps(fields))
    error = _one_error(["cluster status"], capsys, monkeypatch)
    assert "corrupt cluster state" in error


@pytest.mark.parametrize(
    "command",
    [c for c in COMMANDS if " ".join(c) not in ANYONE_MAY],
    ids=" ".join,
)
def test_a_vm_another_session_claimed(
    command: list[str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    VMInfo(name="x1", ip="192.0.2.1", os_id="rocky9").save()
    roles = ["mgs", "mds", "oss"]
    ClusterInfo("x1", [{"name": "x1", "roles": roles}]).save()
    vm_claim.claim("x1", owner="claude:other")
    error = _one_error(command, capsys, monkeypatch)
    assert "is claimed by owner claude:other" in error


@pytest.mark.parametrize(
    "command,rc",
    [(["vm exec", "true"], 4), (["vm nmi"], 4), (["vm power", "status"], 1)],
    ids=lambda c: c[0] if isinstance(c, list) else "",
)
def test_these_print_the_error_of_a_stopped_vm_on_stdout(
    command: list[str],
    rc: int,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scripts read one line there, as they do the result."""
    VMInfo(name="x1", ip="192.0.2.1", os_id="rocky9").save()
    got, out, err = _run(command, capsys, monkeypatch, "--json")
    assert (got, err, out.count("\n")) == (rc, "", 1)
    error = json.loads(out)["error"]
    assert "x1" in error and "running" in error
    assert _run(command, capsys, monkeypatch) == (rc, "", f"error: {error}\n")


def test_split_json_error_takes_the_last_error() -> None:
    lines = (
        'a {b} {"error": "first"}\n'
        '{"failures": [{"name": "1", "error": "inner"}]}\n'
        'more{\n  "error": "\\nlast {x}",\n  "hint": "h"\n}\ntail\n'
    )
    rest, error = split_json_error(lines)
    assert error == "last {x}"
    assert "last {x}" not in rest and "more" in rest and "tail" in rest
    assert split_json_error("no {error\n") == ("no {error\n", "")
