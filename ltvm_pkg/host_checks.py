"""What ``ltvm install`` sets up on a host, and whether it is there.

One list, CHECKS, for both commands that ask: ``ltvm doctor`` goes
through it and then through what VMs left behind, and ``ltvm install
--verify`` is this list alone.  An install step added to host_setup gets
an entry here (tests/test_host_checks.py fails until it has one).

Each check looks and then says.  look() returns plain data, which is its
part of ``install --verify --json``: scripts read it, so a key that is
there stays.  say() puts the data in words and attaches the repairs.
Where look() raises, the data is ``{"error": why}``.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import sys
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from functools import cached_property, partial
from pathlib import Path
from typing import Any

from . import (
    host_cpufreq,
    host_ksm,
    host_map_count,
    host_setup,
    kernel_setting,
    rootless,
    vm_state,
)
from . import host_setup_version as hsv
from .findings import (
    ADVICE,
    FACT,
    ISSUE,
    Finding,
    advice,
    fact,
    issue,
    not_checked,
    reason,
    settle,
)
from .host_setup import is_macos
from .qemu_run import hvf_el2_supported, qemu_supports_hvf_vgic
from .vm_state import QEMU_IMG, accel_for, qemu_binary_for_arch

Data = dict[str, Any]
Found = Iterable[Finding]

# In the order install sets them, and their keys in CHECKS.
KERNEL_SETTINGS: dict[str, kernel_setting.Setting] = {
    "cpufreq": host_cpufreq,
    "ksm": host_ksm,
    "max_map_count": host_map_count,
}
ROOT_SSH_CONFIG = "/root/.ssh/config"
PROC_UDP = Path("/proc/net/udp")


@dataclass
class Host:
    """What more than one check asks about, for one pass over them.
    *subnet* is the bridge's."""

    subnet: str

    @cached_property
    def unprivileged(self) -> rootless.Readiness:
        """Asked at the first use, which is after the repair of the host
        setup's version: that reruns install."""
        return rootless.readiness()


@dataclass(frozen=True)
class Check:
    """*look* returns None where the check does not apply.

    *required*: ``install --verify`` fails when this is missing.  These
    are the ones it has always failed for.  The others it says and passes
    over, as it passes over what an older install did not set up yet, and
    what is about the user who asks and not the host.
    """

    look: Callable[[Host], Data | None]
    say: Callable[[Data], Found]
    required: bool = False


def _install(step: str = "") -> str:
    return f"`{'' if is_macos() else 'sudo '}ltvm install{step}`"


# ---- the setup itself ----


def _look_version(_host: Host) -> Data:
    return {
        **hsv.doctor_report(),
        "installed_copy": hsv.is_installed_copy(),
    }


def _say_version(data: Data) -> Iterator[Finding]:
    """An older setup that lacks something VMs need has an issue of its
    own; that it is older is advice."""
    yield fact(
        f"host setup version: {data['recorded']} recorded in {data['path']}, "
        f"{data['current']} in this ltvm"
    )
    if not data["stale"]:
        return
    if not data["installed_copy"]:
        sudo = "" if is_macos() else "sudo "
        yield fact(
            f"note: host setup is behind this checkout, but the installed "
            f"ltvm is {hsv.installed_script() or 'none'}, so doctor leaves "
            f"it (to install this one: {sudo}{hsv.this_script()} install)"
        )
        return
    yield advice(
        "host setup is behind this ltvm",
        how=f"run {hsv.install_command()}",
        repair=_rerun_install,
    )


def _rerun_install() -> str:
    from . import update_check

    repo = Path(__file__).resolve().parent.parent
    if not update_check.run_install(repo) or hsv.is_stale():
        raise RuntimeError(f"run {hsv.install_command()}")
    return "ran ltvm install"


def _look_ltvm(_host: Host) -> Data:
    path = shutil.which("ltvm")
    return {"installed": path is not None, "path": path}


def _say_ltvm(data: Data) -> Iterator[Finding]:
    if data["installed"]:
        yield fact(f"ltvm: {data['path']}")
    else:
        yield advice("ltvm: not in PATH", how=_install())


# ---- QEMU and KVM ----


