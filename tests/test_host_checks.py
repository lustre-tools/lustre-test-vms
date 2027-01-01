"""host_checks: one list for `ltvm doctor` and `ltvm install --verify`."""

from __future__ import annotations

import ast
import re
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    host_checks,
    host_cpufreq,
    host_ksm,
    host_map_count,
    host_setup,
    host_uninstall,
    kernel_setting,
    meminfo,
    vhost_net,
)
from ltvm_pkg.findings import ADVICE, FACT, ISSUE, settle

NET = "192.168.100"


def _levels(key: str, data: dict[str, Any]) -> set[str]:
    return {f.level for f in host_checks.CHECKS[key].say(data)}


@pytest.fixture
def linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_checks, "is_macos", lambda: False)
    monkeypatch.setattr(host_setup, "_host_qemu_arch", lambda: "x86_64")


# ---- the list is complete ----

# What install does, and the check that says whether it is there.  A step
# without one says why.
STEPS = {
    "install_qemu": "qemu",
    "setup_network": "bridge",
    "_start_ltvm_dnsmasq": "dnsmasq",
    "host_firewall.trust_bridge": "firewall",
    "_setup_shared_vm_dirs": "unprivileged_vms",
    "_setup_bridge_helper": "unprivileged_vms",
    "_setup_subids": "subids",
    "_setup_vhost_net": "vhost_net",
    "setup_ssh": "ssh",
    "_install_ltvm_launcher": "ltvm",
    "_install_completion": "completion",
    "_record_host_setup": "host_setup",
    "install_qemu_macos": "macos_qemu",
    "install_socket_vmnet_macos": "socket_vmnet",
    "install_socket_vmnet_launchd_macos": "socket_vmnet",
    "install_dnsmasq_macos": "dnsmasq",
    "install_podman_macos": "podman",
    "_setup_shared_vm_dirs_macos": "unprivileged_vms",
    # Each of KERNEL_SETTINGS, whose keys are in the list.
    "kernel_setting.install": "ksm",
}
NOT_IN_THE_LIST = {
    "install_scripts": "its steps are listed themselves",
    "_setup_host_nics": "host_nics.doctor says it, a line for each NIC",
    "vm_claim.ensure_claims_dir": "doctor's _check_claims, by what it holds",
    "_install_sudoers_fragment": "only root can read it",
    "_label_hosts_dir": "without it dnsmasq does not start, which is checked",
    "install_image_tools_macos": "the builds that use them name them",
    "install_sshpass_macos": "ssh to a VM names it",
    "install_dnsmasq_reload_macos": "a part of the dnsmasq job",
}


def _steps() -> set[str]:
    tree = ast.parse(Path(host_setup.__file__).read_text())
    found = set()
    for fn in tree.body:
        if isinstance(fn, ast.FunctionDef) and fn.name in (
            "run_setup",
            "_run_setup_macos",
            "setup_network",
            "install_scripts",
        ):
            for n in ast.walk(fn):
                if isinstance(n, ast.Call):
                    found.add(ast.unparse(n.func))
    what = r"(\w+\.)?_?(install|setup|start|trust|ensure|record|label)(_\w+)?"
    return {name for name in found if re.fullmatch(what, name)}


def test_every_install_step_has_a_check() -> None:
    """doctor and install --verify had a list each.  A step got into one,
    both or none, and doctor said "no issues found" without a bridge."""
    assert _steps() == STEPS.keys() | NOT_IN_THE_LIST.keys()
    assert set(STEPS.values()) <= host_checks.CHECKS.keys()


# ---- what is an issue ----


@pytest.mark.parametrize(
    ("key", "data"),
    [
        ("qemu", {"installed": False, "version": None}),
        ("kvm", {"available": False}),
        ("bridge", {"up": False, "address": None, "problem": "not found"}),
        ("dnsmasq", {"running": False}),
        ("firewall", {"active": "ufw", "trusted": False}),
        ("podman", {"installed": False, "version": None}),
        ("subids", {"user": "alice", "missing": ["subuid"]}),
        (
            "unprivileged_vms",
            {"ready": False, "helper": None, "problems": ["x"], "set_up": True},
        ),
    ],
)
def test_without_it_vms_or_builds_do_not_work(
    linux: None, key: str, data: dict[str, Any]
) -> None:
    assert _levels(key, data) == {ISSUE}


