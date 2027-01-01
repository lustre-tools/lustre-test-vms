"""sizes: the one reader of sizes, and what each setting makes of them."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import ltvm_pkg
from ltvm_pkg import (
    build_budget,
    deploy,
    disk_floor,
    fork_cache,
    host_memory,
    mem_packing,
    meminfo,
    p2pmem,
    queue_command,
    site_config,
    sizes,
    suite_shape,
    vm_commands,
)
from tests.test_suite_queue_cluster import _config

M = 1 << 20
G = 1 << 30


def _shape_disk(text: str) -> int:
    shape = suite_shape.parse(f"single:disk={text}", {})
    return suite_shape._disk_bytes(shape["disk"])


def _queue_root(text: str) -> str | None:
    return queue_command._root_size_arg(text)


# What each option made of a text before there was one reader, and has
# to go on making of it.
TAKEN: list[tuple[Callable[[str], Any], dict[str, int]]] = [
    (
        vm_commands._parse_disk_size,
        {"500M": 500 * M, " 2g ": 2 * G, "5 G": 5 * G, "+5G": 5 * G}
        | {"1_000M": 1000 * M, "64M": 64 * M, "100G": 100 * G},
    ),
    (vm_commands._parse_root_size, {"1G": G, "4096m": 4 * G}),
    (vm_commands.parse_nvme_size, {"64M": 64 * M, "2G": 2 * G}),
    (_shape_disk, {"3G": 3 * G, "3g": 3 * G, "500M": 500 * M}),
    (
        disk_floor.parse_size,
        {"15": 15 * G, "0": 0, "15G": 15 * G, "500M": 500 * M, "1T": 1024 * G}
        | {"1.5": 3 * G // 2, "1.5 GiB": 3 * G // 2, "15gb": 15 * G}
        | {"512K": M // 2, "15B": 15 * G},
    ),
    (
        lambda text: p2pmem.parse(text).size_mb,
        {"64": 64, "64M": 64, "1G": 1024, "1g": 1024},
    ),
    (
        lambda text: deploy.zfs_arc_max_bytes(8192, text),
        {"768": 768 * M, "768M": 768 * M, "1g": G, "1GiB": G, "65536K": 64 * M}
        | {"768B": 768 * M, "25%": 2 * G},
    ),
]


@pytest.mark.parametrize(
    "read,text,want",
    [
        (read, text, want)
        for read, table in TAKEN
        for text, want in table.items()
    ],
)
def test_an_option_keeps_what_it_took(
    read: Callable[[str], Any], text: str, want: int
) -> None:
    assert read(text) == want


@pytest.mark.parametrize(
    "read", [read for read, _ in TAKEN] + [_queue_root, sizes.parse]
)
@pytest.mark.parametrize("text", ["lots", "-5G", "5X", "5GG", "1,5G", "G"])
def test_every_option_refuses_the_same_nonsense(
    read: Callable[[str], Any], text: str
) -> None:
    with pytest.raises((SystemExit, ValueError)):
        read(text)


@pytest.mark.parametrize("text", ["16GB", "16GiB", "16 gib", "16384M", "16.0G"])
def test_every_option_takes_the_same_spellings(text: str) -> None:
    """Each took its own: 16GB was good for --disk-floor only."""
    want = 16 * G
    assert vm_commands._parse_disk_size(text) == want
    assert vm_commands._parse_root_size(text) == want
    assert vm_commands.parse_nvme_size(text) == want
    assert _shape_disk(text) == want
    assert disk_floor.parse_size(text) == want
    assert p2pmem.parse(text).size_mb == want // M
    assert deploy.zfs_arc_max_bytes(32768, text) == want
    assert sizes.mib(text, None) == want // M
    assert _queue_root(text) == text


@pytest.mark.parametrize("text", ["500", "500B"])
def test_a_disk_wants_a_unit(text: str) -> None:
    for read in (vm_commands._parse_disk_size, _shape_disk, _queue_root):
        with pytest.raises((SystemExit, ValueError)):
            read(text)


def test_a_lone_b_is_no_unit_where_it_was_none() -> None:
    with pytest.raises(sizes.SizeError):
        sizes.mib("1073741824B", 1000)
    with pytest.raises(p2pmem.P2PMemError):
        p2pmem.parse("64B")


def test_a_disk_is_whole_mib() -> None:
    """QEMU wants whole sectors, and the plan, the fork template and
    `ltvm create` one number for the same text."""
    want = 1126 * M
    assert vm_commands._parse_disk_size("1.1G") == want
    assert _shape_disk("1.1G") == want
    assert disk_floor.disk_size({"disk": "1.1G"}) == want


@pytest.mark.parametrize(
    "text,total,want",
    [
        ("4096", None, 4096),
        ("256M", None, 256),
        ("1.5", None, 1),
        ("6G", None, 6144),
        ("1.5 gib", None, 1536),
        ("40%", 1000, 400),
        ("12.5 %", 1000, 125),
    ],
)
def test_mib(text: str, total: int | None, want: int) -> None:
    assert sizes.mib(text, total) == want


def test_a_share_of_an_unknown_total_is_refused() -> None:
    with pytest.raises(sizes.SizeError):
        sizes.mib("10%", None)


# A site file as people have them, and what its lines meant before.
SITE = """\
[storage]
vm_free_floor = 40