def _tool(binary: str | None, version: Callable[[str], str]) -> Data:
    """Whether *binary* is there, the *version* in what it prints, and
    the problem of one that does not run."""
    data: Data = {"installed": binary is not None, "version": None}
    if binary is not None:
        try:
            data["version"] = version(host_setup.version_output(binary))
        except RuntimeError as e:
            data["problem"] = str(e)
    return data


def _look_qemu(arch: str, _host: Host) -> Data:
    """The QEMU that a launch uses, which need not be in the prefix."""
    binary = qemu_binary_for_arch(arch)
    found = binary if Path(binary).exists() else None
    return {
        **_tool(found, host_setup.qemu_version),
        "path": str(host_setup.QEMU_PREFIX),
        "binary": found,
    }


def _say_qemu(arch: str, data: Data) -> Iterator[Finding]:
    """Only the host's own arch is needed; the other is cross-arch."""
    own_arch = arch == host_setup._host_qemu_arch()
    if problem := data.get("problem"):
        if own_arch:
            how = _install(" --qemu --force")
            yield issue(f"QEMU {arch}: {problem}", how=how)
        else:
            yield advice(f"QEMU {arch}: {problem} (for cross-arch targets)")
    elif data["installed"]:
        where = data.get("binary") or data.get("path")
        yield fact(
            f"QEMU {arch}: {data['version']}"
            + (f" at {where}" if where else "")
        )
    elif own_arch:
        # On an Intel Mac there is no QEMU of ltvm's to install.
        repair = partial(
            _replace_macos_qemu,
            lambda: not Path(qemu_binary_for_arch(arch)).exists(),
            "QEMU",
        )
        yield issue(
            f"QEMU {arch}: not installed",
            how=_install(" --qemu"),
            repair=repair if is_macos() and arch == "aarch64" else None,
        )
    else:
        yield fact(
            f"QEMU {arch}: not installed (optional, for cross-arch targets)"
        )


def _look_macos_qemu(_host: Host) -> Data | None:
    if not is_macos():
        return None
    binary = qemu_binary_for_arch("aarch64")
    if not Path(binary).exists():
        return None  # qemu_aarch64 says it
    own = host_setup.qemu_macos_users_own()
    return {
        "binary": binary,
        "own": str(own) if own else None,
        "no_nesting": hvf_el2_supported()
        and not qemu_supports_hvf_vgic(binary),
        "outdated": host_setup.qemu_macos_outdated(),
    }


def _say_macos_qemu(data: Data) -> Iterator[Finding]:
    """Advice: VMs run on an older one, without what it lacks."""
    own, how = data["own"], _install(" --qemu")
    newest = host_setup.QEMU_MACOS_VERSION
    if data["no_nesting"]:
        line = (
            f"nested virtualization needs QEMU 11.1 or newer at "
            f"{data['binary']}"
        )
        if own:
            left = f"{own} is not one ltvm installed, so doctor leaves it"
            yield advice(line, how=f"{left}; {how} replaces it")
            return
        yield advice(
            line,
            how=f"{how} installs ltvm's macOS bundle from GitHub",
            repair=partial(
                _replace_macos_qemu,
                lambda: (
                    not qemu_supports_hvf_vgic(qemu_binary_for_arch("aarch64"))
                ),
                "QEMU with nesting support",
            ),
        )
    elif own and "LTVM_QEMU_PREFIX" not in os.environ:
        yield fact(
            f"note: {own} is not one ltvm installed, so doctor leaves it "
            f"({how} replaces it with ltvm's {newest})"
        )
    elif data["outdated"]:
        yield advice(
            f"QEMU for aarch64 guests is {data['outdated']}; this ltvm "
            f"installs {newest}",
            how=how,
            repair=partial(
                _replace_macos_qemu,
                lambda: host_setup.qemu_macos_outdated() is not None,
                f"ltvm's QEMU {newest}",
            ),
        )


def _replace_macos_qemu(still_wrong: Callable[[], bool], what: str) -> str:
    host_setup.install_qemu_macos_vhost()
    if still_wrong():
        raise RuntimeError("the old QEMU is still the one in use")
    return f"installed {what}"


