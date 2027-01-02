"""`ltvm list`, `cluster list` and `cluster status` say the same about a VM.

Each worked it out for itself once: a node whose power was cut, or whose
guest QEMU had paused on a full disk, was "running" in one and "off" or
"io-error" in another, and one that was missing was "stopped".
"""

from __future__ import annotations

import argparse
import json
from typing import Any

import pytest

from ltvm_pkg import (
    lustre_mount,
    node_state,
    qemu_run,
    remote_host,
    suite_run,
    vm_cluster,
    vm_commands,
    vm_power,
    vm_state,
)
from ltvm_pkg.vm_state import ClusterInfo, VMInfo

# A node in each state: QEMU's run state (None: no QEMU), what the JSON of
# the cluster commands says, and what the text says.
HERE: dict[str, tuple[str | None, tuple[str, str | None], str]] = {
    "runs": ("running", ("up", None), "running"),
    "off": (vm_power.OFF, ("up", "off"), "off"),
    "full": ("io-error", ("up", "io-error"), "io-error"),
    "frozen": ("paused", ("up", "paused"), "paused"),
    "silent": ("", ("up", None), "running"),
    "down": (None, ("down", None), "stopped"),
    "gone": (None, ("missing", None), "missing"),
    "broken": (None, ("corrupt", None), "corrupt"),
}
# The same for nodes of another host: what `ltvm list` there says.
THERE: dict[str, tuple[dict[str, Any] | None, tuple[str, str | None], str]] = {
    "far-runs": ({"status": "running"}, ("up", None), "running"),
    "far-off": (
        {"status": "running", "paused": "off"},
        ("up", "off"),
        "off",
    ),
    "far-full": (
        {"status": "running", "paused": "io-error"},
        ("up", "io-error"),
        "io-error",
    ),
    "far-down": ({"status": "stopped"}, ("down", None), "stopped"),
    "far-broken": ({"status": "corrupt"}, ("corrupt", None), "corrupt"),
    "far-gone": (None, ("missing", None), "missing"),
    "no-answer": (None, ("unknown", None), "unknown"),
}
ALL = {**HERE, **THERE}

# conftest.py replaces it for every test.
_REQUIRE_UP = lustre_mount.require_up


@pytest.fixture
def nodes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cluster with a node in each state."""
    for name in HERE:
        if name != "gone":
            VMInfo(name=name, ip="192.0.2.1").save()
    info = vm_state.SOCKETS / "broken.info"
    info.write_text(info.read_text().replace("VCPUS=", "VCPUS=x"))
    for name in THERE:
        host = "h2" if name == "no-answer" else "h1"
        record = f"NAME={name}\nIP=192.0.2.2\n"
        monkeypatch.setattr(remote_host, "fetch_record", lambda *a, r=record: r)
        remote_host.mirror_record(host, name)
    ClusterInfo(
        name="c",
        nodes=[{"name": n, "roles": ["client"], "ip": "-"} for n in ALL],
    ).save()
    listed = [{"name": n, **said} for n, (said, _, _) in THERE.items() if said]
    monkeypatch.setattr(
        remote_host, "_host_vms", lambda h, *_: listed if h == "h1" else None
    )

    def runs(vm: VMInfo) -> bool:
        return HERE[vm.name][0] is not None

    monkeypatch.setattr(node_state, "is_running", runs)
    monkeypatch.setattr(qemu_run, "is_running", runs)
    monkeypatch.setattr(
        vm_commands, "run_state", lambda vm: HERE[vm.name][0] or None
    )


def _run(command: Any, capsys: pytest.CaptureFixture[str], **kw: Any) -> str:
    command(argparse.Namespace(**kw))
    return capsys.readouterr().out


def test_the_three_commands_agree(
    nodes: None, capsys: pytest.CaptureFixture[str]
) -> None:
    text = _run(vm_cluster.cmd_cluster_status, capsys, name="c")
    rows = {r.split()[0]: r for r in text.splitlines() if r.startswith("  ")}
    status = {name: rows[name].split()[2] for name in ALL}
    assert status == {name: shown for name, (_, _, shown) in ALL.items()}

    (line,) = _run(vm_cluster.cmd_cluster_list, capsys).splitlines()
    for name, (_, (state, paused), _) in ALL.items():
        assert f" {name}(client,{paused or state})" in line

    text = _run(vm_commands.cmd_list, capsys, json=False)
    words = [row.split() for row in text.splitlines()]
    listed = {w[0]: w[2] for w in words if w[0] in HERE}
    for name, (_, _, shown) in HERE.items():
        assert listed.get(name, "missing") == shown


def test_the_json(nodes: None, capsys: pytest.CaptureFixture[str]) -> None:
    want = {name: states for name, (_, states, _) in ALL.items()}
    doc = json.loads(
        _run(vm_cluster.cmd_cluster_status, capsys, name="c", json=True)
    )
    assert {n["name"]: (n["state"], n["paused"]) for n in doc["nodes"]} == want
    doc = json.loads(_run(vm_cluster.cmd_cluster_list, capsys, json=True))
    (cluster,) = doc["clusters"]
    assert {
        n["name"]: (n["state"], n["paused"]) for n in cluster["nodes"]
    } == want
    doc = json.loads(_run(vm_commands.cmd_list, capsys, json=True))
    status = {"up": "running", "down": "stopped", "corrupt": "corrupt"}
    assert {v["name"]: (v["status"], v.get("paused")) for v in doc["vms"]} == {
        name: (status[state], paused)
        for name, (_, (state, paused), _) in HERE.items()
        if state != "missing"
    }


def test_a_node_without_power_still_has_its_qemu(nodes: None) -> None:
    """A suite cuts a server's power itself, and is not ended for that.
    One whose host gives no answer, or whose record there is damaged, may
    still run."""
    down = suite_run.nodes_down([n for n in ALL if n != "broken"])
    assert down == ["down", "gone", "far-down", "far-gone"]


def test_what_a_suite_or_a_mount_needs(
    nodes: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Nothing starts on a node that is down, nor on one that may be."""
    monkeypatch.setattr(lustre_mount, "require_up", _REQUIRE_UP)
    t = suite_run.resolve_target("c")
    with pytest.raises(SystemExit) as e:
        suite_run.require_free(t, "sanity", [])
    assert e.value.code == vm_state.EXIT_UNREACHABLE
    want = [n for n, (_, (state, _), _) in ALL.items() if state != "up"]
    err = capsys.readouterr().err
    assert f"not running: {', '.join(want)}\n" in err
    assert "ltvm cluster start c" in err
    t.nodes = ["runs", "off"]
    with pytest.raises(SystemExit):
        suite_run.require_free(t, "sanity", [])
    assert "ltvm vm power off on" in capsys.readouterr().err