# A host that an ltvm of a year ago set up: no KSM, governor, vhost-net
# or map count step yet, the host's own dnsmasq, VMs through sudo.
OLDER = {
    "host_setup": {
        "recorded": 3,
        "current": 15,
        "stale": True,
        "path": "/var/lib/ltvm/host-setup.json",
        "installed_copy": True,
    },
    "dnsmasq": {
        "running": True,
        "service": "dnsmasq.service",
        "legacy": True,
    },
    "nat": {"masquerade": None, "subnet": NET},
    "ssh": {"configured": None, "reason": "cannot read it"},
    "vhost_net": {
        "note": None,
        "problems": ["the vhost_net module is not loaded"],
        "access": None,
        "closed_to_user": False,
    },
    "cpufreq": {
        "problems": ["slow"],
        "left_alone": None,
        "notes": [],
        "can_fix": True,
    },
    "ksm": {
        "problems": ["off"],
        "left_alone": None,
        "notes": [],
        "can_fix": True,
    },
    "max_map_count": {
        "problems": ["low"],
        "left_alone": None,
        "notes": [],
        "can_fix": True,
    },
    "unprivileged_vms": {
        "ready": False,
        "helper": None,
        "problems": ["no bridge helper"],
        "set_up": False,
    },
    "completion": {"bash": {"status": "missing", "path": "/b", "detail": ""}},
    "skills": {
        "blocked": {},
        "missing": {"/h/.claude": ["ltvm"]},
        "root": "/r",
        "home": None,
    },
    "export_tools": {"missing": ["missing host tool: parted"], "note": None},
}


@pytest.fixture
def older(linux: None, monkeypatch: pytest.MonkeyPatch) -> None:
    def look(data: dict[str, Any]) -> Callable[[str], dict[str, Any]]:
        return lambda _subnet: data

    monkeypatch.setattr(
        host_checks,
        "CHECKS",
        {
            k: replace(c, look=look(OLDER[k])) if k in OLDER else c
            for k, c in host_checks.CHECKS.items()
        },
    )


def test_a_host_an_older_ltvm_set_up_has_no_issue(
    older: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its VMs run.  What newer installs add is advice, as scripts stop
    on doctor's exit code."""
    found = list(host_checks.findings(host_checks.Host(NET)))
    assert [f.lines for f in found if f.level == ISSUE] == []
    advised = {f.lines[0].split(":")[0] for f in found if f.level == ADVICE}
    assert {"slow", "off", "low", "vhost-net"} <= advised

    results = host_checks.verify(NET)
    assert results["all_ok"] is True
    host_checks.print_verify(results)
    assert "All checks passed." in capsys.readouterr().out


# ---- install --verify ----

# The keys of `install --verify --json` on Linux before doctor and it
# had one list.
KEYS: dict[str, set[str]] = {
    "qemu": {"installed", "version", "path"},
    "qemu_aarch64": {"installed", "version"},
    "kvm": {"available"},
    "bridge": {"up", "address"},
    "dnsmasq": {"running", "service"},
    "firewall": {"active", "trusted"},
    "nat": {"masquerade", "subnet"},
    "ssh": {"configured"},
    "ltvm": {"installed", "path"},
    "podman": {"installed", "version"},
    "zstd": {"installed", "version"},
    "completion": set(),
    "unprivileged_vms": {"ready", "helper", "problems"},
}


def test_verify_keeps_its_keys(
    linux: None,
    real_host_checks: Callable[..., None],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_host_checks(*KEYS)
    no = type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})
    monkeypatch.setattr(host_setup, "_run_quiet", lambda *a, **k: no)
    monkeypatch.setattr(
        "ltvm_pkg.host_firewall.status",
        lambda: {"active": None, "trusted": True},
    )
    monkeypatch.setattr(host_checks, "ROOT_SSH_CONFIG", str(tmp_path / "no"))
    monkeypatch.setattr(host_checks, "PROC_UDP", tmp_path / "no")
    results = host_checks.verify(NET)
    assert isinstance(results["all_ok"], bool)
    for key, parts in KEYS.items():
        assert parts <= results[key].keys(), key