def _look_kvm(_host: Host) -> Data:
    """ "available" is whether the host has it; "note" says why VMs here
    do without."""
    from . import whpx

    if is_macos():
        return {"available": True, "note": "Hypervisor.framework (macOS)"}
    data: Data = {"available": Path("/dev/kvm").exists()}
    if data["available"]:
        return data
    if whpx.site_default() and not whpx.host_problem():
        data["note"] = "not needed, new VMs here use WHPX"
    elif accel_for(host_setup._host_qemu_arch()) == "tcg":
        data["note"] = "not needed, VMs here run in software (TCG)"
    return data


def _say_kvm(data: Data) -> Iterator[Finding]:
    if data.get("note"):
        yield fact(f"KVM: {data['note']}")
    elif data["available"]:
        yield fact("KVM: available")
    else:
        yield issue(
            "KVM: /dev/kvm not found", how="see docs/NESTED_VIRTUALIZATION.md"
        )


# ---- the network ----

NOT_ON_MACOS = {"note": "not required on macOS"}


def _look_bridge(host: Host) -> Data:
    if is_macos():
        return {"up": True, "address": None, **NOT_ON_MACOS}
    # Without -4, which leaves out an interface that has no address.
    r = host_setup._run_quiet(["ip", "addr", "show", "fcbr0"], check=False)
    if r.returncode != 0:
        return {"up": False, "address": None, "problem": "not found"}
    flags = re.search(r"<(.*?)>", r.stdout)
    up = flags is not None and "UP" in flags[1].split(",")
    addresses = re.findall(r"inet (\S+)", r.stdout)
    gateway = [a for a in addresses if a.startswith(f"{host.subnet}.1/")]
    problem = None
    if not up:
        problem = "is down"
    elif not gateway:
        has = ", ".join(addresses) or "none"
        problem = f"lacks {host.subnet}.1, the gateway of VMs (it has {has})"
    return {
        "up": up,
        "address": next(iter(gateway + addresses), None),
        "problem": problem,
    }


def _say_bridge(data: Data) -> Iterator[Finding]:
    if data.get("note"):
        yield fact(f"Bridge: {data['note']}")
    elif problem := data.get("problem"):
        yield issue(f"Bridge: fcbr0 {problem}", how=_install(" --network"))
    else:
        yield fact(f"Bridge: fcbr0 at {data['address']}")


def _dns_at(address: str) -> bool:
    """Whether something has port 53 of *address* itself, by the kernel's
    list: no name of a service is the same everywhere."""
    want = int.from_bytes(socket.inet_aton(address), sys.byteorder)
    try:
        lines = PROC_UDP.read_text().splitlines()[1:]
    except OSError:
        return False
    return any(line.split()[1] == f"{want:08X}:0035" for line in lines)


def _look_dnsmasq(host: Host) -> Data:
    if is_macos():
        loaded = host_setup._dnsmasq_daemon_loaded()
        return {"running": True, "loaded": loaded, **NOT_ON_MACOS}
    unit = host_setup.LTVM_DNSMASQ_UNIT
    ltvms = False
    if shutil.which("systemctl"):
        active = partial(host_setup._systemctl_ok, "is-active", "--quiet")
        if active(unit):
            return {"running": True, "service": unit}
        if host_setup.LEGACY_DNSMASQ_CONF.exists():
            return {
                "running": active("dnsmasq"),
                "service": "dnsmasq.service",
                "legacy": True,
            }
        ltvms = host_setup.LTVM_DNSMASQ_UNIT_PATH.exists()
    address = f"{host.subnet}.1"
    if not ltvms and _dns_at(address):
        # A container with no systemd, whose own setup started one.  Where
        # ltvm's service is installed, another server lacks VMs' names.
        return {"running": True, "service": f"a DNS server at {address}"}
    return {"running": False, "service": unit}


