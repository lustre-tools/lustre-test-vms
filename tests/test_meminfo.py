"""meminfo: the one reader of what memory the host has."""

from __future__ import annotations

from pathlib import Path

import pytest

import ltvm_pkg
from ltvm_pkg import mac_host, meminfo, telemetry


def test_what_cannot_be_read_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = tmp_path / "meminfo"
    monkeypatch.setattr(meminfo, "MEMINFO", file)
    monkeypatch.setattr("platform.system", lambda: "Linux")
    assert meminfo.total() is None and telemetry._ram_gb() is None
    file.write_text("MemTotal: many kB\nMemTotalled: 1 kB\n")
    assert meminfo.total() is None
    file.write_text("MemTotalled: 1 kB\nMemTotal: 16700000 kB\n")
    assert meminfo.total() == 16700000 * 1024
    assert telemetry._ram_gb() == 15


def test_a_mac_has_only_a_total(monkeypatch: pytest.MonkeyPatch) -> None:
    def sysctl(name: str) -> int:
        assert name == "hw.memsize"
        return 24 << 30

    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr(mac_host, "sysctl_int", sysctl)
    assert telemetry._ram_gb() == 24


def test_nothing_else_reads_it() -> None:
    """Eight modules read /proc/meminfo by themselves, and two worked out
    what a cgroup's limit leaves, each its own way."""
    package = Path(ltvm_pkg.__file__).parent
    files = {
        str(f.relative_to(package)): f.read_text()
        for f in package.rglob("*.py")
    }

    def naming(*words: str) -> set[str]:
        return {f for f, t in files.items() if any(w in t for w in words)}

    # Not deploy.py, which asks a guest, nor l3_bind.py, which reads what
    # each NUMA node has.
    assert naming('"/proc/meminfo"', '"hw.memsize"') == {"meminfo.py"}
    # mem_pool.py reads what one guest's scope holds.
    assert naming('"memory.max"') == {"host_memory.py", "mem_pool.py"}