# What the checks that verify asks call, and how each fails where the tool
# or the right to look is missing.
@pytest.mark.parametrize(
    ("what", "error", "unknown", "passes"),
    [
        (
            "host_setup._run_quiet",
            FileNotFoundError(2, "No such file or directory", "ip"),
            {"bridge"},
            False,
        ),
        ("getpass.getuser", KeyError("uid not found: 1234"), {"subids"}, True),
        ("skills.link_status", PermissionError("skills"), {"skills"}, True),
    ],
)
def test_a_check_that_cannot_look_does_not_stop_the_others(
    linux: None,
    real_host_checks: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    what: str,
    error: Exception,
    unknown: set[str],
    passes: bool,
) -> None:
    def fail(*a: object, **k: object) -> None:
        raise error

    real_host_checks(*unknown)
    monkeypatch.setattr(host_checks.sys, "platform", "linux")
    monkeypatch.setattr(host_checks.os, "getuid", lambda: 1234)
    monkeypatch.setattr(host_checks.shutil, "which", lambda t: f"/bin/{t}")
    monkeypatch.setattr(
        what if what.startswith("getpass") else f"ltvm_pkg.{what}", fail
    )
    results = host_checks.verify(NET)
    assert {k for k in KEYS if k not in results} == set()
    assert {
        k for k, v in results.items() if k != "all_ok" and "error" in v
    } == (unknown)
    assert results["all_ok"] is passes
    host_checks.print_verify(results)
    said = capsys.readouterr().out
    levels = set()
    for f in host_checks.findings(host_checks.Host(NET)):
        if f.lines[0].startswith("could not check "):
            assert f.lines[0] in said and type(error).__name__ in f.lines[0]
            levels.add(f.level)
    assert levels == {ADVICE if passes else ISSUE}


def test_verify_without_the_ip_command(monkeypatch: pytest.MonkeyPatch) -> None:
    """The subnet is asked for before the first check."""

    def no_ip(*a: object, **k: object) -> None:
        raise FileNotFoundError(2, "No such file or directory", "ip")

    monkeypatch.setattr(host_setup, "_run_quiet", no_ip)
    monkeypatch.setattr(host_setup, "_recorded_subnet", lambda: "192.168.201")
    assert host_setup.choose_subnet(None) == "192.168.201"


@pytest.mark.parametrize("loaded", [True, False])
def test_a_mac_passes_without_its_dnsmasq_job(
    monkeypatch: pytest.MonkeyPatch,
    real_host_checks: Callable[..., None],
    capsys: pytest.CaptureFixture[str],
    loaded: bool,
) -> None:
    """VMs run there without names, and verify has never asked."""
    monkeypatch.setattr(host_checks, "is_macos", lambda: True)
    monkeypatch.setattr(host_setup, "_host_qemu_arch", lambda: "aarch64")
    monkeypatch.setattr(host_setup, "_dnsmasq_daemon_loaded", lambda: loaded)
    real_host_checks("kvm", "bridge", "dnsmasq", "nat", "ssh")
    results = host_checks.verify(NET)
    for key in ("bridge", "dnsmasq", "nat", "ssh"):
        assert results[key]["note"] == "not required on macOS"
    assert results["dnsmasq"]["running"] is results["all_ok"] is True
    host_checks.print_verify(results)
    said = capsys.readouterr().out
    assert ("VMs do not find each other by name" in said) is not loaded


@pytest.mark.parametrize(
    ("key", "data"),
    [
        ("nat", {"masquerade": False, "subnet": NET}),
        ("ssh", {"configured": False}),
        ("ltvm", {"installed": False, "path": None}),
        ("zstd", {"installed": False, "version": None}),
    ],
)
def test_verify_still_fails_for_what_is_advice_to_doctor(
    linux: None, monkeypatch: pytest.MonkeyPatch, key: str, data: dict[str, Any]
) -> None:
    """It answers "is all of the install there", and doctor "do VMs
    run"."""
    checks = dict(host_checks.CHECKS)
    checks[key] = replace(checks[key], look=lambda _subnet: data)
    monkeypatch.setattr(host_checks, "CHECKS", checks)
    assert _levels(key, data) == {ADVICE}
    assert host_checks.verify(NET)["all_ok"] is False