def _say_dnsmasq(data: Data) -> Iterator[Finding]:
    """A Mac's VMs run without it, and only lack each other's names."""
    if data.get("note"):
        name = host_setup.DNSMASQ_PLIST_LABEL
        if data.get("loaded", True):
            yield fact(f"dnsmasq: {data['note']}")
        else:
            yield fact(
                f"note: dnsmasq: {data['note']}, but {name} is not loaded, "
                f"so VMs do not find each other by name; {_install()} "
                f"loads it"
            )
        return
    unit = host_setup.LTVM_DNSMASQ_UNIT
    how = _install(" --network")
    service = data.get("service", unit)
    if data.get("legacy"):
        state = "running" if data["running"] else "NOT running"
        line = (
            f"dnsmasq: the host's dnsmasq.service serves fcbr0 ({state}), "
            f"as an older ltvm set it up"
        )
        if data["running"]:
            yield fact(f"{line} -- {how} moves it to {unit}")
        else:
            yield issue(line, how=f"{how} moves it to {unit}")
    elif data["running"]:
        yield fact(f"dnsmasq: {service} running")
    else:
        yield issue(f"dnsmasq: {service} not running", how=how)


def _look_firewall(_host: Host) -> Data:
    from . import host_firewall

    if is_macos():
        return {"active": None, "trusted": True}
    return host_firewall.status()


def _say_firewall(data: Data) -> Iterator[Finding]:
    name = data["active"]
    if not name:
        return
    if data["trusted"] is None:
        yield fact(f"Firewall: {name} (cannot read its rules as this user)")
    elif data["trusted"]:
        yield fact(f"Firewall: {name} trusts fcbr0")
    else:
        yield issue(
            f"Firewall: {name} does not trust fcbr0 -- guests cannot reach "
            f"the host's DNS or DHCP, and may not be routed",
            how=_install(" --network"),
        )


def _look_nat(host: Host) -> Data:
    subnet = host.subnet
    if is_macos():
        return {"masquerade": True, "subnet": subnet, **NOT_ON_MACOS}
    return {
        "masquerade": host_setup._nat_masquerade_present(subnet),
        "subnet": subnet,
    }


def _say_nat(data: Data) -> Iterator[Finding]:
    """Advice: install leaves a bridge without NAT on a host whose kernel
    has no MASQUERADE, and VMs reach each other there."""
    net = f"{data.get('subnet', host_setup.DEFAULT_SUBNET)}.0/24"
    if data.get("note"):
        yield fact(f"NAT: {data['note']}")
    elif data["masquerade"] is None:
        yield fact("NAT: cannot read the nat table as this user (needs root)")
    elif data["masquerade"]:
        yield fact(f"NAT: MASQUERADE for {net}")
    else:
        yield advice(
            f"NAT: no MASQUERADE for {net} -- VMs cannot reach off-host",
            how=_install(" --network"),
        )


def _look_ssh(_host: Host) -> Data:
    """Root's ssh config, which only root can read on most distros.  A
    permission wall is not a finding about the host: "configured" is None.
    """
    if is_macos():
        return {"configured": True, **NOT_ON_MACOS}
    try:
        text = Path(ROOT_SSH_CONFIG).read_text()
    except PermissionError:
        return {
            "configured": None,
            "reason": (
                f"cannot read {ROOT_SSH_CONFIG} as this user "
                f"(run under sudo to check it)"
            ),
        }
    except OSError:
        text = ""
    return {"configured": host_setup.SSH_BLOCK_MARKER in text}


def _say_ssh(data: Data) -> Iterator[Finding]:
    if data.get("note"):
        yield fact(f"SSH config: {data['note']}")
    elif data["configured"] is None:
        yield fact(f"SSH config: {data.get('reason', 'could not check')}")
    elif data["configured"]:
        yield fact("SSH config: configured")
    else:
        yield advice("SSH config: not configured", how=_install(" --ssh"))


def _look_socket_vmnet(_host: Host) -> Data | None:
    if not is_macos():
        return None
    path = host_setup.socket_vmnet_path()
    plist = host_setup.SOCKET_VMNET_PLIST_PATH
    return {
        "installed": path is not None,
        "path": str(path) if path else None,
        "plist": str(plist) if plist.exists() else None,
        "loaded": host_setup._socket_vmnet_daemon_loaded(),
        "reachable": host_setup.socket_vmnet_reachable(),
        "socket": str(host_setup.socket_vmnet_socket_path()),
    }


