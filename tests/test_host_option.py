"""One reader of ``--host`` and one ssh command for another host, whether a
VM, a bisect or a queue goes there."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import ltvm_pkg
from ltvm_pkg import bisect_hosts, queue_hosts, remote_host

# What `create --host` and `--node-host` take.
DESTINATIONS = {
    "big1": ("big1", "big1", None),
    "big1.example.com": ("big1-example-com", "big1.example.com", None),
    "me@big1": ("big1", "me@big1", None),
    "me@big1:2222": ("big1", "me@big1", 2222),
    "me@10.0.0.7": ("10-0-0-7", "me@10.0.0.7", None),
}


@pytest.mark.parametrize("text", DESTINATIONS)
def test_a_destination_does_for_every_command(text: str) -> None:
    """Regression: a bisect refused all of them."""
    assert remote_host.ssh_argv(text)[-1] == DESTINATIONS[text][1]
    for host in (
        bisect_hosts.parse_host(f"{text},dir=/d", 2, "b"),
        *queue_hosts.parse_hosts([text]),
    ):
        assert (host.name, host.ssh, host.port) == DESTINATIONS[text]
        assert host.ltvm == "ltvm"


@pytest.mark.parametrize(
    "text",
    [
        "far:ssh=my_alias,port=22163,dir=/d,ltvm=/o/ltvm,vms=6,prefix=p",
        "far:,ssh=my_alias,,port=22163,dir=/d,ltvm=/o/ltvm,vms=6,prefix=p",
    ],
)
def test_the_named_form_is_as_it_was(text: str) -> None:
    """ssh= takes any destination the user's ssh knows."""
    for host in (
        bisect_hosts.parse_host(text, 2, "b"),
        *queue_hosts.parse_hosts([text]),
    ):
        assert (host.name, host.ssh, host.port) == ("far", "my_alias", 22163)
        assert (host.dir, host.ltvm) == ("/d", "/o/ltvm")
        assert (host.vms, host.prefix) == (6, "p")


@pytest.mark.parametrize("text", ["local:vms=3", "local,vms=3", "local:,vms=3"])
def test_this_host_has_its_options_either_way(text: str) -> None:
    for host in (
        bisect_hosts.parse_host(text, 2, "b"),
        *queue_hosts.parse_hosts([text]),
    ):
        assert not host.remote and host.vms == 3 and host.ltvm is None


def test_the_defaults_differ() -> None:
    """A bisect has its own; a queue leaves them to the host's ltvm."""
    b = bisect_hosts.parse_host("h,dir=/d", 2, "b")
    (q,) = queue_hosts.parse_hosts(["h"])
    assert (b.vms, b.clusters, b.prefix, b.dir) == (2, 1, "b", "/d")
    assert (q.vms, q.clusters, q.prefix, q.dir) == (0, 0, "", None)


def test_two_of_one_name_are_refused_in_a_bisect() -> None:
    with pytest.raises(ValueError, match="two hosts are named h; name them"):
        bisect_hosts.parse_hosts(["a@h,dir=/d", "b@h,dir=/d"], 2, "b")


def test_ssh_runs_as_the_user_behind_sudo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: `sudo ltvm` used root's key for a bisect and a queue."""
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_USER", "me")
    (host,) = queue_hosts.parse_hosts(["me@big1:2222"])
    create = remote_host.ssh_argv("me@big1:2222")
    user = ["sudo", "-n", "-H", "-u", "me", "--", "ssh"]
    for argv in (host.ssh_argv(), create):
        assert argv[: len(user)] == user
        assert "BatchMode=yes" in argv
        assert argv[argv.index("-p") + 1] == "2222"


def test_nothing_else_builds_an_ssh_to_a_host() -> None:
    package = Path(ltvm_pkg.__file__).parent
    found = {
        str(f.relative_to(package))
        for f in package.rglob("*.py")
        if '"BatchMode=yes"' in f.read_text()
    }
    # host_setup.py's goes into the podman machine on a Mac.
    assert found == {"remote_host.py", "host_setup.py"}
