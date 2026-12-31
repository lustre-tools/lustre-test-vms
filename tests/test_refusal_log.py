"""refusals.jsonl: what this host refused or kept waiting."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ltvm_pkg import (
    admission,
    host_memory,
    mem_packing,
    mem_watch,
    refusal_log,
    vm_cluster,
)
from ltvm_pkg.vm_state import ClusterNode, VMInfo


def _entries() -> list[dict[str, Any]]:
    try:
        return [
            json.loads(x) for x in refusal_log.path().read_text().splitlines()
        ]
    except FileNotFoundError:
        return []


def _full(monkeypatch: pytest.MonkeyPatch, times: int) -> None:
    """No room the first *times* it is asked."""
    left = [times]

    def shortfall(*_a: Any, **_k: Any) -> admission._Shortfall | None:
        left[0] -= 1
        return (
            admission._Shortfall("no room\n  why", True)
            if left[0] >= 0
            else None
        )

    monkeypatch.setattr(admission, "_memory_shortfall", shortfall)
    monkeypatch.setattr(admission, "_cpu_shortfall", lambda *a, **k: None)
    monkeypatch.setattr(admission, "_share_shortfall", lambda *a, **k: None)
    monkeypatch.setattr(admission, "_MEMORY_POLL_SECONDS", 0.01)


VMS = [
    VMInfo(name="a", ip="", mem=2048, owner_id="me"),
    VMInfo(name="b", ip="", mem=1024, owner_id="me"),
]


def test_a_refusal_is_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    _full(monkeypatch, 1)
    me = VMInfo(name="up", ip="", mem=3072, pid=os.getpid())
    monkeypatch.setattr(admission, "_memory_vms", lambda: [me])
    with pytest.raises(SystemExit):
        admission._admit(VMS, lambda _: None)
    [e] = _entries()
    assert (e["vms"], e["mem_mb"], e["owner"]) == (["a", "b"], 3072, "me")
    assert (e["reason"], e["message"]) == ("memory", "no room\n  why")
    assert (e["waited_s"], e["started"]) == (0, False)
    [g] = e["running"]
    assert (g["name"], g["mem_mb"]) == ("up", 3072)
    assert set(g) == {
        "name",
        "mem_mb",
        "held_mb",
        "swapped_mb",
        "age_s",
        "cpu_s",
    }
    assert refusal_log.path().stat().st_mode & 0o777 == 0o666


@pytest.mark.parametrize(("least", "logged"), [(60, 0), (0, 1)])
def test_only_a_long_wait_that_started_is(
    monkeypatch: pytest.MonkeyPatch, least: int, logged: int
) -> None:
    _full(monkeypatch, 2)
    monkeypatch.setattr(refusal_log, "LONG_WAIT_S", least)
    assert admission._admit(VMS, lambda _: "up", wait_seconds=30) == "up"
    assert [e["started"] for e in _entries()] == [True] * logged


def test_one_let_in_at_once_is_not(monkeypatch: pytest.MonkeyPatch) -> None:
    _full(monkeypatch, 0)
    monkeypatch.setattr(refusal_log, "LONG_WAIT_S", 0)
    admission._admit(VMS, lambda _: None)
    assert _entries() == []


def test_a_queues_guests_are_not(monkeypatch: pytest.MonkeyPatch) -> None:
    _full(monkeypatch, 1)
    packing = mem_packing.Packing(0.5, 4.0, 5.0, mode="pooled")
    monkeypatch.setattr(mem_packing, "settings", lambda: packing)
    monkeypatch.setattr(mem_watch, "evictable", lambda *a, **k: True)
    with pytest.raises(SystemExit):
        admission._admit(VMS, lambda _: None)
    assert _entries() == []


def test_a_cluster_refused_before_its_nodes_are_made(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    budget = host_memory.MemoryBudget(8192, "host", 1024, 1.0)
    monkeypatch.setattr(host_memory, "guest_memory_budget", lambda: budget)
    monkeypatch.setattr(admission, "running_vm_memory", lambda **k: [])
    nodes = [ClusterNode(name=n, roles=["client"]) for n in ("c1", "c2")]
    with pytest.raises(SystemExit):
        vm_cluster._require_cluster_memory(
            nodes, 4096, {}, None, 0, owner_id="me"
        )
    [e] = _entries()
    assert (e["vms"], e["mem_mb"], e["owner"]) == (["c1", "c2"], 8192, "me")
    assert "for the cluster's 2 nodes" in e["message"]


def test_a_file_it_cannot_write_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for bad in (tmp_path / "none" / "log", tmp_path):
        with patch.object(refusal_log, "path", return_value=bad):
            refusal_log.note(["a"], 1, None, "memory", "no")
    # Nor does it follow a link somebody planted.
    target = tmp_path / "target"
    target.write_text("")
    (tmp_path / "link").symlink_to(target)
    with patch.object(refusal_log, "path", return_value=tmp_path / "link"):
        refusal_log.note(["a"], 1, None, "memory", "no")
    assert target.read_text() == ""


def test_the_older_half_goes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(refusal_log, "MAX_BYTES", 4000)
    monkeypatch.setattr(refusal_log, "_running", list)
    for i in range(200):
        refusal_log.note([f"v{i}"], 1, None, "memory", "no")
    names = [e["vms"][0] for e in _entries()]
    last = len(names)
    assert names == [f"v{i}" for i in range(200 - last, 200)]
    assert 10 < last < 100
    assert refusal_log.path().stat().st_size < 4400