def _say_socket_vmnet(data: Data) -> Iterator[Finding]:
    """Every VM of a Mac is on its socket."""
    name, sock, plist = "socket_vmnet", data["socket"], data["plist"]
    if not data["installed"]:
        yield issue(
            f"{name}: not installed",
            how=f"{_install()} or `brew install {name}`",
        )
    elif data["reachable"]:
        yield fact(f"{name}: reachable at {sock}")
    elif data["loaded"]:
        yield issue(f"{name}: launchd job loaded but socket {sock} not open")
    elif plist:
        yield issue(
            f"{name}: plist at {plist} not loaded",
            how=f"sudo launchctl bootstrap system {plist}",
        )
    else:
        yield issue(
            f"{name}: installed but launchd plist missing", how=_install()
        )


def _look_vhost_net(host: Host) -> Data | None:
    from . import vhost_net

    if is_macos():
        return None
    return vhost_net.look(qemu_as_user=host.unprivileged.ok)


def _say_vhost_net(data: Data) -> Found:
    from . import vhost_net

    return vhost_net.say(data)


# ---- builds ----


def _version_in(said: str) -> str:
    m = re.search(r"(\d+\.\d+\.\d+)", said)
    return m.group(1) if m else "unknown"


def _look_podman(_host: Host) -> Data:
    return _tool(shutil.which("podman"), _version_in)


def _say_podman(data: Data) -> Iterator[Finding]:
    if problem := data.get("problem"):
        yield issue(f"podman: {problem}", how="reinstall podman")
    elif data["installed"]:
        yield fact(f"podman: {data['version']}")
    else:
        yield issue("podman: not installed (builds need it)", how=_install())


def _look_zstd(_host: Host) -> Data:
    return _tool(shutil.which("zstd"), _version_in)


def _say_zstd(data: Data) -> Iterator[Finding]:
    if problem := data.get("problem"):
        yield advice(f"zstd: {problem}", how="reinstall zstd")
    elif data["installed"]:
        yield fact(f"zstd: {data['version']}")
    else:
        yield advice(
            "zstd: not installed (needed by ltvm target publish/fetch)",
            how=_install(),
        )


def _look_subids(_host: Host) -> Data | None:
    import getpass

    from . import host_subids

    if not sys.platform.startswith("linux") or os.getuid() == 0:
        # Rootful podman needs no range.
        return None
    user = getpass.getuser()
    return {"user": user, "missing": host_subids.missing(user, os.getuid())}


def _say_subids(data: Data) -> Iterator[Finding]:
    if data["missing"]:
        yield issue(
            f"rootless podman: {data['user']} has no "
            f"{' or '.join(data['missing'])} range, so build containers "
            f"will not unpack",
            how="`sudo ltvm install`",
        )


def _look_podman_machine(_host: Host) -> Data | None:
    small = host_setup.small_podman_machine()
    if small is None:
        return None
    return {
        "problem": small.problem(),
        "advice": small.advice(),
        "can_grow": small.memory < small.target,
    }


def _say_podman_machine(data: Data) -> Iterator[Finding]:
    text = f"{data['problem']}\n" + "\n".join(
        f"  {line}" for line in data["advice"].splitlines()
    )
    yield (issue if data["can_grow"] else advice)(text)


# ---- running VMs without root ----


def group_id(name: str) -> int | None:
    import grp

    try:
        return grp.getgrnam(name).gr_gid
    except KeyError:
        return None


def _look_unprivileged(host: Host) -> Data:
    ready = host.unprivileged
    try:
        set_up = vm_state.VM_DIR.stat().st_gid == group_id(rootless.GROUP)
    except OSError:
        set_up = False
    return {
        "ready": ready.ok,
        "helper": str(ready.helper) if ready.helper else None,
        "problems": ready.problems,
        "set_up": set_up,
    }


def _say_unprivileged(data: Data) -> Iterator[Finding]:
    """Only a host installed for it (VM_DIR in the ltvm group) has an
    issue; on a classic install sudo is the expected path.

    Advice on a Mac: one that an older ltvm set up lacks some of what is
    asked about here, and its VMs run with sudo.
    """
    if data["ready"]:
        helper = data["helper"]
        via = f"bridge helper {helper}" if helper else "socket_vmnet"
        yield fact(f"unprivileged VMs: ready ({via})")
    elif not data.get("set_up", True):
        yield fact(f"unprivileged VMs: not set up -- {_install()} sets them up")
    else:
        level = advice if is_macos() else issue
        for problem in data["problems"]:
            yield level(f"unprivileged VMs unavailable: {problem}")