[memory]
packing = pooled
reserve = 6144
packing_soft = 12.5%
packing_hard = 2Gi
packing_kill = 1024

[build]
reserve = 1.5G
"""


def test_a_site_file_means_what_it_did(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    conf = tmp_path / "ltvm.conf"
    conf.write_text(SITE)
    monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))
    monkeypatch.setattr(meminfo, "total", lambda: 64000 << 20)
    parser = site_config.load()

    assert disk_floor.floor_of({}) == 40 * G
    assert host_memory._memory_reserve(64000, True) == 6144
    assert [
        mem_packing._size(parser, f"packing_{line}")
        for line in ("soft", "hard", "kill", "unset")
    ] == [8000, 2048, 1024, 0]
    assert build_budget.settings().reserve_mb == 1536
    assert "ignoring" not in capsys.readouterr().err


def test_the_fork_cache_limit_is_gib(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LTVM_FORK_CACHE_LIMIT", "40")
    assert fork_cache.Cache(tmp_path).limit == 40 * G


class TestRootSizeOfAQueue:
    """It went to `ltvm create` unchecked, so each create of the queue
    failed in turn."""

    def test_refused_up_front(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            _config(tmp_path, root_size="16")
        assert "--root-size: '16' is not a size" in capsys.readouterr().err

    def test_refused_as_a_create_option(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            _config(tmp_path, create_opt=["--root-size=512M"])
        assert "below the minimum of 1G" in capsys.readouterr().err

    @pytest.mark.parametrize("text", [None, "", "20G", "4096m"])
    def test_what_create_takes_goes_on_as_written(
        self, text: str | None, tmp_path: Path
    ) -> None:
        assert _config(tmp_path, root_size=text)["root_size"] == text


def test_no_module_reads_sizes_by_itself() -> None:
    """Ten did, and 16GB, 1.5G and 1T were each good for some of them.

    ltsh_checks does the sums of Lustre's shell test framework, which
    overflow as bash does; build_volumes reads podman's powers of 1000;
    and suite_shape's pattern only splits a need into words.
    """
    units = re.compile(
        r"\[[kmgt]{2,}\]|KMGT|[\"']G[\"']: *(?:1 *<<|GIB|1024|2 *\*\*)",
        re.IGNORECASE,
    )
    package = Path(ltvm_pkg.__file__).parent
    readers = {
        str(f.relative_to(package))
        for f in package.rglob("*.py")
        if units.search(f.read_text())
    }
    assert readers == {
        "sizes.py",
        "ltsh_checks.py",
        "build_volumes.py",
        "suite_shape.py",
    }