def test_a_check_that_fails_verify_is_one_that_always_did(
    linux: None,
) -> None:
    required = {k for k, c in host_checks.CHECKS.items() if c.required}
    always = set(KEYS) - {"completion", "unprivileged_vms"}
    assert required == always | {"socket_vmnet"}


@pytest.mark.parametrize(
    ("env", "whpx_problem", "level"),
    [
        ({}, None, ISSUE),
        ({"LTVM_FORCE_TCG": "1"}, None, FACT),
        ({"LTVM_BACKEND": "whpx"}, None, FACT),
        ({"LTVM_BACKEND": "whpx"}, "needs WSL2", ISSUE),
    ],
)
def test_kvm_is_needed_where_vms_would_use_it(
    linux: None,
    real_host_checks: Callable[..., None],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    whpx_problem: str | None,
    level: str,
) -> None:
    """ "available" in the JSON is whether the host has it, needed or not."""
    real_host_checks("kvm")
    monkeypatch.setattr("platform.machine", lambda: "x86_64")
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("ltvm_pkg.whpx.host_problem", lambda: whpx_problem)
    for name in ("LTVM_FORCE_TCG", "LTVM_BACKEND"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(host_checks, "Path", lambda p: tmp_path / "none")
    results = host_checks.verify(NET)
    assert results["kvm"]["available"] is False
    assert _levels("kvm", results["kvm"]) == {level}
    assert results["all_ok"] is (level == FACT)


IP = "5: fcbr0: <{flags}> mtu 1500 state DOWN\n    link/ether 02:00\n"
INET = "    inet {addr} scope global fcbr0\n"


@pytest.mark.parametrize(
    ("flags", "addresses", "problem"),
    [
        ("BROADCAST,MULTICAST,UP,LOWER_UP", ["192.168.100.1/24"], None),
        # no VM runs, and another address is there too
        ("NO-CARRIER,UP", ["10.0.0.1/24", "192.168.100.1/24"], None),
        ("BROADCAST,MULTICAST", ["192.168.100.1/24"], "is down"),
        ("UP,LOWER_UP", [], "lacks 192.168.100.1"),
        ("UP", ["192.168.100.10/24"], "lacks 192.168.100.1"),
    ],
)
def test_a_bridge_that_vms_cannot_use(
    linux: None,
    monkeypatch: pytest.MonkeyPatch,
    real_host_checks: Callable[..., None],
    flags: str,
    addresses: list[str],
    problem: str | None,
) -> None:
    """Regression: "fcbr0 at None", and a bridge that was down was fine."""
    real_host_checks("bridge")
    said = IP.format(flags=flags)
    said += "".join(INET.format(addr=a) for a in addresses)

    def ip(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        # With -4 it says nothing of an interface without an address.
        out = "" if "-4" in cmd and not addresses else said
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(host_setup, "_run_quiet", ip)
    results = host_checks.verify(NET)
    (found,) = host_checks.CHECKS["bridge"].say(results["bridge"])
    assert results["all_ok"] is (problem is None)
    assert found.level == (ISSUE if problem else FACT)
    assert (problem or "fcbr0 at 192.168.100.1/24") in found.lines[0]


@pytest.mark.parametrize(
    ("key", "level"),
    [("qemu", ISSUE), ("podman", ISSUE), ("zstd", ADVICE)],
)
def test_a_tool_that_does_not_run(
    linux: None,
    monkeypatch: pytest.MonkeyPatch,
    real_host_checks: Callable[..., None],
    tmp_path: Path,
    key: str,
    level: str,
) -> None:
    """Regression: it was "installed, version unknown", which is for a tool
    that says its version in other words."""
    real_host_checks(key)
    monkeypatch.setattr(
        host_checks, "qemu_binary_for_arch", lambda arch: str(tmp_path)
    )
    monkeypatch.setattr(host_checks.shutil, "which", lambda t: f"/bin/{t}")
    why = "error while loading shared libraries: libfoo.so.1"
    for rc, want in ((127, level), (0, FACT)):
        r = subprocess.CompletedProcess([], rc, "other words", why)
        monkeypatch.setattr(host_setup, "_run_quiet", lambda *a, r=r, **k: r)
        results = host_checks.verify(NET)
        assert results["all_ok"] is (rc == 0)
        (found,) = host_checks.CHECKS[key].say(results[key])
        assert found.level == want
        assert (why if rc else "unknown") in found.lines[0]


def test_the_qemu_on_path_is_the_one_looked_at(
    monkeypatch: pytest.MonkeyPatch,
    real_host_checks: Callable[..., None],
    tmp_path: Path,
) -> None:
    """Regression: an arm64 host with its distro's QEMU runs VMs on it,
    and doctor asked for ltvm's."""
    real_host_checks("qemu_aarch64")
    monkeypatch.setattr(host_checks, "is_macos", lambda: False)
    monkeypatch.setattr(host_setup, "_host_qemu_arch", lambda: "aarch64")
    monkeypatch.delenv("LTVM_QEMU_PREFIX", raising=False)
    monkeypatch.setattr("ltvm_pkg.vm_state.QEMU_PREFIX", tmp_path)
    monkeypatch.setattr("ltvm_pkg.vm_state.QEMU_BIN", tmp_path / "bin")
    distros = tmp_path / "qemu-system-aarch64"
    distros.touch()
    monkeypatch.setattr(host_checks.shutil, "which", lambda t: str(distros))
    r = subprocess.CompletedProcess([], 0, "QEMU emulator version 9.1.0", "")
    monkeypatch.setattr(host_setup, "_run_quiet", lambda cmd, **k: r)
    data = host_checks.verify(NET)["qemu_aarch64"]
    assert (data["version"], data["binary"]) == ("9.1.0", str(distros))


@pytest.mark.parametrize("works", [True, False])
def test_a_mac_without_qemu_is_one_issue(
    monkeypatch: pytest.MonkeyPatch,
    real_host_checks: Callable[..., None],
    tmp_path: Path,
    works: bool,
) -> None:
    """Regression: two checks said it, and after the repair of one of them
    worked, the other still counted as not fixed."""
    real_host_checks("qemu_aarch64", "macos_qemu")
    monkeypatch.setattr(host_checks, "is_macos", lambda: True)
    monkeypatch.setattr(host_setup, "_host_qemu_arch", lambda: "aarch64")
    monkeypatch.setattr(host_setup, "qemu_macos_users_own", lambda: None)
    monkeypatch.setattr(host_setup, "qemu_macos_outdated", lambda: None)
    monkeypatch.setattr(host_checks, "hvf_el2_supported", lambda: True)
    monkeypatch.setattr(
        host_checks, "qemu_supports_hvf_vgic", lambda b: Path(b).exists()
    )
    binary = tmp_path / "qemu-system-aarch64"
    monkeypatch.setattr(
        host_checks, "qemu_binary_for_arch", lambda arch: str(binary)
    )
    install = binary.touch if works else lambda: None
    monkeypatch.setattr(host_setup, "install_qemu_macos_vhost", install)
    said: list[str] = []
    found = (
        f
        for f in host_checks.findings(host_checks.Host(NET))
        if "QEMU x86_64" not in f.lines[0]
    )
    assert settle(found, True, say=said.append) == (1, 0 if works else 1)
    assert "QEMU aarch64: not installed" in said


# ---- a host that today's install set up ----

# What install wrote before the three had one helper, to the byte.
BOOT_FILES = {
    "etc/tmpfiles.d/ltvm-cpufreq.conf": """\
# ltvm: vCPUs run in bursts that load-following governors never
# clock up for; see docs/VM_EXIT_OVERHEAD.md in ltvm.
w /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor - - - - performance
""",
    "etc/tmpfiles.d/ltvm-ksm.conf": """\
# ltvm: guests booted from one image share most of their pages.
w /sys/kernel/mm/ksm/pages_to_scan - - - - 1000
w /sys/kernel/mm/ksm/use_zero_pages - - - - 1
w /sys/kernel/mm/ksm/run - - - - 1
""",
    "etc/sysctl.d/00-ltvm-map-count.conf": """\
# ltvm: a forked guest's QEMU can need 32 mappings per MiB of RAM,
# and aborts when it can have no more.
vm.max_map_count = 1048576
""",
}


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A host whose kernel has the defaults, and no boot file."""
    sysfs = {
        "ksm/run": "0",
        "ksm/pages_to_scan": "100",
        "ksm/sleep_millisecs": "20",
        "ksm/pages_sharing": "0",
        "ksm/use_zero_pages": "0",
        "max_map_count": "65530",
        "cpu0/cpufreq/scaling_governor": "schedutil",
        "cpu0/cpufreq/scaling_driver": "acpi-cpufreq",
        "proc/meminfo": f"MemTotal: {16 << 20} kB",
    }
    for name, value in sysfs.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(f"{value}\n")
    for d in ("etc/tmpfiles.d", "etc/sysctl.d"):
        (tmp_path / d).mkdir(parents=True)
    etc = tmp_path / "etc"
    m = monkeypatch.setattr
    m(kernel_setting.os, "geteuid", lambda: 0)
    m(host_ksm, "KSM_DIR", tmp_path / "ksm")
    m(host_ksm, "PROC", tmp_path / "proc")
    m(meminfo, "MEMINFO", tmp_path / "proc/meminfo")
    m(host_ksm, "TMPFILES", etc / "tmpfiles.d/ltvm-ksm.conf")
    m(host_ksm, "TMPFILES_DIRS", (etc / "tmpfiles.d",))
    m(host_ksm, "_page_size", lambda: 4096)
    m(host_cpufreq, "SYSFS_CPU", tmp_path)
    m(host_cpufreq, "TMPFILES", etc / "tmpfiles.d/ltvm-cpufreq.conf")
    m(host_map_count, "SYSCTL", tmp_path / "max_map_count")
    m(host_map_count, "CONF", etc / "sysctl.d/00-ltvm-map-count.conf")
    m(host_map_count, "SYSCTL_DIRS", (etc / "sysctl.d",))
    yield tmp_path


def _boot_files(root: Path) -> dict[str, str]:
    real = f"{root}/ksm/", "/sys/kernel/mm/ksm/"
    return {
        str(f.relative_to(root)): f.read_text().replace(*real)
        for f in (root / "etc").rglob("*.conf")
    }


def test_install_writes_the_files_it_always_has(host: Path) -> None:
    for setting in host_checks.KERNEL_SETTINGS.values():
        kernel_setting.install(setting)
    assert _boot_files(host) == BOOT_FILES
    assert (host / "max_map_count").read_text() == "1048576\n"
    assert (host / "ksm/run").read_text() == "1\n"
    governor = host / "cpu0/cpufreq/scaling_governor"
    assert governor.read_text() == "performance\n"


def test_a_host_with_those_files_is_well_and_stays_as_it_is(
    host: Path,
) -> None:
    for name, text in BOOT_FILES.items():
        text = text.replace("/sys/kernel/mm/ksm/", f"{host}/ksm/")
        (host / name).write_text(text)
    for name, value in {
        "ksm/run": "1",
        "ksm/use_zero_pages": "1",
        "ksm/pages_to_scan": "1000",
        "max_map_count": "1048576",
        "cpu0/cpufreq/scaling_governor": "performance",
    }.items():
        (host / name).write_text(f"{value}\n")
    for setting in host_checks.KERNEL_SETTINGS.values():
        data = kernel_setting.look(setting)
        assert {f.level for f in kernel_setting.say(setting, data)} <= {FACT}
        kernel_setting.install(setting)
    assert _boot_files(host) == BOOT_FILES


def test_uninstall_removes_the_files_of_earlier_installs() -> None:
    """By the names that they have on hosts now."""
    source = Path(host_uninstall.__file__).read_text()
    for path, name in (
        (host_cpufreq.TMPFILES, "host_cpufreq.TMPFILES"),
        (host_ksm.TMPFILES, "host_ksm.TMPFILES"),
        (host_map_count.CONF, "host_map_count.CONF"),
        (vhost_net.MODULES_LOAD, "vhost_net.MODULES_LOAD"),
        (vhost_net.UDEV_RULE, "vhost_net.UDEV_RULE"),
    ):
        assert name in source, path