# ---- conveniences, and tools of other commands ----


def _look_completion(_host: Host) -> Data:
    from . import shell_completion

    return {
        r.shell: {"status": r.status, "path": str(r.path), "detail": r.detail}
        for r in shell_completion.status()
    }


def _say_completion(data: Data) -> Iterator[Finding]:
    """Only shells the host has are in *data*."""
    from . import shell_completion

    broken = {s: c for s, c in data.items() if c["status"] != "current"}
    if not data:
        yield fact("tab completion: no supported shell found")
    elif not broken:
        yield fact(f"tab completion: {', '.join(sorted(data))}")
    elif why := shell_completion.argcomplete_missing():
        # There is no shellcode to write for any of them without it.
        yield advice(f"tab completion needs argcomplete: {why}")
    else:
        for shell, c in sorted(broken.items()):
            detail = f" ({c['detail']})" if c.get("detail") else ""
            yield advice(
                f"tab completion ({shell}): {c['status']}: {c['path']}{detail}",
                how="`ltvm doctor --fix` installs it",
                repair=partial(_install_completion, shell),
            )


def _install_completion(shell: str) -> str:
    from . import shell_completion

    (r,) = shell_completion.install((shell,))
    if r.status not in ("installed", "unchanged"):
        raise RuntimeError(f"could not write {r.path}: {r.detail}")
    return f"wrote {r.path}; open a new shell to pick it up"


def _look_skills(
    _host: Host, root: Path | None = None, home: Path | None = None
) -> Data:
    """The links belong to the installed ltvm, so from any other checkout
    (a worktree) they are checked, and repaired, against that one."""
    from . import skills

    if root is None:
        script = hsv.installed_script()
        root = script.parent if script else skills.default_repo_root()
    return {
        "root": str(root),
        "home": str(home) if home else None,
        **skills.link_status(root, home=home),
    }


def _say_skills(data: Data) -> Iterator[Finding]:
    for where, names in sorted(data["blocked"].items()):
        # Whoever wrote that directory meant to; replacing it is not a
        # repair.
        yield advice(
            f"skills shadowed by a real directory: {' '.join(names)} in "
            f"{where}",
            how="move it aside, then run `ltvm skills`",
        )
    if data["missing"]:
        yield advice(
            *(
                f"skills not linked: {' '.join(names)} -> {where}"
                for where, names in sorted(data["missing"].items())
            ),
            how="`ltvm skills`",
            repair=partial(_link_skills, data["root"], data["home"]),
        )


def _link_skills(root: str, home: str | None) -> str:
    from . import skills

    at = Path(home) if home else None
    skills.install_skills(Path(root), home=at)
    still = skills.link_status(Path(root), home=at)["missing"]
    if still:
        raise RuntimeError(
            "could not link "
            + ", ".join(
                f"{' '.join(names)} -> {where}"
                for where, names in sorted(still.items())
            )
        )
    return "linked"


def _look_export_tools(_host: Host) -> Data:
    """What `ltvm target export` needs.

    Nothing on macOS: export drives losetup and mount, so it cannot run
    there whatever is installed.  Nothing either on a host that is not
    x86, which has no package for GRUB's i386-pc modules.
    """
    from . import image_export

    if is_macos():
        note = "`ltvm target export` needs a Linux host; not checked"
        return {"missing": [], "note": note}
    if not image_export.x86_grub_packaged():
        return {
            "missing": [],
            "note": f"{image_export.X86_GRUB_NOTE}; not checked",
        }
    missing = [
        f"missing host tool: {'/'.join(names)}"
        for names, binaries in (
            (("parted",), ("parted",)),
            (("qemu-img",), (QEMU_IMG,)),
            (("mkfs.vfat",), ("mkfs.vfat",)),
            *(
                (pair, pair)
                for pair in (
                    ("grub2-install", "grub-install"),
                    ("grub2-mkimage", "grub-mkimage"),
                )
            ),
        )
        if all(shutil.which(b) is None for b in binaries)
    ]
    missing += [
        f"missing GRUB {kind} modules: {d}"
        for kind, d, _, _ in image_export.grub_module_dirs()
        if not d.is_dir()
    ]
    return {"missing": missing, "note": None}


