"""The one reader of /etc/ltvm.conf, and every module that uses it."""

from __future__ import annotations

import configparser
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    build_budget,
    build_timeout,
    disk_floor,
    guest_reclaim,
    host_cpufreq,
    host_dump,
    host_ksm,
    host_memory,
    l3_bind,
    mem_packing,
    page_reporting,
    qemu_run,
    queue_share,
    shmrdma,
    site_config,
    storage,
    target_config,
    telemetry,
    vcpu_pin,
    vm_state,
    whpx,
)

REPO = Path(__file__).resolve().parent.parent

# A Latin-1 e acute, in a comment.
NOT_UTF8 = b"# caf\xe9\n[host]\nksm = leave\n"
NOT_INI = b"no section header\n"

# reader: whether it says on stderr that it ignores the file.
READERS: dict[str, tuple[Callable[[], Any], bool]] = {
    "build_budget": (build_budget.settings, True),
    "build_timeout": (lambda: build_timeout.seconds(7), True),
    "disk_floor": (disk_floor.site_floor, True),
    "guest_reclaim": (guest_reclaim.site_default, False),
    "host_cpufreq": (lambda: bool(host_cpufreq.left_alone()), False),
    "host_dump": (host_dump.site_kdump, False),
    "host_ksm": (lambda: bool(host_ksm.left_alone()), False),
    "l3_bind": (l3_bind.site_default, False),
    "mem_packing": (mem_packing.settings, True),
    "page_reporting": (page_reporting.site_default, False),
    "qemu_run_clock": (
        lambda: qemu_run._host_setting("clock", ("auto", "kvm-clock")),
        True,
    ),
    "qemu_run_overcommit": (host_memory._memory_overcommit, True),
    "qemu_run_reserve": (
        lambda: host_memory._memory_reserve(65536, pooled=False),
        True,
    ),
    "qemu_run_vhost_net": (qemu_run.vhost_net_setting, True),
    "queue_share": (queue_share.configured_dir, False),
    "shmrdma": (shmrdma.daemon_nodes, False),
    "storage": (lambda: storage.configured("hot"), True),
    "target_config": (target_config.local_target_dirs, True),
    "telemetry_disabled": (telemetry._site_disabled, False),
    "telemetry_settings": (telemetry._site_settings, False),
    "vcpu_pin": (vcpu_pin.site_default, False),
    "vm_state": (vm_state.default_disk_cache, True),
    "whpx": (whpx.site_default, False),
}


@pytest.fixture
def conf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    site = tmp_path / "ltvm.conf"
    monkeypatch.setenv("LTVM_SITE_CONFIG", str(site))
    for name in (
        "LTVM_VHOST_NET",
        "LTVM_SHMRDMAD_NODES",
        build_timeout.ENV,
        queue_share.REGISTRY_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(mem_packing, "is_macos", lambda: False)
    # Each warning is given once per process.
    monkeypatch.setattr(host_memory, "_site_config_warned", set())
    monkeypatch.setattr(qemu_run, "_host_settings_warned", set())
    return site


@pytest.mark.parametrize("name", READERS)
def test_a_non_utf8_byte_counts_as_a_file_that_does_not_parse(
    name: str, conf: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    reader, warns = READERS[name]
    conf.write_bytes(NOT_INI)
    unparsable = reader()
    assert bool(capsys.readouterr().err) is warns

    conf.write_bytes(NOT_UTF8)
    assert reader() == unparsable
    err = capsys.readouterr().err
    assert ("can't decode byte 0xe9" in err) is warns
    assert err.count("warning: ") == int(warns)

    assert reader() == unparsable
    assert capsys.readouterr().err == ""


def test_ltvm_starts_with_a_non_utf8_byte(conf: Path) -> None:
    conf.write_bytes(NOT_UTF8)
    r = subprocess.run(
        [sys.executable, str(REPO / "ltvm"), "--help"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0, r.stderr
    assert "usage: ltvm" in r.stdout
    assert "Traceback" not in r.stderr


def test_no_module_reads_the_file_itself() -> None:
    """A copy of the reader brings the decode error back."""
    own = re.compile(r"\bparser\.read(_file|_string)?\(")
    found = [
        p.relative_to(REPO).as_posix()
        for p in [REPO / "ltvm", *(REPO / "ltvm_pkg").rglob("*.py")]
        if own.search(p.read_text())
    ]
    assert found == ["ltvm_pkg/site_config.py"]


class TestLoad:
    def test_a_missing_file_is_empty(self, conf: Path) -> None:
        assert site_config.load().sections() == []

    @pytest.mark.parametrize("strict", [False, True])
    def test_errors_are_configparser_errors(
        self, conf: Path, strict: bool
    ) -> None:
        for bad in (NOT_UTF8, NOT_INI):
            conf.write_bytes(bad)
            with pytest.raises(configparser.Error):
                site_config.load(strict=strict)

    def test_strict_raises_on_a_missing_file(self, conf: Path) -> None:
        with pytest.raises(FileNotFoundError):
            site_config.load(strict=True)

    def test_interpolation(self, conf: Path) -> None:
        conf.write_text("[build]\nreserve = 10%\n")
        raw = site_config.load(interpolation=False)
        assert raw.get("build", "reserve") == "10%"
        with pytest.raises(configparser.InterpolationError):
            site_config.load().get("build", "reserve")