def _say_export_tools(data: Data) -> Iterator[Finding]:
    if data["note"]:
        yield fact(f"note: {data['note']}")
    if data["missing"]:
        yield advice(
            *(f"{m} (needed by `ltvm target export`)" for m in data["missing"]),
            how=_install(),
        )


# ---- the list ----


def _setting(setting: kernel_setting.Setting) -> Check:
    return Check(
        lambda _host: kernel_setting.look(setting),
        partial(kernel_setting.say, setting),
    )


# The version first: its repair reruns install, and the checks after it
# then see what that put right.
CHECKS: dict[str, Check] = {
    "host_setup": Check(_look_version, _say_version),
    "qemu": Check(
        partial(_look_qemu, "x86_64"), partial(_say_qemu, "x86_64"), True
    ),
    "qemu_aarch64": Check(
        partial(_look_qemu, "aarch64"), partial(_say_qemu, "aarch64"), True
    ),
    "macos_qemu": Check(_look_macos_qemu, _say_macos_qemu),
    "kvm": Check(_look_kvm, _say_kvm, True),
    "bridge": Check(_look_bridge, _say_bridge, True),
    "dnsmasq": Check(_look_dnsmasq, _say_dnsmasq, True),
    "firewall": Check(_look_firewall, _say_firewall, True),
    "nat": Check(_look_nat, _say_nat, True),
    "ssh": Check(_look_ssh, _say_ssh, True),
    "socket_vmnet": Check(_look_socket_vmnet, _say_socket_vmnet, True),
    "vhost_net": Check(_look_vhost_net, _say_vhost_net),
    **{key: _setting(setting) for key, setting in KERNEL_SETTINGS.items()},
    "ltvm": Check(_look_ltvm, _say_ltvm, True),
    "podman": Check(_look_podman, _say_podman, True),
    "podman_machine": Check(_look_podman_machine, _say_podman_machine),
    "subids": Check(_look_subids, _say_subids),
    "zstd": Check(_look_zstd, _say_zstd, True),
    "unprivileged_vms": Check(_look_unprivileged, _say_unprivileged),
    "completion": Check(_look_completion, _say_completion),
    "skills": Check(_look_skills, _say_skills),
    "export_tools": Check(_look_export_tools, _say_export_tools),
}


def _look(check: Check, host: Host) -> Data | None:
    """What *check* sees.  One that cannot look does not keep the others
    from it."""
    try:
        return check.look(host)
    except Exception as e:  # noqa: BLE001
        return {"error": reason(e)}


def _say(key: str, data: Data) -> Found:
    check = CHECKS[key]
    if "error" in data:
        level = ISSUE if check.required else ADVICE
        return [not_checked(key, data["error"], level)]
    return check.say(data)


def findings(host: Host) -> Iterator[Finding]:
    """What every check says, each looking when its turn comes."""
    for key, check in CHECKS.items():
        data = _look(check, host)
        if data is not None:
            yield from _say(key, data)


def verify(subnet: str = host_setup.DEFAULT_SUBNET) -> Data:
    """What every check sees, and whether the required ones are all well:
    `install --verify --json`."""
    host = Host(subnet)
    results: Data = {}
    all_ok = True
    for key, check in CHECKS.items():
        data = _look(check, host)
        if data is None:
            continue
        results[key] = data
        if check.required:
            all_ok &= all(f.level == FACT for f in _say(key, data))
    results["all_ok"] = all_ok
    return results


def print_verify(results: Data) -> None:
    """verify()'s results in words, whichever of them are there."""
    settle(
        (f for k in CHECKS if k in results for f in _say(k, results[k])),
        fix=False,
        say=lambda line: print(f"  {line}"),
        marks=dict.fromkeys((ADVICE, ISSUE), "WARNING: "),
    )
    print()
    if results["all_ok"]:
        print("All checks passed.")
    else:
        print("Some checks failed -- re-run setup for missing components.")
