"""Host setup for Lustre QEMU test VMs.

Prepares a Linux host: installs QEMU, configures the network
bridge, installs the ltvm entry point,
and sets up SSH.
"""

from __future__ import annotations

import atexit
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any


def is_macos() -> bool:
    return platform.system() == "Darwin"


def is_wsl2() -> bool:
    try:
        v = Path("/proc/version").read_text().lower()
        return "microsoft" in v or "wsl" in v
    except OSError:
        return False


class PodmanMachineError(RuntimeError):
    """Raised when podman is unusable on macOS (no binary, no running machine)."""


def check_podman_machine_macos() -> None:
    """Ensure podman is usable on macOS, auto-starting the machine if stopped.

    No-op on non-macOS hosts. On macOS, containers require a running
    ``podman machine``, so we pre-flight that before any container build.
    If the machine exists but is stopped, we start it; the user should
    not have to type the same command ltvm already knows it needs.
    Raises PodmanMachineError only when podman is absent or no machine
    has been initialized -- cases that genuinely need the user.
    """
    if not is_macos():
        return
    # Before the machine is looked at: see hold_podman_usage.
    hold_podman_usage()

    if not shutil.which("podman"):
        raise PodmanMachineError(
            "podman not found.\n"
            "Install it with:\n"
            "  brew install podman\n"
            "Then run:\n"
            "  podman machine init      # first time only\n"
            "  podman machine start"
        )

    try:
        r = subprocess.run(
            ["podman", "machine", "list", "--format", "json"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise PodmanMachineError(f"failed to query podman machine: {e}") from e

    machines: list[dict[str, Any]] = []
    if r.returncode == 0 and r.stdout.strip():
        try:
            parsed = json.loads(r.stdout)
            if isinstance(parsed, list):
                machines = parsed
        except json.JSONDecodeError:
            machines = []

    if not machines:
        raise PodmanMachineError(
            "no podman machine configured.\n"
            "Run:\n"
            "  podman machine init\n"
            "Then retry."
        )

    running = any(m.get("Running") for m in machines)
    # A dead gvproxy needs no waiting for: nothing can reach the guest.
    if running and not _gvproxy_dead() and _podman_answers():
        return
    # One repair at a time: every session on the Mac shares the machine.
    with _podman_repair_lock():
        # Another ltvm may have repaired or started it while we waited.
        if _podman_answers(tries=1):
            return
        if running:
            # A `podman machine start` that times out waiting for the
            # guest's sshd kills gvproxy and leaves vfkit running: the
            # machine then lists as running and refuses every
            # connection until someone stops it.  Nothing can be using
            # it -- a container's client reaches it through gvproxy too
            # -- so restart.
            _repair_log("running but not answering; restarting it")
            log.warning(
                "podman machine is running but not answering; restarting it"
            )
            _podman_machine_cmd("stop", timeout=120)
        _start_podman_machine()


#: How often, and how far apart, the preflight asks a machine that lists
#: as running whether it answers, before restarting it: another ltvm's
#: `podman machine start` may still be waiting for the guest's sshd.
PODMAN_ANSWER_TRIES = 3
PODMAN_ANSWER_WAIT = 10.0

#: Starts tried before the preflight gives up, and the pause before each
#: retry.  The first start after a stop fails about half the time: podman
#: checks the guest's sshd through gvproxy before sshd answers, gets
#: "ssh: handshake failed: EOF", and gives up.  The third try was the one
#: that worked on 2026-11-11.
PODMAN_START_TRIES = 4
PODMAN_START_BACKOFF = (5.0, 15.0, 30.0)


#: A Fedora CoreOS unit that searches the whole journal for the first
#: boot's Ignition run, to write a login banner.  pam_nologin refuses the
#: `core` user until it ends, and podman's start-up ssh check logs in as
#: `core` and gives up after ~25 s.  Each boot adds to the journal, so
#: after ~1100 boots it took 25 s and every start failed (2026-11-13).
PODMAN_SLOW_BOOT_UNIT = "coreos-ignition-write-issues.service"

#: How long the last start tries to get in as root, which pam_nologin
#: does not refuse, to mask PODMAN_SLOW_BOOT_UNIT before podman gives up.
PODMAN_RESCUE_WINDOW = 60.0


#: What a started machine is given, as root: the slow unit masked, and
#: the journal capped and pruned to the cap.  journald's own cap is 10%
#: of the 100 GB disk up to 4 GB, which it had reached -- 3.7 GB over
#: 1183 boots -- and the unit scanned all of it; a cap keeps any journal
#: search short and the disk free.  The fstrim hands the pruned blocks
#: back to the host, whose sparse disk file kept them (5 GB here): the
#: guest's weekly fstrim.timer seldom fires in a machine stopped when
#: idle.  A fixed script, nothing interpolated.
PODMAN_JOURNAL_MAX = "256M"
_MACHINE_TUNE_SCRIPT = f"""\
set -e
systemctl mask --quiet {PODMAN_SLOW_BOOT_UNIT}
mkdir -p /etc/systemd/journald.conf.d
conf=/etc/systemd/journald.conf.d/50-ltvm.conf
want='[Journal]
SystemMaxUse={PODMAN_JOURNAL_MAX}'
if [ "$(cat $conf 2>/dev/null)" != "$want" ]; then
    printf '%s\\n' "$want" > $conf
    systemctl restart systemd-journald
    journalctl --vacuum-size={PODMAN_JOURNAL_MAX} >/dev/null 2>&1 || true
    fstrim / >/dev/null 2>&1 || true
fi
"""


def _tune_machine_boot() -> None:
    """Keep the machine's boot short enough for podman's start check.

    Idempotent and cheap once done, so it runs after every start rather
    than looking first.  A failure only warns: the machine works anyway.
    """
    try:
        # On stdin: ssh would hand an argument to the guest's shell to
        # split again.
        r = subprocess.run(
            ["podman", "machine", "ssh", "sudo", "sh", "-s"],
            input=_MACHINE_TUNE_SCRIPT,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("could not tune the podman machine's boot: %s", e)
        return
    if r.returncode != 0:
        log.warning(
            "could not tune the podman machine's boot: %s",
            (r.stderr or r.stdout).strip(),
        )


def _machine_ssh_config() -> dict[str, Any] | None:
    """The machine's SSHConfig (IdentityPath, Port), or None."""
    try:
        r = subprocess.run(
            ["podman", "machine", "inspect", "--format", "{{json .SSHConfig}}"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        config = json.loads(r.stdout.splitlines()[0])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None
    if not isinstance(config, dict) or not config.get("Port"):
        return None
    return config


def _start_rescuing() -> bool:
    """`podman machine start`, masking PODMAN_SLOW_BOOT_UNIT meanwhile.

    A machine already too slow to start cannot be reached once podman
    gives up: podman kills gvproxy, the only way in.  While the start
    waits, though, gvproxy forwards the ssh port, and root may log in
    before the unit ends.  True when the start succeeded.
    """
    config = _machine_ssh_config()
    start = subprocess.Popen(["podman", "machine", "start"])
    masked = config is None
    deadline = time.monotonic() + PODMAN_RESCUE_WINDOW
    while not masked and start.poll() is None and time.monotonic() < deadline:
        time.sleep(1)
        assert config is not None
        try:
            r = subprocess.run(
                [
                    "ssh",
                    "-i",
                    str(config["IdentityPath"]),
                    "-p",
                    str(config["Port"]),
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=2",
                    "-o",
                    "StrictHostKeyChecking=no",
                    "-o",
                    "UserKnownHostsFile=/dev/null",
                    "-o",
                    "LogLevel=ERROR",
                    "root@127.0.0.1",
                    "systemctl",
                    "mask",
                    "--quiet",
                    PODMAN_SLOW_BOOT_UNIT,
                ],
                capture_output=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode == 0:
            masked = True
            _repair_log(f"masked {PODMAN_SLOW_BOOT_UNIT} during the start")
    try:
        return start.wait(timeout=240) == 0
    except subprocess.TimeoutExpired:
        start.kill()
        return False


def _gvproxy_dead() -> bool:
    """True when podman's gvproxy pid file names no live process.

    That is the half-started machine: vfkit up, the port forward gone.
    False when there is no pid file or it cannot be read.
    """
    pid_file = Path(tempfile.gettempdir()) / "podman" / "gvproxy.pid"
    try:
        pid = int(pid_file.read_text().strip())
    except (OSError, ValueError):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


@contextlib.contextmanager
def _podman_repair_lock() -> Iterator[None]:
    """Hold the machine's repair lock, waiting for another repair."""
    try:
        fd = os.open(_podman_file("repair.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        yield
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _repair_log(message: str) -> None:
    """Note a repair in ltvm-podman-<uid>.repair.log, beside the lock,
    so a machine that keeps wedging leaves a trail."""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(_podman_file("repair.log"), "a") as f:
            f.write(f"{stamp} ltvm[{os.getpid()}] {message}\n")
    except OSError:
        pass


def _gvproxy_log_tail(lines: int = 8) -> str:
    path = Path(tempfile.gettempdir()) / "podman" / "gvproxy.log"
    try:
        return "".join(path.read_text().splitlines(True)[-lines:])
    except OSError:
        return ""


def _podman_answers(tries: int = PODMAN_ANSWER_TRIES) -> bool:
    """True when the running machine's podman service answers."""
    for attempt in range(tries):
        if attempt:
            time.sleep(PODMAN_ANSWER_WAIT)
        try:
            r = subprocess.run(
                ["podman", "info", "--format", "{{.Host.Arch}}"],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode == 0 and r.stdout.strip():
            return True
    return False


def _podman_machine_cmd(action: str, *, timeout: float) -> bool:
    """`podman machine <action>`; True when it exited 0."""
    try:
        r = subprocess.run(
            ["podman", "machine", action], check=False, timeout=timeout
        )
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("podman machine %s failed: %s", action, e)
        return False
    return r.returncode == 0


def _start_podman_machine() -> None:
    """Start the machine, trying again after each failed start.

    A failed start is what leaves the half-running machine
    check_podman_machine_macos() repairs, so it is stopped (vfkit and
    all) before the next try.  Called under the repair lock.
    """
    log.info("Starting podman machine...")
    for attempt in range(1, PODMAN_START_TRIES + 1):
        if attempt > 1:
            time.sleep(PODMAN_START_BACKOFF[attempt - 2])
        if attempt < PODMAN_START_TRIES:
            started = _podman_machine_cmd("start", timeout=180)
        else:
            started = _start_rescuing()
        if started and _podman_answers():
            if attempt > 1:
                _repair_log(f"started on try {attempt}")
            _tune_machine_boot()
            return
        _repair_log(f"start try {attempt} failed")
        if attempt < PODMAN_START_TRIES:
            log.warning(
                "podman machine start failed (try %d of %d); "
                "stopping it and trying again",
                attempt,
                PODMAN_START_TRIES,
            )
        _podman_machine_cmd("stop", timeout=120)
    tail = _gvproxy_log_tail()
    _repair_log(
        f"gave up after {PODMAN_START_TRIES} tries; gvproxy.log:\n{tail}"
    )
    raise PodmanMachineError(
        f"failed to start podman machine ({PODMAN_START_TRIES} tries).\n"
        "Try by hand:\n"
        "  podman machine stop; podman machine start\n"
        f"and see {_podman_file('repair.log')} and $TMPDIR/podman/*.log"
    )


log = logging.getLogger(__name__)

# Override the log format for setup output so it
# prints "==> message" instead of "lib.host_setup: message".
_handler = logging.StreamHandler()
_handler.setFormatter(logging.Formatter("==> %(message)s"))
log.addHandler(_handler)
log.propagate = False

QEMU_VERSION = "9.2.2"
QEMU_PREFIX = Path(os.environ.get("LTVM_QEMU_PREFIX", "/opt/qemu"))
VM_DIR = Path(os.environ.get("LTVM_VM_DIR", "/opt/qemu-vms"))
DEFAULT_SUBNET = "192.168.100"

DEFAULT_VMNET_GATEWAY = os.environ.get("LTVM_VMNET_GATEWAY", "192.168.105.1")
SOCKET_VMNET_PLIST_LABEL = "io.github.lima-vm.socket_vmnet"
SOCKET_VMNET_PLIST_PATH = Path(
    f"/Library/LaunchDaemons/{SOCKET_VMNET_PLIST_LABEL}.plist"
)

DNSMASQ_PLIST_LABEL = "io.github.ltvm.dnsmasq"
DNSMASQ_PLIST_PATH = Path(f"/Library/LaunchDaemons/{DNSMASQ_PLIST_LABEL}.plist")
DNSMASQ_CONF_PATH = Path("/usr/local/etc/ltvm-dnsmasq.conf")
DNSMASQ_PID_PATH = Path("/var/run/ltvm-dnsmasq.pid")

REPO_ROOT = Path(__file__).resolve().parent.parent
# ltvm_pkg/ holds scripts, host-config templates, etc.
PKG_DIR = Path(__file__).resolve().parent
HOST_CONFIG_DIR = PKG_DIR / "host-config"


# ------------------------------------------------------------------
# Host OS detection
# ------------------------------------------------------------------


class HostInfo:
    """Detected host OS and package manager."""

    def __init__(self) -> None:
        self.id: str = "unknown"
        self.version: str = "0"
        self.pretty_name: str = "unknown"
        self.pkg_mgr: str | None = None  # "dnf" or "apt"

        osr = Path("/etc/os-release")
        if not osr.exists():
            raise RuntimeError(
                "Cannot detect host OS (/etc/os-release missing)"
            )

        env = {}
        for line in osr.read_text().splitlines():
            if "=" in line:
                k, _, v = line.partition("=")
                env[k] = v.strip('"').strip("'")

        self.id = env.get("ID", "unknown")
        self.version = env.get("VERSION_ID", "0")
        self.pretty_name = env.get("PRETTY_NAME", f"{self.id} {self.version}")

        if shutil.which("dnf"):
            self.pkg_mgr = "dnf"
        elif shutil.which("apt-get"):
            self.pkg_mgr = "apt"
        else:
            raise RuntimeError(
                "No supported package manager (need dnf or apt-get)"
            )

    def __str__(self) -> str:
        return f"{self.pretty_name} ({self.pkg_mgr})"


# RHEL -> Debian package name mapping for the small set
# of host packages we install.
_PKG_MAP = {
    "glib2-devel": "libglib2.0-dev",
    "pixman-devel": "libpixman-1-dev",
    "iptables-nft": "iptables",
    "pdsh-rcmd-ssh": "pdsh",
    "python3-pip": "python3-pip",
    "ninja-build": "ninja-build",
}


def _translate_pkgs(pkgs: tuple[str, ...], host: HostInfo) -> list[str]:
    """Translate RHEL package names for apt hosts."""
    if host.pkg_mgr != "apt":
        return list(pkgs)
    return [_PKG_MAP.get(p, p) for p in pkgs]


def _run(
    cmd: list[str],
    check: bool = True,
    quiet: bool = False,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command, return CompletedProcess."""
    log.debug("run: %s", " ".join(str(c) for c in cmd))
    r = subprocess.run(cmd, capture_output=quiet, text=True, cwd=cwd, env=env)
    if check and r.returncode != 0:
        raise RuntimeError(
            f"Command failed (rc={r.returncode}): "
            f"{' '.join(str(c) for c in cmd)}"
        )
    return r


def _run_quiet(
    cmd: list[str], check: bool = True
) -> subprocess.CompletedProcess[str]:
    return _run(cmd, check=check, quiet=True)


# Privilege helpers live in ltvm_pkg.priv so vm_commands, vm_net,
# qemu_run, image_export, and vm_cluster can import them without
# pulling in the rest of host_setup.  The module-private aliases
# below keep host_setup's existing call sites stable.
from ltvm_pkg.priv import chmod_regular  # noqa: E402
from ltvm_pkg.priv import sudo_prime as _sudo_prime  # noqa: E402
from ltvm_pkg.priv import sudo_run as _sudo_run  # noqa: E402


def _pkg_install(
    host: HostInfo, *pkgs: str, no_recommends: bool = False
) -> None:
    """Install packages using the host's package manager.

    Failures are logged with the package list so the user can see what
    actually went wrong, instead of being silently swallowed and causing
    confusing downstream errors.
    """
    translated = _translate_pkgs(pkgs, host)
    if host.pkg_mgr == "dnf":
        weak = ["--setopt=install_weak_deps=False"] if no_recommends else []
        r = _run(["dnf", "install", "-y", *weak, *translated], check=False)
    elif host.pkg_mgr == "apt":
        env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
        rec = ["--no-install-recommends"] if no_recommends else []
        r = subprocess.run(
            ["apt-get", "install", "-y", *rec, *translated],
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
    else:
        return
    if r.returncode != 0:
        log.warning(
            "package install failed (rc=%s) for: %s\n%s",
            r.returncode,
            " ".join(translated),
            (r.stderr or "").strip(),
        )


# ------------------------------------------------------------------
# Prerequisite checks
# ------------------------------------------------------------------


def _enable_epel(host: HostInfo) -> None:
    """Enable EPEL and the repo its packages depend on.

    EPEL has fakeroot, which check_prerequisites() needs, and the QEMU
    build deps.  A host that has them enabled already gets no change.
    """
    _run(["dnf", "install", "-y", "epel-release"], check=False)
    # The repo providing extra build deps (glib2-devel, pixman-devel,
    # etc.) has different names per EL major version:
    #   EL8  -> "powertools" (or "PowerTools" on early 8.x releases)
    #   EL9+ -> "crb"
    # See beads issue lustre_test_vms_v2-xr3. We code defensively:
    # try the expected name for the detected EL major first, then
    # fall back to the other known spellings so this works on any
    # Rocky/RHEL/Alma 8/9/10 host without needing an EL8 test rig.
    el_major = host.version.split(".", 1)[0] if host.version else ""
    if el_major == "8":
        crb_candidates = ["powertools", "PowerTools", "crb"]
    else:
        crb_candidates = ["crb", "powertools", "PowerTools"]
    for repo_name in crb_candidates:
        r = _run(
            ["dnf", "config-manager", "--set-enabled", repo_name],
            check=False,
            quiet=True,
        )
        if r.returncode == 0:
            log.info("Enabled repo %s", repo_name)
            break
    else:
        log.warning(
            "Could not enable CRB/PowerTools repo; tried %s. "
            "Packages from EPEL may fail to install.",
            ", ".join(crb_candidates),
        )


def _check_grub_modules(host: HostInfo) -> None:
    """GRUB's i386-pc and x86_64-efi modules, which `target export`
    installs the BIOS loader and builds the ESP loader from.  Directories
    rather than commands, so not in check_prerequisites' table.

    Without recommends: on Debian they pull in grub-efi-amd64-signed and
    with it a whole EFI bootloader stack the host does not boot from.
    """
    from ltvm_pkg import image_export

    missing = [m for m in image_export.grub_module_dirs() if not m[1].is_dir()]
    if not missing:
        return
    if not image_export.x86_grub_packaged():
        log.info("%s", image_export.X86_GRUB_NOTE)
        return
    for kind, d, apt, dnf in missing:
        pkg = apt if host.pkg_mgr == "apt" else dnf
        log.info(
            "Installing %s (GRUB %s modules for target export)...", pkg, kind
        )
        _pkg_install(host, pkg, no_recommends=True)
        if not d.is_dir():
            log.warning(
                "%s did not install; `ltvm target export` will fail until "
                "it does",
                pkg,
            )


def check_prerequisites(host: HostInfo) -> None:
    """Verify and install basic prerequisites."""
    from ltvm_pkg import image_export

    needed = {
        "curl": "curl",
        "tar": "tar",
        "make": "make",
        "gcc": "gcc",
        "ip": "iproute2" if host.pkg_mgr == "apt" else "iproute",
        "fakeroot": "fakeroot",
        "mke2fs": "e2fsprogs",
        # zstd: publish/fetch compress artifacts with it; gzip is too
        # weak on ext4 rootfs content (compresses ~2x) to fit within
        # GitHub's 2 GiB per-asset release cap.
        "zstd": "zstd",
        # Needed by `ltvm target export` (bootable-disk packaging).
        "parted": "parted",
        "mkfs.vfat": "dosfstools",
        ("grub-mkimage" if host.pkg_mgr == "apt" else "grub2-mkimage"): (
            "grub-common" if host.pkg_mgr == "apt" else "grub2-tools"
        ),
    }
    if image_export.x86_grub_packaged():
        needed["grub-install" if host.pkg_mgr == "apt" else "grub2-install"] = (
            "grub-pc-bin" if host.pkg_mgr == "apt" else "grub2-pc"
        )
    # Installed, but only warned about when they do not install.
    # --host-node binds guest memory with numactl when ltvm's QEMU was
    # built without libnuma (shmrdma_req), and works without it.
    optional = {"numactl": "numactl"}
    missing = []
    for cmd, pkg in {**needed, **optional}.items():
        if not shutil.which(cmd):
            missing.append(pkg)
    if missing:
        if host.pkg_mgr == "dnf":
            _enable_epel(host)
        log.info("Installing missing prerequisites: %s", " ".join(missing))
        _pkg_install(host, *missing)
        # Re-check.  _pkg_install only warns on failure, and nothing
        # verified the outcome -- so on a host with an unreachable
        # mirror `ltvm install` warned once about e.g. "zstd parted
        # grub2-pc" and then printed "Install complete." and exited 0.
        # The user found out much later, when `target fetch` died in
        # _check_zstd() or `target export` in _which_or_die().  Report
        # it now, while the mirror is still the obvious suspect.
        still_missing = [
            cmd
            for cmd, pkg in needed.items()
            if pkg in missing and not shutil.which(cmd)
        ]
        for cmd, pkg in optional.items():
            if pkg in missing and not shutil.which(cmd):
                log.warning(
                    "%s did not install; --host-node places guest memory "
                    "less exactly without it",
                    cmd,
                )
        if still_missing:
            raise RuntimeError(
                "required tool(s) still missing after install: "
                + ", ".join(sorted(still_missing))
                + "\n  The package manager reported a failure above "
                "(unreachable mirror? no such package on this distro?).\n"
                "  Install them by hand and re-run `ltvm install`."
            )

    _check_grub_modules(host)

    if not shutil.which("podman"):
        log.info("Installing podman (needed for container/image builds)...")
        _pkg_install(host, "podman")

    # iptables-nft is needed by the qemu-bridge.service NAT/FORWARD
    # rules.  EL9 ships it preinstalled; EL8 does not, so `ltvm install`
    # fails at the bridge step with "iptables: command not found" unless
    # we install it here (bug lustre_test_vms_v2-yh9).  The install in
    # setup_network() also covers this, but doing it here at the prereq
    # stage keeps failure modes consistent across EL8/EL9 and makes
    # `ltvm doctor` / partial-step runs work.  Only applies to dnf --
    # Debian/Ubuntu's `iptables` package uses nft transparently.
    if host.pkg_mgr == "dnf" and not shutil.which("iptables"):
        log.info("Installing iptables-nft (needed for host bridge NAT)...")
        _pkg_install(host, "iptables-nft")

    # python3-pyyaml needed by ltvm fetch/resolve
    try:
        import yaml  # noqa: F401
    except ImportError:
        log.info("Installing python3-pyyaml...")
        if host.pkg_mgr == "dnf":
            _pkg_install(host, "python3-pyyaml")
        elif host.pkg_mgr == "apt":
            _pkg_install(host, "python3-yaml")


def _detect_platform_hint() -> str:
    """Return a short hint about how to enable KVM on this platform."""
    if is_wsl2():
        return (
            "WSL2 detected. Needs Windows 11. In %UserProfile%\\.wslconfig "
            "on Windows:\n"
            "  [wsl2]\n"
            "  nestedVirtualization=true\n"
            "then run 'wsl --shutdown' and reopen the distribution."
        )
    # Check if we're inside a VM
    product = Path("/sys/class/dmi/id/product_name")
    if product.exists():
        name = product.read_text().strip().lower()
        if "virtualbox" in name:
            return "VirtualBox detected. Enable nested VT-x in VM settings."
        if "vmware" in name:
            return (
                "VMware detected. Enable 'Virtualize Intel VT-x' "
                "in VM processor settings."
            )
        if "kvm" in name or "qemu" in name:
            return (
                "KVM/QEMU guest detected. Ensure the host has:\n"
                "  options kvm_intel nested=1  (or kvm_amd)\n"
                "  <cpu mode='host-passthrough'/> in the VM XML"
            )
    hypervisor = Path("/sys/hypervisor/type")
    if hypervisor.exists():
        hv = hypervisor.read_text().strip()
        if hv == "xen":
            return "Xen detected. Use HVM mode with nested virt."
    # Azure/Hyper-V
    vendor = Path("/sys/class/dmi/id/sys_vendor")
    if vendor.exists() and "microsoft" in vendor.read_text().lower():
        return (
            "Hyper-V detected. From elevated PowerShell on the host:\n"
            "  Set-VMProcessor -VMName <name> "
            "-ExposeVirtualizationExtensions $true"
        )
    # Check for Apple Virtualization Framework / Parallels
    if vendor.exists():
        v = vendor.read_text().lower()
        if "apple" in v:
            return (
                "Apple Virtualization Framework detected. Nested KVM needs "
                "an M3 or later Mac, macOS 15+, and UTM 4.6+ with the VM's "
                "nested virtualization option on; see "
                "docs/NESTED_VIRTUALIZATION.md."
            )
        if "parallels" in v:
            return "Parallels detected. Enable nested virt in VM config."
    return "Check BIOS for VT-x/AMD-V, or enable nested virt if this is a VM."


def check_kvm(require: bool = True) -> bool:
    """Check for /dev/kvm.  Returns True if present."""
    if Path("/dev/kvm").exists():
        return True

    hint = _detect_platform_hint()
    doc_path = REPO_ROOT / "docs" / "NESTED_VIRTUALIZATION.md"
    msg = (
        "/dev/kvm not found -- KVM is required for ltvm VMs.\n"
        "\n"
        f"  {hint}\n"
        "\n"
        f"  Full guide: {doc_path}\n"
        "  (or see docs/NESTED_VIRTUALIZATION.md in the repo)"
    )
    if require:
        raise RuntimeError(msg)
    log.warning(msg)
    return False


# ------------------------------------------------------------------
# QEMU
# ------------------------------------------------------------------


def _qemu_installed_version(arch: str = "x86_64") -> str | None:
    """Return installed QEMU version string, or None."""
    _BINARY_MAP = {
        "x86_64": "qemu-system-x86_64",
        "aarch64": "qemu-system-aarch64",
    }
    binary_name = _BINARY_MAP.get(arch, f"qemu-system-{arch}")
    qemu = QEMU_PREFIX / "bin" / binary_name
    if not qemu.exists():
        return None
    try:
        r = _run_quiet([str(qemu), "--version"], check=False)
        m = re.search(r"version (\d+\.\d+\.\d+)", r.stdout)
        return m.group(1) if m else "unknown"
    except OSError:
        return None


def _install_qemu_path_profile() -> None:
    """Ensure /opt/qemu/bin is in PATH for all users."""
    profile = Path("/etc/profile.d/qemu-vms.sh")
    profile.write_text(
        f'# Added by ltvm setup\nexport PATH="{QEMU_PREFIX}/bin:$PATH"\n'
    )


# GitHub release tag and asset names for pre-built QEMU binaries
_QEMU_RELEASE_TAG = f"qemu-{QEMU_VERSION}"
_QEMU_GITHUB_REPO = "lustre-tools/lustre-test-vms"
# EL major versions for which we publish prebuilt QEMU tarballs on the
# GitHub release `qemu-<QEMU_VERSION>`.  Keep in sync with the assets
# actually uploaded -- running `gh release view qemu-<ver>` should list
# one `qemu-<ver>-el<N>.tar.gz` for each entry here.  EL8 is intentionally
# absent: building QEMU 9.2.2 needs Rocky 8 podman tooling that the CI
# publisher doesn't currently have set up (see CLAUDE.md "Rebuilding
# Pre-built QEMU Binaries" for the manual recipe).
_QEMU_PUBLISHED_EL_MAJORS = frozenset({"9", "10"})


def _is_el_host(host: HostInfo) -> bool:
    return host.id in ("rocky", "rhel", "centos", "almalinux")


def _fetch_prebuilt_qemu(host: HostInfo) -> bool:
    """Try to download pre-built QEMU binaries from GitHub.

    Returns True if installed successfully, False if not available.

    On EL hosts where no prebuilt asset is published (see
    _QEMU_PUBLISHED_EL_MAJORS) this raises RuntimeError with a clear
    message, rather than returning False and letting the caller fall
    through to a source build.  QEMU 9.2.2 fails to build on EL8 (glib,
    pixman, etc. too old -- see beads lustre_test_vms_v2-47m), so
    silently falling through produces a confusing compile failure far
    from the real problem.
    """
    if not _is_el_host(host):
        # No pre-built binary for non-EL hosts; apt path handles its own
        # QEMU via the system package, and source build is viable there.
        return False

    major = host.version.split(".")[0]
    asset = f"qemu-{QEMU_VERSION}-el{major}.tar.gz"

    if major not in _QEMU_PUBLISHED_EL_MAJORS:
        published = ", ".join(
            f"el{m}" for m in sorted(_QEMU_PUBLISHED_EL_MAJORS)
        )
        raise RuntimeError(
            f"No pre-built QEMU {QEMU_VERSION} asset published for "
            f"EL{major} (have: {published}).\n"
            f"\n"
            f"QEMU {QEMU_VERSION} cannot be built from source on EL{major} "
            f"(system glib2/pixman/etc. are too old).\n"
            f"\n"
            f"Ask a maintainer to build and publish {asset}:\n"
            f"  - Follow the 'Rebuilding Pre-built QEMU Binaries' recipe "
            f"in lustre-test-vms-v2/CLAUDE.md\n"
            f"  - Publish with: gh release upload {_QEMU_RELEASE_TAG} "
            f"{asset} --clobber\n"
            f"\n"
            f"Tracking: beads lustre_test_vms_v2-47m"
        )

    url = (
        f"https://github.com/{_QEMU_GITHUB_REPO}/releases/download/"
        f"{_QEMU_RELEASE_TAG}/{asset}"
    )

    log.info("Downloading pre-built QEMU %s for EL%s...", QEMU_VERSION, major)
    tmpdir = Path(tempfile.mkdtemp(prefix="qemu-fetch."))
    try:
        r = _run(
            ["curl", "-fsSL", url, "-o", str(tmpdir / asset)],
            check=False,
            quiet=True,
        )
        if r.returncode != 0:
            # EL major is in the published set but the download failed
            # (network, transient GitHub error, asset removed, ...).  Do
            # NOT silently fall through to a source build on EL: hard-fail
            # so the user knows to retry or investigate, instead of
            # watching an unrelated compile error.
            raise RuntimeError(
                f"Failed to download pre-built QEMU asset {asset} from "
                f"{url} (curl rc={r.returncode}).\n"
                f"Check network access to github.com, or retry.  "
                f"Do not fall back to a source build on EL hosts -- "
                f"required build deps may be too old."
            )

        # Verify the download before unpacking it as root.  Every other
        # artifact ltvm fetches is checked against a sha256 in its
        # manifest (release_package.fetch_target); this one was fetched
        # over curl and extracted straight into /opt as uid 0 with no
        # integrity check at all, and the post-extraction checks are
        # existence-only -- a truncated or substituted tarball that
        # still contains the binary and two firmware files passes them.
        _verify_qemu_asset(url, tmpdir / asset, asset)

        # Tarball is structured as a /opt/qemu overlay: bin/qemu-system-*,
        # bin/qemu-img, share/qemu/<firmware>.  Extract directly into
        # QEMU_PREFIX so firmware lands at the path QEMU was configured to
        # look for it (--prefix=/opt/qemu => looks at /opt/qemu/share/qemu/).
        QEMU_PREFIX.mkdir(parents=True, exist_ok=True)
        _run(
            [
                "tar",
                "xf",
                str(tmpdir / asset),
                "-C",
                str(QEMU_PREFIX),
                # We are uid 0 here: without this, tar restores the
                # uid/gid recorded in the archive.
                "--no-same-owner",
            ],
            check=True,
        )

        # Verify the x86_64 binary is present and supports microvm.
        qemu = QEMU_PREFIX / "bin" / "qemu-system-x86_64"
        if not qemu.exists():
            raise RuntimeError(
                f"Pre-built QEMU tarball is missing bin/qemu-system-x86_64 -- "
                f"GitHub release asset {asset} may be malformed"
            )
        r = _run_quiet([str(qemu), "-machine", "help"], check=False)
        if "microvm" not in r.stdout:
            raise RuntimeError(
                "Downloaded pre-built QEMU lacks microvm machine type -- "
                "this should not happen; the GitHub release asset may be corrupt"
            )

        # Verify firmware files are present.  QEMU was configured with
        # --prefix=/opt/qemu so it looks for firmware at share/qemu/.  Without
        # these files, microvm boots fail with cryptic "could not load PC
        # BIOS 'bios-microvm.bin'" errors at runtime, far from the install.
        firmware_dir = QEMU_PREFIX / "share" / "qemu"
        required_firmware = ("bios-microvm.bin", "linuxboot_dma.bin")
        missing = [
            f for f in required_firmware if not (firmware_dir / f).exists()
        ]
        if missing:
            raise RuntimeError(
                f"Pre-built QEMU tarball is missing firmware files: "
                f"{', '.join(missing)} (expected under {firmware_dir}). "
                f"The GitHub release asset {asset} was built without running "
                f"`make install` -- rebuild and re-upload using the updated "
                f"build instructions in CLAUDE.md."
            )

        log.info("Installed pre-built QEMU %s to %s", QEMU_VERSION, QEMU_PREFIX)
        return True
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _system_qemu_has_machine(
    binaries: tuple[str, ...],
    machine: str,
) -> str | None:
    """Return the first qemu binary in `binaries` that supports `machine`.

    Used to detect whether the system QEMU has microvm (x86_64) or
    virt (aarch64) machine support before falling back to a source build.
    """
    for binary in binaries:
        path = shutil.which(binary) or binary
        try:
            r = _run_quiet([path, "-machine", "help"], check=False)
            if r.returncode == 0 and machine in r.stdout:
                return path
        except (FileNotFoundError, OSError):
            continue
    return None


def _system_qemu_has_microvm() -> str | None:
    """Check if the system-packaged QEMU x86_64 has microvm support."""
    return _system_qemu_has_machine(
        ("qemu-system-x86_64", "qemu-kvm", "/usr/libexec/qemu-kvm"),
        "microvm",
    )


def _system_qemu_has_virt() -> str | None:
    """Check if the system-packaged QEMU aarch64 has virt machine support."""
    binaries: tuple[str, ...] = ("qemu-system-aarch64",)
    if _host_qemu_arch() == "aarch64":
        # EL's qemu-kvm is the host's own arch.  Not asked on x86_64,
        # where "virt" could match text in its machine list.
        binaries += ("/usr/libexec/qemu-kvm",)
    return _system_qemu_has_machine(binaries, "virt")


def _host_qemu_arch() -> str:
    """The guest arch this host's KVM runs: aarch64 on an arm64 host,
    x86_64 on any other.  The other arch is emulated (TCG)."""
    return "aarch64" if platform.machine() in ("aarch64", "arm64") else "x86_64"


# The machine type ltvm boots each guest arch on.
_QEMU_MACHINE = {"x86_64": "microvm", "aarch64": "virt"}


def _find_system_qemu(arch: str) -> str | None:
    """A system QEMU that boots *arch* guests on ltvm's machine type."""
    if arch == "aarch64":
        return _system_qemu_has_virt()
    return _system_qemu_has_microvm()


def _system_qemu_package(host: HostInfo, arch: str) -> str:
    """The package with the system QEMU for *arch* guests."""
    if host.pkg_mgr == "dnf":
        # qemu-kvm is the host's own arch only.
        if arch == _host_qemu_arch():
            return "qemu-kvm"
        return f"qemu-system-{arch}"
    return "qemu-system-arm" if arch == "aarch64" else "qemu-system-x86"


def _pkg_available(host: HostInfo, pkg: str) -> bool:
    """Can the host's package manager install *pkg*?

    EL has no QEMU package for a foreign arch, even with EPEL.
    """
    if host.pkg_mgr != "dnf":
        return True
    r = _run(["dnf", "-q", "list", "--available", pkg], check=False, quiet=True)
    return r.returncode == 0


def _brew_qemu_prefix() -> Path | None:
    """Return the Homebrew prefix for the qemu package, or None."""
    brew = shutil.which("brew")
    if not brew:
        return None
    r = _run_quiet([brew, "--prefix", "qemu"], check=False)
    if r.returncode != 0 or not r.stdout.strip():
        return None
    p = Path(r.stdout.strip())
    if not (p / "bin" / "qemu-system-x86_64").exists():
        return None
    return p


def _brew_socket_vmnet_prefix() -> Path | None:
    """Return the Homebrew prefix for the socket_vmnet package, or None.

    The standard Homebrew locations are tried before running brew, which
    refuses to run when the real and effective uids differ.  That is
    exactly how `sudo ltvm` asks rootless.readiness() whether the user
    could run the VM: with brew failing there, the socket was looked for
    at /var/run, the user was judged not ready, and the VM was started
    as root instead of being handed back to them.
    """
    for root in (
        os.environ.get("HOMEBREW_PREFIX"),
        "/opt/homebrew",
        "/usr/local",
    ):
        if not root:
            continue
        p = Path(root) / "opt" / "socket_vmnet"
        if (p / "bin" / "socket_vmnet").exists():
            return p
    brew = shutil.which("brew")
    if not brew:
        return None
    r = _run_quiet([brew, "--prefix", "socket_vmnet"], check=False)
    if r.returncode != 0 or not r.stdout.strip():
        return None
    p = Path(r.stdout.strip())
    if not (p / "bin" / "socket_vmnet").exists():
        return None
    return p


def socket_vmnet_path() -> Path | None:
    """Return the path to the socket_vmnet daemon binary, or None."""
    prefix = _brew_socket_vmnet_prefix()
    if prefix is None:
        return None
    return prefix / "bin" / "socket_vmnet"


def socket_vmnet_socket_path() -> Path:
    """Return the Unix socket path that the socket_vmnet daemon listens on.

    Defaults to ``<brew-prefix>/var/run/socket_vmnet`` when socket_vmnet is
    installed via Homebrew (per the Lima convention), falling back to
    ``/var/run/socket_vmnet`` otherwise.  Overridable via
    ``LTVM_VMNET_SOCKET`` for custom daemon layouts.
    """
    env = os.environ.get("LTVM_VMNET_SOCKET")
    if env:
        return Path(env)
    prefix = _brew_socket_vmnet_prefix()
    if prefix is not None:
        return prefix / "var" / "run" / "socket_vmnet"
    return Path("/var/run/socket_vmnet")


def install_sshpass_macos(force: bool = False) -> None:
    """Install sshpass on macOS via Homebrew.

    sshpass is invoked by deploy/wait_for_ssh/run_ssh to talk to
    freshly-booted VMs that only have password auth (root/initial0)
    until ssh-key provisioning lands.  Without it, ``ltvm create``
    fails right after boot with ``[Errno 2] No such file or directory:
    'sshpass'`` and rolls back the whole VM.
    """
    if shutil.which("sshpass") and not force:
        return
    brew = shutil.which("brew")
    if not brew:
        raise RuntimeError(
            "Homebrew not found. Install it from https://brew.sh, "
            "then run: brew install sshpass"
        )
    log.info("Installing sshpass via Homebrew...")
    _run([brew, "install", "sshpass"])
    if not shutil.which("sshpass"):
        raise RuntimeError(
            "brew install sshpass succeeded but sshpass not on PATH"
        )


def install_socket_vmnet_macos(force: bool = False) -> None:
    """Install socket_vmnet on macOS via Homebrew.

    socket_vmnet (from the Lima project) runs as a privileged daemon and
    provides vmnet-shared networking to unprivileged QEMU processes.
    """
    brew_prefix = _brew_socket_vmnet_prefix()
    if brew_prefix and not force:
        log.info(
            "socket_vmnet already installed at %s/bin/socket_vmnet",
            brew_prefix,
        )
        return

    brew = shutil.which("brew")
    if not brew:
        raise RuntimeError(
            "Homebrew not found. Install it from https://brew.sh, "
            "then run: brew install socket_vmnet"
        )
    log.info("Installing socket_vmnet via Homebrew...")
    _run([brew, "install", "socket_vmnet"])
    brew_prefix = _brew_socket_vmnet_prefix()
    if not brew_prefix:
        raise RuntimeError(
            "brew install socket_vmnet succeeded but socket_vmnet binary not "
            "found in the expected Homebrew prefix. "
            "Check: brew --prefix socket_vmnet"
        )
    log.info("socket_vmnet installed at %s/bin/socket_vmnet", brew_prefix)


def _render_socket_vmnet_plist() -> str:
    """Render the launchd plist from the template, substituting paths."""
    bin_path = socket_vmnet_path()
    if bin_path is None:
        raise RuntimeError(
            "socket_vmnet binary not found -- run `ltvm install` or "
            "`brew install socket_vmnet` first"
        )
    sock_path = socket_vmnet_socket_path()
    template = (
        HOST_CONFIG_DIR / f"{SOCKET_VMNET_PLIST_LABEL}.plist"
    ).read_text()
    return (
        template.replace("@SOCKET_VMNET_BIN@", str(bin_path))
        .replace("@SOCKET_VMNET_SOCKET@", str(sock_path))
        .replace("@VMNET_GATEWAY@", DEFAULT_VMNET_GATEWAY)
        .replace("@SOCKET_GROUP@", _socket_vmnet_group())
    )


def _socket_vmnet_group() -> str:
    """The group the socket_vmnet socket is made for.

    ltvm's own group, whose members run VMs without sudo: socket_vmnet's
    default, staff, is every local account's group but not a
    directory-service account's, which on a Mac bound to one leaves
    nobody able to use the socket.  staff while the group does not exist
    yet, since socket_vmnet will not start with a group it cannot find.
    """
    import grp

    from ltvm_pkg import rootless

    try:
        grp.getgrnam(rootless.GROUP)
    except KeyError:
        return "staff"
    return rootless.GROUP


def _launchd_loaded(label: str) -> bool:
    """True if launchd has the system job *label* loaded."""
    r = _run_quiet(["launchctl", "print", f"system/{label}"], check=False)
    return r.returncode == 0


# install(1) owner arguments for a macOS file only root may change.
_ROOT_WHEEL = ("-o", "root", "-g", "wheel")


def _sudo_install_text(text: str, dest: Path, mode: str, *args: str) -> None:
    """Write *text* to root-owned *dest* with `sudo install -m MODE ARGS`."""
    with tempfile.NamedTemporaryFile(mode="w", delete=False) as tf:
        tf.write(text)
        tmp = tf.name
    try:
        _sudo_run(["install", "-m", mode, *args, tmp, str(dest)])
    finally:
        Path(tmp).unlink(missing_ok=True)


def _launchd_replace(label: str, plist: Path, wait: float = 15.0) -> None:
    """Load *plist* as system job *label*, unloading the old one first.

    ``launchctl bootout`` returns before launchd has taken the job away.
    Asking whether it is still loaded right after says yes, which is how
    a rewritten plist used to leave its daemon unloaded -- booted out, and
    then not bootstrapped because it "was loaded" -- and bootstrapping
    straight away can fail while the old job is still going.  So wait
    for it to go, then bootstrap.
    """
    import time

    if _launchd_loaded(label):
        _sudo_run(["launchctl", "bootout", f"system/{label}"], check=False)
        deadline = time.monotonic() + wait
        while _launchd_loaded(label) and time.monotonic() < deadline:
            time.sleep(0.2)
    _sudo_run(["launchctl", "bootstrap", "system", str(plist)])


def _socket_vmnet_daemon_loaded() -> bool:
    """Return True if launchd has the socket_vmnet job loaded."""
    r = _run_quiet(
        ["launchctl", "print", f"system/{SOCKET_VMNET_PLIST_LABEL}"],
        check=False,
    )
    return r.returncode == 0


def socket_vmnet_reachable() -> bool:
    """Return True if the socket_vmnet socket exists and is a UNIX socket."""
    import stat as _stat

    sock = socket_vmnet_socket_path()
    try:
        mode = sock.stat().st_mode
        return _stat.S_ISSOCK(mode)
    except (OSError, TypeError):
        return False


def install_socket_vmnet_launchd_macos(force: bool = False) -> None:
    """Install and load the socket_vmnet launchd plist.

    Mirrors Lima's approach: a root-owned LaunchDaemon that starts at load
    and stays up (KeepAlive=true).  Only installed when the user runs
    `ltvm install`, so laptops that never do pay nothing.
    """
    desired = _render_socket_vmnet_plist()
    needs_write = True
    if SOCKET_VMNET_PLIST_PATH.exists() and not force:
        try:
            if SOCKET_VMNET_PLIST_PATH.read_text() == desired:
                needs_write = False
        except OSError:
            pass

    if needs_write:
        _sudo_prime(f"Installing {SOCKET_VMNET_PLIST_PATH} requires root")
        _sudo_run(["mkdir", "-p", "/var/log/socket_vmnet"])
        # The socket_vmnet brew package doesn't create its var/run dir,
        # but the daemon binds its Unix socket there -- without this
        # mkdir the plist boots, fails ENOENT on bind(), and respawns
        # forever ("ERROR| socket_bindlisten: No such file or directory").
        _sudo_run(["mkdir", "-p", str(socket_vmnet_socket_path().parent)])
        _sudo_install_text(
            desired, SOCKET_VMNET_PLIST_PATH, "0644", *_ROOT_WHEEL
        )
        log.info("Installed %s", SOCKET_VMNET_PLIST_PATH)
        _launchd_replace(SOCKET_VMNET_PLIST_LABEL, SOCKET_VMNET_PLIST_PATH)
        log.info("Loaded %s", SOCKET_VMNET_PLIST_LABEL)
    elif not _socket_vmnet_daemon_loaded():
        _sudo_prime("Loading the socket_vmnet launchd job requires root")
        _sudo_run(
            ["launchctl", "bootstrap", "system", str(SOCKET_VMNET_PLIST_PATH)]
        )
        log.info("Loaded %s", SOCKET_VMNET_PLIST_LABEL)
    else:
        log.info("%s already loaded", SOCKET_VMNET_PLIST_LABEL)


def _dnsmasq_daemon_loaded() -> bool:
    r = _run_quiet(
        ["launchctl", "print", f"system/{DNSMASQ_PLIST_LABEL}"],
        check=False,
    )
    return r.returncode == 0


def _brew_dnsmasq_bin() -> Path | None:
    brew = shutil.which("brew")
    if not brew:
        return None
    r = _run_quiet([brew, "--prefix", "dnsmasq"], check=False)
    if r.returncode != 0 or not r.stdout.strip():
        return None
    bin_path = Path(r.stdout.strip()) / "sbin" / "dnsmasq"
    return bin_path if bin_path.exists() else None


def install_dnsmasq_macos(force: bool = False) -> None:
    """Install dnsmasq + a launchd job that binds it to the
    socket_vmnet gateway IP, so guests can resolve each other by name.

    Without this, VM ``resolv.conf`` points at fc_gw (192.168.105.1)
    where nothing answers DNS on macOS, and ``ssh co1-mds`` from one
    VM to another silently fails to resolve.  Linux uses the
    qemu-bridge dnsmasq for the same job.
    """
    bin_path = _brew_dnsmasq_bin()
    if bin_path is None or force:
        brew = shutil.which("brew")
        if not brew:
            raise RuntimeError(
                "Homebrew not found. Install it from https://brew.sh, "
                "then run: brew install dnsmasq"
            )
        log.info("Installing dnsmasq via Homebrew...")
        _run([brew, "install", "dnsmasq"])
        bin_path = _brew_dnsmasq_bin()
        if bin_path is None:
            raise RuntimeError(
                "brew install dnsmasq succeeded but dnsmasq binary "
                "not found in the expected Homebrew prefix."
            )

    desired_conf = (
        (HOST_CONFIG_DIR / "ltvm-dnsmasq-macos.conf")
        .read_text()
        .replace("@VMNET_GATEWAY@", DEFAULT_VMNET_GATEWAY)
        .replace("@HOSTS_DIR@", str(VM_DIR / "hosts.d"))
    )
    desired_plist = (
        (HOST_CONFIG_DIR / f"{DNSMASQ_PLIST_LABEL}.plist")
        .read_text()
        .replace("@DNSMASQ_BIN@", str(bin_path))
        .replace("@DNSMASQ_CONF@", str(DNSMASQ_CONF_PATH))
        .replace("@DNSMASQ_PID@", str(DNSMASQ_PID_PATH))
    )

    needs_reload = False

    # Conf file: write under sudo with root:wheel 0644.
    cur_conf = (
        DNSMASQ_CONF_PATH.read_text() if DNSMASQ_CONF_PATH.exists() else ""
    )
    if cur_conf != desired_conf or force:
        _sudo_prime(f"Installing {DNSMASQ_CONF_PATH} requires root")
        _sudo_run(["mkdir", "-p", str(DNSMASQ_CONF_PATH.parent)])
        _sudo_install_text(
            desired_conf, DNSMASQ_CONF_PATH, "0644", *_ROOT_WHEEL
        )
        log.info("Installed %s", DNSMASQ_CONF_PATH)
        needs_reload = True

    # Plist: same pattern as socket_vmnet.  bootout-then-bootstrap
    # when the plist contents change so launchd picks up the new
    # ProgramArguments.
    cur_plist = (
        DNSMASQ_PLIST_PATH.read_text() if DNSMASQ_PLIST_PATH.exists() else ""
    )
    if cur_plist != desired_plist or force:
        _sudo_prime(f"Installing {DNSMASQ_PLIST_PATH} requires root")
        _sudo_run(["mkdir", "-p", "/var/log/ltvm-dnsmasq"])
        _sudo_install_text(
            desired_plist, DNSMASQ_PLIST_PATH, "0644", *_ROOT_WHEEL
        )
        log.info("Installed %s", DNSMASQ_PLIST_PATH)
        # A fresh start reads the new conf too: no reload after it.
        _launchd_replace(DNSMASQ_PLIST_LABEL, DNSMASQ_PLIST_PATH)
        log.info("Loaded %s", DNSMASQ_PLIST_LABEL)
    elif not _dnsmasq_daemon_loaded():
        _sudo_prime("Loading the ltvm-dnsmasq launchd job requires root")
        _sudo_run(["launchctl", "bootstrap", "system", str(DNSMASQ_PLIST_PATH)])
        log.info("Loaded %s", DNSMASQ_PLIST_LABEL)
    elif needs_reload:
        _sudo_run(
            ["launchctl", "kickstart", "-k", f"system/{DNSMASQ_PLIST_LABEL}"]
        )


def install_dnsmasq_reload_macos(force: bool = False) -> None:
    """Install the LaunchDaemon that reloads dnsmasq when hosts.d changes.

    dnsmasq runs as root, so a user registering a VM cannot signal it,
    and Homebrew's build has no inotify to notice the new file itself.
    launchd watches the directory and runs a root-owned script that
    sends the SIGHUP; the job runs a fixed command and reads nothing a
    user wrote.  The script has a name of its own so that Login Items
    shows ltvm-dnsmasq-reload, not launchctl.
    """
    from ltvm_pkg import rootless

    path = rootless.DNSMASQ_RELOAD_PLIST
    label = rootless.DNSMASQ_RELOAD_LABEL
    script = rootless.DNSMASQ_RELOAD_SCRIPT
    script_text = (HOST_CONFIG_DIR / script.name).read_text()
    desired = (
        (HOST_CONFIG_DIR / f"{label}.plist")
        .read_text()
        .replace("@HOSTS_DIR@", str(VM_DIR / "hosts.d"))
        .replace("@RELOAD_SCRIPT@", str(script))
    )
    # Root runs the script: the text alone is not enough, nobody else may
    # be able to change it.
    script_ok = (
        rootless.read_or_empty(script) == script_text
        and rootless.root_only(script)
        and rootless.root_only(script.parent)
    )
    plist_ok = rootless.read_or_empty(path) == desired
    loaded = _launchd_loaded(label)
    if script_ok and plist_ok and loaded and not force:
        log.info("%s already loaded", label)
        return
    _sudo_prime(f"Installing {path} requires root")
    if force or not script_ok:
        _sudo_run(
            ["install", "-d", "-m", "0755", *_ROOT_WHEEL, str(script.parent)]
        )
        _sudo_install_text(script_text, script, "0755", *_ROOT_WHEEL)
    # launchd runs the script afresh each time: a new script alone needs
    # no reload.
    if force or not plist_ok or not loaded:
        _sudo_install_text(desired, path, "0644", *_ROOT_WHEEL)
        _launchd_replace(label, path)
        log.info("Loaded %s", label)


def _setup_shared_vm_dirs_macos() -> None:
    """Give the ltvm group the VM directories, as on Linux.

    See ltvm_pkg.rootless.  Runs as the user, elevating each step.
    """
    import getpass
    import grp

    from ltvm_pkg import rootless

    _sudo_prime("Sharing the VM directories with the ltvm group needs root")
    try:
        grp.getgrnam(rootless.GROUP)
    except KeyError:
        _sudo_run(
            [
                "dseditgroup",
                "-o",
                "create",
                "-r",
                "ltvm VM users",
                rootless.GROUP,
            ]
        )
        log.info("Created group %s", rootless.GROUP)
    dirs = [VM_DIR, VM_DIR / "overlays", VM_DIR / "sockets", VM_DIR / "hosts.d"]
    for d in dirs:
        if d.is_symlink():
            raise RuntimeError(f"{d} is a symlink; refusing to share it")
    _sudo_run(["mkdir", "-p", *(str(d) for d in dirs)])
    # -h: act on a link planted since the check, never on its target.
    _sudo_run(
        ["chown", "-h", f"root:{rootless.GROUP}", *(str(d) for d in dirs)]
    )
    _sudo_run(
        [
            "chmod",
            "-h",
            f"{rootless.SHARED_DIR_MODE:o}",
            *(str(d) for d in dirs),
        ]
    )

    user = getpass.getuser()
    member = _run_quiet(
        ["dseditgroup", "-o", "checkmember", "-m", user, rootless.GROUP],
        check=False,
    )
    if member.returncode != 0:
        _sudo_run(
            [
                "dseditgroup",
                "-o",
                "edit",
                "-a",
                user,
                "-t",
                "user",
                rootless.GROUP,
            ]
        )
        log.info(
            "Added %s to %s -- open a new terminal if VMs still need sudo",
            user,
            rootless.GROUP,
        )


def ensure_socket_vmnet_running() -> None:
    """Ensure the socket_vmnet daemon is reachable before launching a VM.

    Safe to call repeatedly: no-op when the socket is already reachable.
    If the plist is installed but the daemon isn't running, loads or
    kickstarts it and waits briefly for the socket to appear.
    """
    if socket_vmnet_reachable():
        return

    if SOCKET_VMNET_PLIST_PATH.exists():
        if not _socket_vmnet_daemon_loaded():
            log.info("socket_vmnet not loaded; loading launchd job...")
            _sudo_prime("Loading the socket_vmnet launchd job requires root")
            _sudo_run(
                [
                    "launchctl",
                    "bootstrap",
                    "system",
                    str(SOCKET_VMNET_PLIST_PATH),
                ],
                check=False,
            )
        else:
            _sudo_run(
                [
                    "launchctl",
                    "kickstart",
                    f"system/{SOCKET_VMNET_PLIST_LABEL}",
                ],
                check=False,
            )
        import time as _time

        for _ in range(50):
            if socket_vmnet_reachable():
                return
            _time.sleep(0.1)

    raise RuntimeError(
        f"socket_vmnet is not reachable at {socket_vmnet_socket_path()}.\n"
        f"VMs on macOS need the socket_vmnet daemon running.\n"
        f"Fix with:\n"
        f"  ltvm install          # installs + loads the launchd plist\n"
        f"or manually:\n"
        f"  sudo launchctl bootstrap system {SOCKET_VMNET_PLIST_PATH}"
    )


def _podman_machine_list_macos() -> list[dict[str, Any]]:
    """Return `podman machine list --format json` parsed, or [] on failure."""
    try:
        r = subprocess.run(
            ["podman", "machine", "list", "--format", "json"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0 or not r.stdout.strip():
        return []
    try:
        parsed = json.loads(r.stdout)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return parsed


PODMAN_MACHINE_MEMORY_MIB = 4096
"""Floor for podman machine memory (MiB).

Cross-compiling a RHEL kernel with module BTF runs pahole on every .ko
in parallel; peak RSS easily clears 3 GB on the largest modules
(amdgpu.ko in particular).  At podman's 2 GB default the OOM killer
takes out the BTF step and the build fails with cryptic Error 137.
4 GB has headroom for parallel pahole + ld + cc1 without thrashing.
"""


def _podman_machine_memory(name: str) -> int | None:
    try:
        r = subprocess.run(
            [
                "podman",
                "machine",
                "inspect",
                name,
                "--format",
                "{{.Resources.Memory}}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0 or not r.stdout.strip():
        return None
    try:
        return int(r.stdout.strip())
    except ValueError:
        return None


LTVM_PODMAN_PROVIDER = "applehv"
"""podman machine backend ltvm pins on macOS.

applehv is Apple's native Hypervisor.framework: built into macOS, needs no
helper binary, and works on Intel and Apple Silicon.  The alternative,
libkrun, drives the VM through a separate ``krunkit`` executable and exists
only to add GPU passthrough -- which ltvm's build VM never uses.  Recent
podman / Podman Desktop default to libkrun on Apple Silicon, and a krunkit
that is missing or (typically when installed via Homebrew) only half-working
kills ``podman machine start`` with the opaque::

    Error: krunkit exited unexpectedly with exit code 2

Pinning applehv sidesteps that whole failure mode.
"""

_PODMAN_PROVIDER_CONF = (
    Path.home()
    / ".config"
    / "containers"
    / "containers.conf.d"
    / "ltvm-machine-provider.conf"
)


def _pin_podman_provider_applehv() -> None:
    """Make applehv podman's durable default machine provider.

    Writes a ``containers.conf.d`` drop-in -- the persistent, shell-
    independent equivalent of ``export CONTAINERS_MACHINE_PROVIDER=applehv``
    -- so every podman invocation (ltvm's and the user's own) agrees on the
    backend.  Best-effort: a failure here is logged, not fatal, since the
    init/start paths also pass the provider via the environment.
    """
    body = (
        "# Managed by ltvm.  Pin podman machine to Apple's native\n"
        "# Hypervisor.framework backend; libkrun/krunkit is GPU-only and a\n"
        "# frequent source of 'krunkit exited unexpectedly' start failures.\n"
        "# Delete this file to let podman choose its own default again.\n"
        "[machine]\n"
        f'provider = "{LTVM_PODMAN_PROVIDER}"\n'
    )
    try:
        if (
            _PODMAN_PROVIDER_CONF.is_file()
            and _PODMAN_PROVIDER_CONF.read_text() == body
        ):
            return
        _PODMAN_PROVIDER_CONF.parent.mkdir(parents=True, exist_ok=True)
        _PODMAN_PROVIDER_CONF.write_text(body)
        log.info(
            "Pinned podman machine provider to %s (%s)",
            LTVM_PODMAN_PROVIDER,
            _PODMAN_PROVIDER_CONF,
        )
    except OSError as e:
        log.warning(
            "could not pin podman provider to %s: %s",
            LTVM_PODMAN_PROVIDER,
            e,
        )


def _podman_provider_env(
    provider: str = LTVM_PODMAN_PROVIDER,
) -> dict[str, str]:
    """os.environ with CONTAINERS_MACHINE_PROVIDER forced to *provider*."""
    return dict(os.environ, CONTAINERS_MACHINE_PROVIDER=provider)


def _podman_machine_init_applehv() -> None:
    log.info(
        "Initializing podman machine on the %s backend "
        "(podman machine init --memory=%s)...",
        LTVM_PODMAN_PROVIDER,
        PODMAN_MACHINE_MEMORY_MIB,
    )
    _run(
        [
            "podman",
            "machine",
            "init",
            "--memory",
            str(PODMAN_MACHINE_MEMORY_MIB),
        ],
        env=_podman_provider_env(),
    )


def _default_or_first(
    machines: list[dict[str, Any]],
) -> dict[str, Any] | None:
    for m in machines:
        if m.get("Default"):
            return m
    return machines[0] if machines else None


def install_podman_macos(force: bool = False) -> bool:
    """Install podman on macOS and ensure a podman machine is running.

    Returns True if this call started (or initialized+started) the machine,
    False if it was already running.  Idempotent and safe to re-run.

    ltvm pins the applehv backend (see :data:`LTVM_PODMAN_PROVIDER`): on
    Apple Silicon podman otherwise defaults to libkrun, whose krunkit helper
    routinely fails to start, and ltvm never needs its GPU support.
    """
    if not shutil.which("podman"):
        brew = shutil.which("brew")
        if not brew:
            raise RuntimeError(
                "Homebrew not found. Install it from https://brew.sh, "
                "then run: brew install podman"
            )
        log.info("Installing podman via Homebrew...")
        _run([brew, "install", "podman"])
    elif not force:
        log.info("podman already installed")

    # Make applehv the durable default before touching any machine, so this
    # call -- and every later podman command -- targets the same backend.
    _pin_podman_provider_applehv()

    machines = _podman_machine_list_macos()
    # Machines ltvm can drive as-is: applehv, or anything not *explicitly*
    # libkrun (older podman may omit VMType -- never destroy what we cannot
    # positively identify as the broken backend).
    libkrun = [m for m in machines if m.get("VMType") == "libkrun"]
    usable = [m for m in machines if m.get("VMType") != "libkrun"]

    if not usable:
        # The only machine(s) present are on libkrun -- the backend that
        # fails to start without a working krunkit -- so retire them and
        # build an applehv replacement.  When a usable machine also exists
        # we skip this entirely and leave any libkrun machine untouched.
        for m in libkrun:
            nm = m.get("Name") or "podman-machine-default"
            log.warning(
                "Retiring podman machine '%s' on the libkrun provider; ltvm "
                "pins applehv.  Re-create it yourself if you need libkrun.",
                nm,
            )
            prov_env = _podman_provider_env("libkrun")
            _run(["podman", "machine", "stop", nm], check=False, env=prov_env)
            _run(
                ["podman", "machine", "rm", "--force", nm],
                check=False,
                env=prov_env,
            )
        _podman_machine_init_applehv()
        machines = _podman_machine_list_macos()
        usable = [m for m in machines if m.get("VMType") != "libkrun"]
    else:
        # Bump under-provisioned machines so cross kernel builds don't OOM.
        for m in usable:
            name = m.get("Name") or "podman-machine-default"
            mem = _podman_machine_memory(name)
            if mem is None or mem >= PODMAN_MACHINE_MEMORY_MIB:
                continue
            log.info(
                f"Bumping {name} memory: {mem} -> "
                f"{PODMAN_MACHINE_MEMORY_MIB} MiB (kernel BTF needs headroom)"
            )
            running = bool(m.get("Running"))
            if running:
                _run(
                    ["podman", "machine", "stop", name],
                    env=_podman_provider_env(),
                )
            _run(
                [
                    "podman",
                    "machine",
                    "set",
                    name,
                    "--memory",
                    str(PODMAN_MACHINE_MEMORY_MIB),
                ],
                env=_podman_provider_env(),
            )
            if running:
                _run(
                    ["podman", "machine", "start", name],
                    env=_podman_provider_env(),
                )
                m["Running"] = True

    target = _default_or_first(usable)
    if target is not None and target.get("Running"):
        log.info("podman machine already running")
        return False

    name = (target.get("Name") if target else None) or "podman-machine-default"
    log.info("Starting podman machine (podman machine start)...")
    _run(["podman", "machine", "start", name], env=_podman_provider_env())
    return True


def should_stop_podman_machine_macos() -> bool:
    """Return True if it's safe to auto-stop the podman machine.

    Safe means: no containers running, or every running container uses an
    ltvm build image (tag starts with 'ltvm-build-' or 'ltvm-').  If any
    non-ltvm container is running the user is doing other podman work, so
    we leave the machine up.
    """
    try:
        r = subprocess.run(
            ["podman", "ps", "--format", "json"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if r.returncode != 0:
        return False
    try:
        parsed = json.loads(r.stdout or "[]")
    except json.JSONDecodeError:
        return False
    if not isinstance(parsed, list):
        return False
    if not parsed:
        return True
    for c in parsed:
        images: list[str] = []
        img = c.get("Image")
        if isinstance(img, str):
            images.append(img)
        names = c.get("ImageName") or c.get("Names")
        if isinstance(names, list):
            images.extend(n for n in names if isinstance(n, str))
        elif isinstance(names, str):
            images.append(names)
        if not images:
            return False
        if not all(_is_ltvm_image_tag(t) for t in images):
            return False
    return True


def _is_ltvm_image_tag(tag: str) -> bool:
    """Return True if the image tag is an ltvm-produced build image."""
    base = tag.rsplit("/", 1)[-1]
    return base.startswith("ltvm-build-") or base.startswith("ltvm-")


def stop_podman_machine_macos() -> None:
    """Stop the podman machine; log and swallow errors."""
    log.info("Stopping podman machine (podman machine stop)...")
    try:
        _run(["podman", "machine", "stop"], check=False, quiet=True)
    except OSError as e:
        log.warning("podman machine stop failed: %s", e)


def _podman_lock_path() -> Path:
    return Path(tempfile.gettempdir()) / f"ltvm-podman-{os.getuid()}.lock"


def _podman_file(suffix: str) -> Path:
    """A file beside the usage lock (so the tests' isolation covers it)."""
    lock = _podman_lock_path()
    return lock.with_name(f"{lock.stem}.{suffix}")


#: Seconds the machine stays up after the last ltvm used it, when the
#: environment does not say (LTVM_PODMAN_IDLE_STOP; 0 stops at once).
PODMAN_IDLE_STOP_DEFAULT = 1800


def podman_idle_stop_delay() -> int:
    """LTVM_PODMAN_IDLE_STOP as whole seconds, or the default."""
    raw = os.environ.get("LTVM_PODMAN_IDLE_STOP", "").strip()
    if not raw:
        return PODMAN_IDLE_STOP_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        log.warning(
            "LTVM_PODMAN_IDLE_STOP=%r is not a whole number of seconds; "
            "using %d",
            raw,
            PODMAN_IDLE_STOP_DEFAULT,
        )
        return PODMAN_IDLE_STOP_DEFAULT
    return value


def touch_podman_use(path: Path | None = None) -> None:
    """Note that an ltvm process used podman just now."""
    path = path or _podman_file("last-use")
    with contextlib.suppress(OSError):
        path.touch()
        os.utime(path)


def podman_idle_seconds() -> float:
    """Seconds since any ltvm process last used podman (0 if unknown)."""
    try:
        return max(0.0, time.time() - _podman_file("last-use").stat().st_mtime)
    except OSError:
        return 0.0


def schedule_idle_stop() -> None:
    """Have the machine stopped once no ltvm has used it for a while.

    Stopping it the moment each build finished restarted it 25-35 times
    a day here, each start costing ~25 s and the page cache, and each
    one a chance at the failed start check_podman_machine_macos()
    repairs.  A detached waiter (``python -m ltvm_pkg.podman_idle``)
    stops it after podman_idle_stop_delay() seconds without use instead;
    one waiter serves every build, the rest exit at once.
    """
    repo = Path(__file__).resolve().parent.parent
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(repo), env.get("PYTHONPATH", "")) if p
    )
    try:
        with open(_podman_file("idle.log"), "ab") as out:
            subprocess.Popen(
                [sys.executable, "-m", "ltvm_pkg.podman_idle"],
                cwd=str(repo),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=out,
                start_new_session=True,
            )
    except OSError as e:
        log.debug("podman idle stop not scheduled: %s", e)


# This process's shared hold on the usage lock, or None.  Taken by the
# first podman use and kept until the process exits or the auto-stop
# turns it exclusive.
_usage_fd: int | None = None


def hold_podman_usage() -> None:
    """Hold the podman usage lock, shared, for the rest of this process.

    The macOS machine auto-stop stops the machine only when it can take
    this lock exclusively, so every ltvm process using podman holds it
    from before its first podman command -- the preflight that finds or
    starts the machine included -- until it exits.  The `podman ps`
    guard alone cannot see a concurrent ltvm invocation that is
    mid-`podman build`, mid-load or mid-pull, and a hold taken only
    after the preflight left a window in which another build's
    auto-stop stopped the machine this one had just found running
    ("server probably quit: unexpected EOF", "Cannot connect to
    Podman").  Waits while an auto-stop is stopping the machine.
    Idempotent; a no-op off macOS.
    """
    global _usage_fd
    if _usage_fd is not None or not is_macos():
        return
    try:
        fd = os.open(_podman_lock_path(), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
    except OSError:
        os.close(fd)
        return
    _usage_fd = fd
    # The idle stop counts from the last use, which is when the
    # process ends: a build may hold the machine for an hour.
    last_use = _podman_file("last-use")
    touch_podman_use(last_use)
    atexit.register(touch_podman_use, last_use)


@contextlib.contextmanager
def podman_usage_lock() -> Iterator[None]:
    """Hold the podman usage lock for (at least) the block."""
    hold_podman_usage()
    yield


@contextlib.contextmanager
def podman_idle_lock() -> Iterator[bool]:
    """Turn this process's hold exclusive, without waiting.

    Yields True when no other process holds the lock: the machine may
    then be stopped inside the block, and another ltvm's
    :func:`hold_podman_usage` waits until the block ends, so it finds
    the machine stopped and starts it again rather than finding it
    running and losing it a moment later.  Yields False when another
    process is using podman.  The lock is released when the block ends,
    either way: a converted flock may already have been dropped.
    """
    global _usage_fd
    fd = _usage_fd
    _usage_fd = None
    if fd is None:
        try:
            fd = os.open(_podman_lock_path(), os.O_CREAT | os.O_RDWR, 0o600)
        except OSError:
            yield False
            return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


# ltvm's own qemu-system-aarch64 for macOS on Apple Silicon.  Homebrew's
# QEMU is built without vhost-user, which --shmrdma and --nic shmnet
# need, and without ivshmem, which --p2pmem needs.  Built and packaged
# by shmrdma/macos/build-qemu.sh and published as the GitHub release
# qemu-macos-<version>; bump this with a new one,
# and the tarball's sha256 with it: it is unpacked as root, so its sum
# is pinned here rather than read from the release it came with.
QEMU_MACOS_VERSION = "11.1.3-2"
_QEMU_MACOS_SHA256 = (
    "513b073974f7940a7cc14ed3050ae98adec18383e0615a56188379e24fcc5791"
)
_QEMU_MACOS_TAG = f"qemu-macos-{QEMU_MACOS_VERSION}"
_QEMU_MACOS_ASSET = f"qemu-{QEMU_MACOS_VERSION}-macos-arm64.tar.gz"


def qemu_macos_dir() -> Path:
    """Where this release of ltvm's macOS QEMU unpacks: bin, lib, share."""
    return QEMU_PREFIX / f"macos-{QEMU_MACOS_VERSION}"


def _prefix_run(cmd: list[str]) -> None:
    """Run a command that writes under QEMU_PREFIX, with sudo only if
    the user cannot write there (a prefix of their own needs none)."""
    probe = QEMU_PREFIX if QEMU_PREFIX.exists() else QEMU_PREFIX.parent
    if os.access(probe, os.W_OK):
        _run(cmd, check=True, quiet=True)
    else:
        _sudo_run(cmd, quiet=True)


def qemu_macos_installed() -> bool:
    """Whether QEMU_PREFIX/bin/qemu-system-aarch64 is this release of
    ltvm's macOS QEMU."""
    link = QEMU_PREFIX / "bin" / "qemu-system-aarch64"
    target = qemu_macos_dir() / "bin" / "qemu-system-aarch64"
    try:
        return target.is_file() and link.resolve() == target.resolve()
    except OSError:
        return False


def install_qemu_macos_vhost(force: bool = False) -> None:
    """Install ltvm's macOS QEMU and make it QEMU_PREFIX's aarch64 QEMU.

    The tarball is self-contained (its Homebrew dylibs are bundled under
    lib/) and unpacks into qemu_macos_dir(); bin/qemu-system-aarch64
    becomes a symlink to it, which QEMU and dyld both resolve to find
    its data and libraries.  Homebrew's QEMU stays for x86_64 guests and
    qemu-img.  Intel Macs keep Homebrew's: there is no x86_64 build.
    """
    if platform.machine() != "arm64":
        log.info(
            "ltvm's macOS QEMU is built for Apple Silicon; keeping "
            "Homebrew's (no --shmrdma or --nic shmnet on this Mac)"
        )
        return
    if qemu_macos_installed() and not force:
        log.info(
            "ltvm's QEMU %s for macOS already installed", QEMU_MACOS_VERSION
        )
        return
    dest = qemu_macos_dir()
    target = dest / "bin" / "qemu-system-aarch64"
    if force or not target.is_file():
        url = (
            f"https://github.com/{_QEMU_GITHUB_REPO}/releases/download/"
            f"{_QEMU_MACOS_TAG}/{_QEMU_MACOS_ASSET}"
        )
        log.info("Downloading ltvm's QEMU %s for macOS...", QEMU_MACOS_VERSION)
        tmpdir = Path(tempfile.mkdtemp(prefix="qemu-fetch."))
        # Hashed and extracted from a copy in QEMU_PREFIX, which the
        # user's other processes cannot change once root owns it.
        staged = QEMU_PREFIX / f".{_QEMU_MACOS_ASSET}.{os.getpid()}"
        try:
            local = tmpdir / _QEMU_MACOS_ASSET
            r = _run(
                ["curl", "-fsSL", url, "-o", str(local)],
                check=False,
                quiet=True,
            )
            if r.returncode != 0:
                raise RuntimeError(
                    f"Failed to download {_QEMU_MACOS_ASSET} from {url} "
                    f"(curl rc={r.returncode}); check access to github.com "
                    f"and retry"
                )
            _prefix_run(["mkdir", "-p", str(QEMU_PREFIX)])
            _prefix_run(["install", "-m", "0644", str(local), str(staged)])
            actual = _sha256_file(staged)
            if actual != _QEMU_MACOS_SHA256:
                raise RuntimeError(
                    f"Checksum mismatch for {_QEMU_MACOS_ASSET}:\n"
                    f"  expected {_QEMU_MACOS_SHA256}\n"
                    f"  actual   {actual}\n"
                    f"Refusing to extract it into {QEMU_PREFIX}."
                )
            _prefix_run(["rm", "-rf", str(dest)])
            _prefix_run(["mkdir", "-p", str(dest)])
            _prefix_run(
                ["tar", "xf", str(staged), "-C", str(dest), "--no-same-owner"]
            )
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
            if staged.exists():
                _prefix_run(["rm", "-f", str(staged)])
    r = _run_quiet([str(target), "-M", "none", "-device", "help"], check=False)
    if '"vhost-user-fs-pci"' not in r.stdout:
        raise RuntimeError(
            f"{target} does not run, or lacks vhost-user-fs-pci: "
            f"{(r.stderr or r.stdout).strip()[:300]}"
        )
    _prefix_run(["mkdir", "-p", str(QEMU_PREFIX / "bin")])
    _prefix_run(
        [
            "ln",
            "-sfn",
            str(target),
            str(QEMU_PREFIX / "bin" / "qemu-system-aarch64"),
        ]
    )
    # Earlier releases: nothing points at them any more.
    for old in QEMU_PREFIX.glob("macos-*"):
        if old != dest and old.is_dir() and not old.is_symlink():
            _prefix_run(["rm", "-rf", str(old)])
    log.info(
        "Installed ltvm's QEMU %s for macOS at %s", QEMU_MACOS_VERSION, dest
    )


def install_qemu_macos(force: bool = False) -> None:
    """Install QEMU on macOS: Homebrew's, and ltvm's own aarch64 QEMU
    on Apple Silicon (install_qemu_macos_vhost)."""
    existing = _qemu_installed_version()
    if existing and not force:
        log.info("QEMU %s already installed", existing)
    else:
        _install_brew_qemu_macos()
    try:
        install_qemu_macos_vhost(force=force)
    except (RuntimeError, OSError, subprocess.CalledProcessError) as e:
        log.warning(
            "ltvm's QEMU for macOS was not installed, so --shmrdma and "
            "--nic shmnet are unavailable until `ltvm doctor --fix "
            "--shmrdma` installs it:\n%s",
            e,
        )


def _install_brew_qemu_macos() -> None:
    """Link Homebrew's QEMU (installing it if needed) into QEMU_PREFIX."""
    brew_prefix = _brew_qemu_prefix()

    if not brew_prefix:
        brew = shutil.which("brew")
        if not brew:
            raise RuntimeError(
                "Homebrew not found. Install it from https://brew.sh, "
                "then run: brew install qemu"
            )
        log.info("Installing QEMU via Homebrew...")
        _run([brew, "install", "qemu"])
        brew_prefix = _brew_qemu_prefix()
        if not brew_prefix:
            raise RuntimeError(
                "brew install qemu succeeded but qemu-system-x86_64 not found "
                "in the expected Homebrew prefix. Check: brew --prefix qemu"
            )

    _sudo_run(["mkdir", "-p", str(QEMU_PREFIX / "bin")], quiet=True)

    for tool in ("qemu-system-x86_64", "qemu-system-aarch64", "qemu-img"):
        src = brew_prefix / "bin" / tool
        if src.exists():
            link = QEMU_PREFIX / "bin" / tool
            _sudo_run(["rm", "-f", str(link)], quiet=True)
            _sudo_run(["ln", "-s", str(src), str(link)], quiet=True)

    # Homebrew puts firmware under <prefix>/share/qemu/; we need
    # QEMU_PREFIX/share/qemu/ to point there so QEMU finds it.
    brew_share_qemu = brew_prefix / "share" / "qemu"
    if brew_share_qemu.is_dir():
        share_dir = QEMU_PREFIX / "share"
        _sudo_run(["mkdir", "-p", str(share_dir)], quiet=True)
        share_link = share_dir / "qemu"
        _sudo_run(["rm", "-f", str(share_link)], quiet=True)
        _sudo_run(
            ["ln", "-s", str(brew_share_qemu), str(share_link)], quiet=True
        )

    ver_r = _run_quiet(
        [str(QEMU_PREFIX / "bin" / "qemu-system-x86_64"), "--version"],
        check=False,
    )
    ver_m = re.search(r"version (\d+\.\d+\.\d+)", ver_r.stdout)
    ver = ver_m.group(1) if ver_m else "unknown"
    log.info("Using Homebrew QEMU %s (%s)", ver, brew_prefix)


def install_image_tools_macos(force: bool = False) -> None:
    """Install host tools needed by `ltvm build image` on macOS.

    image_build assembles the ext4 rootfs on the host with `mke2fs -d`
    plus the rest of e2fsprogs (`e2fsck`, `tune2fs`, `resize2fs`) and
    `fakeroot`.  None ship in macOS.  Brew has all of them.
    e2fsprogs is keg-only (its sbin/ collides with macOS's BSD
    counterparts in /sbin), so we symlink each binary we use into
    /usr/local/bin/ where shutil.which() will find it without
    polluting all of e2fsprogs onto PATH.  fakeroot installs at
    /opt/homebrew/bin which is already on PATH for typical Mac shells.
    """
    brew = shutil.which("brew")
    if not brew:
        raise RuntimeError(
            "Homebrew not found.  Install it from https://brew.sh, "
            "then run: brew install e2fsprogs fakeroot"
        )

    have_fakeroot = bool(shutil.which("fakeroot"))
    if not have_fakeroot:
        log.info("Installing fakeroot via Homebrew...")
        _run([brew, "install", "fakeroot"])

    # `fakeroot /bin/bash -c <script>` runs without DYLD_INSERT_LIBRARIES
    # because SIP strips it from system bash, defeating the fakeroot
    # uid spoof and producing ext4 images whose inodes carry the host
    # uid (resulting in "must be owned by root" failures from sshd
    # and friends at first boot).  A brew bash isn't SIP-protected,
    # so we install it and image_build uses it explicitly.
    if not Path("/opt/homebrew/bin/bash").exists() or force:
        log.info("Installing bash via Homebrew (needed for fakeroot)...")
        _run([brew, "install", "bash"])

    e2fs_prefix: Path | None = None
    r = _run_quiet([brew, "--prefix", "e2fsprogs"], check=False)
    if r.returncode == 0 and r.stdout.strip():
        candidate = Path(r.stdout.strip())
        if (candidate / "sbin" / "mke2fs").exists():
            e2fs_prefix = candidate
    if not e2fs_prefix:
        log.info("Installing e2fsprogs via Homebrew...")
        _run([brew, "install", "e2fsprogs"])
        r = _run_quiet([brew, "--prefix", "e2fsprogs"], check=True)
        e2fs_prefix = Path(r.stdout.strip())

    bin_dir = Path("/usr/local/bin")
    primed_dir = False
    # Tools image_build invokes by bare name -- needs to be findable
    # via shutil.which / PATH.  e2fsck, tune2fs, resize2fs are used in
    # the post-mke2fs check + reshrink + feature re-enable steps.
    for tool in ("mke2fs", "e2fsck", "tune2fs", "resize2fs"):
        src = e2fs_prefix / "sbin" / tool
        if not src.exists():
            continue
        link = bin_dir / tool
        need_link = (
            force or not link.is_symlink() or link.resolve() != src.resolve()
        )
        if not need_link:
            continue
        if not primed_dir:
            _sudo_run(["mkdir", "-p", str(bin_dir)], quiet=True)
            primed_dir = True
        _sudo_run(["rm", "-f", str(link)], quiet=True)
        _sudo_run(["ln", "-s", str(src), str(link)], quiet=True)
        log.info("%s symlinked at %s -> %s", tool, link, src)


def _ensure_qemu_img(host: HostInfo) -> None:
    """Link the system qemu-img into QEMU_PREFIX, installing it if needed.

    Ubuntu's qemu-system-x86 does not pull in qemu-utils.  A prefix with
    its own qemu-img (a prebuilt or source build) is left alone.
    """
    link = QEMU_PREFIX / "bin" / "qemu-img"
    if link.exists() and not link.is_symlink():
        return
    sys_img = shutil.which("qemu-img")
    if not sys_img:
        log.info("Installing qemu-img...")
        _pkg_install(
            host, "qemu-img" if host.pkg_mgr == "dnf" else "qemu-utils"
        )
        sys_img = shutil.which("qemu-img")
    if not sys_img:
        log.warning("qemu-img not found after install: VM creation will fail")
        return
    if link.is_symlink() and link.resolve() == Path(sys_img).resolve():
        return
    (QEMU_PREFIX / "bin").mkdir(parents=True, exist_ok=True)
    link.unlink(missing_ok=True)
    link.symlink_to(sys_img)


def install_qemu(host: HostInfo, force: bool = False) -> None:
    """Install QEMU for the host's own arch, and the other for cross-arch.

    The host's arch is the one KVM runs: x86_64 guests need microvm,
    aarch64 ones virt.  Tries the system package first (fast).  Falls
    back to building from source only if the packaged QEMU lacks it.
    """
    native = _host_qemu_arch()
    cross = "x86_64" if native == "aarch64" else "aarch64"
    existing = _qemu_installed_version(native)
    if existing and not force:
        log.info("QEMU %s already installed", existing)
        _ensure_qemu_img(host)
        return

    # Step 1: check if a system QEMU for the host's arch is there
    sys_qemu = _find_system_qemu(native)

    # Step 2: if not, try installing the system package
    if not sys_qemu and not force:
        log.info("Installing system QEMU package...")
        if host.pkg_mgr == "apt":
            _run(["apt-get", "update", "-qq"])
        _pkg_install(host, _system_qemu_package(host, native))
        sys_qemu = _find_system_qemu(native)

    # Step 3: if the system QEMU has the machine type, symlink it, and
    # the other arch's for cross-arch targets.
    if sys_qemu and not force:
        QEMU_PREFIX.mkdir(parents=True, exist_ok=True)
        (QEMU_PREFIX / "bin").mkdir(exist_ok=True)
        sys_cross = _find_system_qemu(cross)
        pkg = _system_qemu_package(host, cross)
        if not sys_cross and not _pkg_available(host, pkg):
            log.info("No %s package here: no %s targets", pkg, cross)
        elif not sys_cross:
            log.info(
                "Installing qemu-system-%s for cross-arch support...", cross
            )
            _pkg_install(host, pkg)
            sys_cross = _find_system_qemu(cross)
        tools = {
            f"qemu-system-{native}": sys_qemu,
            f"qemu-system-{cross}": sys_cross,
        }
        for tool, sys_tool in tools.items():
            if sys_tool:
                link = QEMU_PREFIX / "bin" / tool
                link.unlink(missing_ok=True)
                link.symlink_to(sys_tool)
        _ensure_qemu_img(host)
        ver_r = _run_quiet([sys_qemu, "--version"], check=False)
        ver_m = re.search(r"version (\d+\.\d+\.\d+)", ver_r.stdout)
        ver = ver_m.group(1) if ver_m else "unknown"
        log.info(
            "Using system QEMU %s (%s) -- has %s",
            ver,
            sys_qemu,
            _QEMU_MACHINE[native],
        )
        _install_qemu_path_profile()
        return

    # Step 4: try pre-built QEMU binary from GitHub (x86_64 builds only)
    if native == "x86_64" and _fetch_prebuilt_qemu(host):
        _install_qemu_path_profile()
        return

    # Step 5: build from source -- installs to QEMU_PREFIX (/opt/qemu),
    # does not replace the system QEMU.
    log.info(
        "System QEMU lacks microvm support and no pre-built binary "
        "available. Building QEMU %s from source into %s.",
        QEMU_VERSION,
        QEMU_PREFIX,
    )

    if existing:
        log.info("QEMU %s installed, rebuilding to %s", existing, QEMU_VERSION)

    # Build from source
    log.info("Installing QEMU build dependencies...")
    if host.pkg_mgr == "dnf":
        _enable_epel(host)
        _pkg_install(
            host,
            "gcc",
            "make",
            "glib2-devel",
            "pixman-devel",
            "python3",
            "python3-pip",
            "flex",
            "bison",
            "ninja-build",
        )
    elif host.pkg_mgr == "apt":
        _run(["apt-get", "update", "-qq"])
        _pkg_install(
            host,
            "gcc",
            "make",
            "libglib2.0-dev",
            "libpixman-1-dev",
            "python3",
            "python3-pip",
            "flex",
            "bison",
            "ninja-build",
            "pkg-config",
        )

    _run(["pip3", "install", "tomli"])

    tmpdir = Path(tempfile.mkdtemp(prefix="qemu-build."))
    try:
        log.info("Downloading QEMU %s...", QEMU_VERSION)
        url = f"https://download.qemu.org/qemu-{QEMU_VERSION}.tar.xz"
        _run(["curl", "-fsSL", url, "-o", str(tmpdir / "qemu.tar.xz")])
        _run(["tar", "xJf", str(tmpdir / "qemu.tar.xz"), "-C", str(tmpdir)])

        srcdir = tmpdir / f"qemu-{QEMU_VERSION}"

        log.info("Configuring...")
        _run(
            [
                str(srcdir / "configure"),
                "--target-list=x86_64-softmmu,aarch64-softmmu",
                "--disable-docs",
                "--disable-user",
                "--disable-gtk",
                "--disable-sdl",
                "--disable-vnc",
                "--disable-spice",
                "--disable-opengl",
                "--disable-xen",
                "--disable-curl",
                "--disable-rbd",
                "--disable-libssh",
                "--disable-capstone",
                "--disable-dbus-display",
                f"--prefix={QEMU_PREFIX}",
            ],
            check=True,
            cwd=srcdir,
        )

        ncpu = os.cpu_count() or 4
        log.info("Building (this takes a few minutes)...")
        _run(["make", f"-j{ncpu}"], check=True, cwd=srcdir)
        _run(["make", "install"], check=True, cwd=srcdir)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    # Verify microvm support (x86_64)
    qemu_x86 = QEMU_PREFIX / "bin" / "qemu-system-x86_64"
    r = _run_quiet([str(qemu_x86), "-machine", "help"])
    if "microvm" not in r.stdout:
        raise RuntimeError("QEMU built but microvm machine type not available")

    # Verify virt support (aarch64)
    qemu_arm = QEMU_PREFIX / "bin" / "qemu-system-aarch64"
    if qemu_arm.exists():
        r = _run_quiet([str(qemu_arm), "-machine", "help"])
        if "virt" not in r.stdout:
            raise RuntimeError(
                "QEMU aarch64 built but virt machine type not available"
            )
    else:
        raise RuntimeError(
            f"qemu-system-aarch64 not found after build at {qemu_arm}"
        )

    _install_qemu_path_profile()

    log.info("QEMU %s installed at %s", QEMU_VERSION, QEMU_PREFIX)


# ------------------------------------------------------------------
# Network bridge
# ------------------------------------------------------------------


def _network_already_configured(subnet: str) -> bool:
    """Is fcbr0 already up on *subnet* and served by a dnsmasq that
    ltvm did not set up?  A hand-rolled setup is left alone.

    ltvm's own unit, or an older ltvm's drop-in in the host's dnsmasq,
    means the setup is ltvm's to update, not someone else's.
    """
    if LTVM_DNSMASQ_UNIT_PATH.exists() or LEGACY_DNSMASQ_CONF.exists():
        return False
    expected_addr = f"{subnet}.1/24"
    r = _run_quiet(["ip", "-4", "addr", "show", "dev", "fcbr0"], check=False)
    if r.returncode != 0 or expected_addr not in r.stdout:
        return False
    r = _run_quiet(["systemctl", "is-active", "dnsmasq"], check=False)
    return r.returncode == 0


def _subnet_in_use(subnet: str) -> tuple[str, str] | None:
    """(interface, address) already living in ``<subnet>.0/24``, if any.

    fcbr0 does not count: that is our own bridge from an earlier install.
    """
    r = _run_quiet(["ip", "-4", "-o", "addr", "show"], check=False)
    if r.returncode != 0:
        return None
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[2] != "inet":
            continue
        ifname, addr = parts[1], parts[3]
        if ifname == "fcbr0":
            continue
        if addr.split("/")[0].startswith(subnet + "."):
            return ifname, addr
    return None


def _recorded_subnet() -> str | None:
    """The subnet a previous install configured, if any."""
    f = VM_DIR / "subnet"
    try:
        v = f.read_text().strip()
    except OSError:
        return None
    return v or None


# Where to look for a free range when the usual one is taken.  The
# default first (so nothing changes on a host that can have it), then
# 192.168.200+, which is far enough from the ranges a home router or a
# container runtime hands out to be free in practice.
_SUBNET_CANDIDATES = [DEFAULT_SUBNET] + [
    f"192.168.{n}" for n in range(200, 255)
]


def choose_subnet(requested: str | None) -> str:
    """The subnet to configure fcbr0 on.

    An explicit ``--subnet`` is obeyed as given -- the user named that
    range, and setup_network refuses it if something else holds it
    rather than quietly using a different one.

    With no flag, keep what a previous install recorded, else the
    default -- and when that range already belongs to another
    interface, move to the first free candidate instead.  Taking over
    the host's own network is never what the user meant by running an
    installer.
    """
    if requested is not None:
        return requested

    preferred = _recorded_subnet() or DEFAULT_SUBNET
    clash = _subnet_in_use(preferred)
    if clash is None:
        return preferred

    for candidate in _SUBNET_CANDIDATES:
        if candidate == preferred or _subnet_in_use(candidate) is not None:
            continue
        ifname, addr = clash
        log.warning(
            "%s.0/24 is in use by %s (%s) -- putting fcbr0 on %s.0/24 "
            "instead (override with --subnet)",
            preferred,
            ifname,
            addr,
            candidate,
        )
        return candidate

    ifname, addr = clash
    raise RuntimeError(
        f"{preferred}.0/24 is in use by {ifname} ({addr}) and no "
        f"alternative in 192.168.200-254 is free either.\n"
        f"Name a range with --subnet, or --force to use "
        f"{preferred}.0/24 anyway."
    )


# On Linux, as on macOS, ltvm runs its own dnsmasq: its own unit, config
# and pidfile, reading nothing of the host's /etc/dnsmasq.conf or
# /etc/dnsmasq.d.  Several dnsmasq options -- interface=, no-resolv,
# except-interface= -- belong to the whole process, so sharing the host's
# instance redefined what that served for everything else on the host.
LTVM_DNSMASQ_UNIT = "ltvm-dnsmasq.service"
LTVM_DNSMASQ_UNIT_PATH = Path("/etc/systemd/system") / LTVM_DNSMASQ_UNIT
LTVM_DNSMASQ_CONF = Path("/etc/ltvm/dnsmasq.conf")
LTVM_DNSMASQ_PID = Path("/run/ltvm-dnsmasq.pid")
# What an older ltvm put into the host's dnsmasq instead.
LEGACY_DNSMASQ_CONF = Path("/etc/dnsmasq.d/qemu-vms.conf")
# The host's drop-in directory, on Debian and on RHEL alike.  What ltvm
# writes there only keeps the host's dnsmasq off fcbr0.
HOST_DNSMASQ_DIR = Path("/etc/dnsmasq.d")
HOST_DNSMASQ_EXCEPT = HOST_DNSMASQ_DIR / "ltvm-fcbr0.conf"
HOST_DNSMASQ_EXCEPT_TEXT = (
    "# Written by ltvm: fcbr0 is served by ltvm-dnsmasq.service.\n"
    "except-interface=fcbr0\n"
)
# Added when the host's dnsmasq was found on the wildcard address, which
# leaves no other DNS server port 53 -- what libvirt's Debian drop-in
# does for the same reason.  Kept by every later install.
HOST_DNSMASQ_BIND_DYNAMIC_TEXT = (
    "# dnsmasq listened on the wildcard address, which leaves no other\n"
    "# DNS server port 53; bind-dynamic binds each address instead.\n"
    "# Remove this if you set bind-interfaces: dnsmasq refuses both.\n"
    "bind-dynamic\n"
)
WILDCARD_DNS = ("0.0.0.0:53", "*:53", "[::]:53")


def _render_ltvm_dnsmasq_conf(subnet: str) -> str:
    text = (HOST_CONFIG_DIR / "qemu-dnsmasq.conf").read_text()
    text = text.replace("192.168.100", subnet)
    # dnsmasq watches hosts.d itself, so a VM registered by an
    # unprivileged user resolves without a reload.
    text += f"hostsdir={VM_DIR / 'hosts.d'}\n"
    try:
        import pwd

        pwd.getpwnam("dnsmasq")
        text += "user=dnsmasq\n"
    except KeyError:
        pass
    return text


def _render_ltvm_dnsmasq_unit(dnsmasq: str) -> str:
    return (
        (HOST_CONFIG_DIR / LTVM_DNSMASQ_UNIT)
        .read_text()
        .replace("@DNSMASQ@", dnsmasq)
        .replace("@CONF@", str(LTVM_DNSMASQ_CONF))
        .replace("@PID@", str(LTVM_DNSMASQ_PID))
    )


def _systemctl_ok(*args: str) -> bool:
    return _run_quiet(["systemctl", *args], check=False).returncode == 0


def _main_pid(unit: str) -> int:
    r = _run_quiet(
        ["systemctl", "show", "--property=MainPID", "--value", unit],
        check=False,
    )
    try:
        return int((r.stdout or "").strip() or 0)
    except ValueError:
        return 0


def _bridge_sockets(subnet: str) -> list[str]:
    """``ss`` lines for the sockets ltvm's dnsmasq needs, whoever holds
    them: anything on the bridge address or bound to fcbr0, and
    wildcard DNS listeners, which keep any other process off port 53."""
    r = _run_quiet(["ss", "-Hlntup"], check=False)
    found = []
    for line in (r.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        local = parts[4]
        if (
            local.startswith(f"{subnet}.1:")
            or "%fcbr0:" in local
            or local in WILDCARD_DNS
        ):
            found.append(line)
    return found


def _socket_pids(lines: list[str]) -> set[int]:
    return {int(p) for ln in lines for p in re.findall(r"pid=(\d+)", ln)}


def _selinux_enabled() -> bool:
    return (
        shutil.which("selinuxenabled") is not None
        and _run_quiet(["selinuxenabled"], check=False).returncode == 0
    )


def hosts_dir_fcontext_spec(hosts_dir: Path) -> str:
    """The `semanage fcontext` spec install labels *hosts_dir* with."""
    spec = re.sub(r"([.^$*+?()\[\]{}|\\])", r"\\\1", str(hosts_dir))
    return spec + "(/.*)?"


def _label_hosts_dir(hosts_dir: Path) -> None:
    """Let dnsmasq watch *hosts_dir* under SELinux.

    dnsmasq_t may not set an inotify watch on usr_t, which is what
    anything under /opt is, and the denial is dontaudit: no AVC, only
    dnsmasq's own "failed to create inotify ... Permission denied", and
    no VM published there ever resolves.  dnsmasq_etc_t it may watch.
    """
    spec = hosts_dir_fcontext_spec(hosts_dir)
    if shutil.which("semanage"):
        r = _run_quiet(
            ["semanage", "fcontext", "-a", "-t", "dnsmasq_etc_t", spec],
            check=False,
        )
        if r.returncode != 0:
            _run_quiet(
                ["semanage", "fcontext", "-m", "-t", "dnsmasq_etc_t", spec],
                check=False,
            )
        _run_quiet(["restorecon", "-RF", str(hosts_dir)], check=False)
    else:
        log.warning(
            "semanage not found: labelling %s with chcon, which a full "
            "relabel will undo (install policycoreutils-python-utils)",
            hosts_dir,
        )
        _run_quiet(
            ["chcon", "-R", "-t", "dnsmasq_etc_t", str(hosts_dir)],
            check=False,
        )


def _write_if_changed(path: Path, text: str) -> bool:
    try:
        if path.read_text() == text:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return True


def _write_host_except(bind_dynamic: bool) -> None:
    text = HOST_DNSMASQ_EXCEPT_TEXT
    if bind_dynamic:
        text += HOST_DNSMASQ_BIND_DYNAMIC_TEXT
    _write_if_changed(HOST_DNSMASQ_EXCEPT, text)


def _hand_over_from_host_dnsmasq(subnet: str) -> None:
    """Get the host's dnsmasq.service off fcbr0, leaving the rest of it
    as it would be had ltvm never touched it.

    An older ltvm put its config into the host's instance.  That file
    goes, and an ``except-interface=fcbr0`` drop-in keeps the host's
    instance off the bridge from now on -- without it, one running
    ``bind-dynamic`` takes the bridge address the moment it appears.
    The host's service is restarted only while it holds sockets ltvm's
    own needs, the one case in which that cannot start.
    """
    legacy = LEGACY_DNSMASQ_CONF.exists()
    if legacy:
        LEGACY_DNSMASQ_CONF.unlink()
        log.info("Removed %s (an older ltvm's layout)", LEGACY_DNSMASQ_CONF)
    have_dir = HOST_DNSMASQ_DIR.is_dir()
    try:
        bind_dynamic = "bind-dynamic" in HOST_DNSMASQ_EXCEPT.read_text().split()
    except OSError:
        bind_dynamic = False
    if have_dir:
        _write_host_except(bind_dynamic)

    # Legacy on a host without systemd-resolved (Debian): restarted
    # without ltvm's settings, the package's own config listens on the
    # wildcard address, which takes a second pass.
    for attempt in range(3):
        pid = _main_pid("dnsmasq.service")
        lines = _bridge_sockets(subnet)
        if not pid or pid not in _socket_pids(lines):
            return
        if (
            attempt == 0
            and legacy
            and not _systemctl_ok("is-enabled", "--quiet", "dnsmasq")
        ):
            # An older ltvm started it and never enabled it, so it would
            # not have come back at the next boot anyway.
            log.info(
                "Stopping dnsmasq.service, which ltvm had started for fcbr0"
            )
            _run_quiet(["systemctl", "stop", "dnsmasq"], check=False)
            return
        wildcard = [ln for ln in lines if ln.split()[4] in WILDCARD_DNS]
        if pid in _socket_pids(wildcard):
            if not have_dir or bind_dynamic:
                return
            bind_dynamic = True
            _write_host_except(bind_dynamic)
            log.info(
                "dnsmasq.service listens on the wildcard address, which "
                "leaves no other DNS server port 53; it now binds each "
                "address instead, the same ones less fcbr0 (bind-dynamic, "
                "in %s)",
                HOST_DNSMASQ_EXCEPT,
            )
        log.info("Restarting dnsmasq.service to take it off fcbr0")
        if _systemctl_ok("restart", "dnsmasq"):
            continue
        if legacy:
            log.warning(
                "dnsmasq.service does not start without the settings ltvm "
                "used to give it, so it was serving only fcbr0 -- which "
                "%s does now.  If nothing else needs it:  systemctl "
                "disable dnsmasq   (journalctl -u dnsmasq says why it fails)",
                LTVM_DNSMASQ_UNIT,
            )
        else:
            log.warning(
                "dnsmasq.service did not restart with %s: see "
                "journalctl -u dnsmasq",
                HOST_DNSMASQ_EXCEPT,
            )
        return


def _start_ltvm_dnsmasq(subnet: str, restart: bool = True) -> None:
    """Enable and (re)start ltvm's dnsmasq.

    A rerun of install that changed neither its config nor its unit
    leaves a running instance alone, so the guests keep their DNS.
    """
    _run_quiet(["systemctl", "enable", LTVM_DNSMASQ_UNIT], check=False)
    if not restart and _systemctl_ok("is-active", "--quiet", LTVM_DNSMASQ_UNIT):
        return
    if _systemctl_ok("restart", LTVM_DNSMASQ_UNIT):
        return
    journal = _run_quiet(
        ["journalctl", "-u", LTVM_DNSMASQ_UNIT, "-n", "8", "--no-pager"],
        check=False,
    ).stdout
    holders = "\n".join(_bridge_sockets(subnet)) or "(none)"
    raise RuntimeError(
        f"{LTVM_DNSMASQ_UNIT} did not start:\n{journal}\n"
        f"Sockets on {subnet}.1, fcbr0 and wildcard port 53:\n{holders}\n"
        f"A DNS server listening on the wildcard address (0.0.0.0:53) "
        f"keeps every other one off port 53; set it to bind-interfaces, "
        f"or stop it."
    )


def _nat_masquerade_present(subnet: str) -> bool | None:
    """Is the MASQUERADE rule for *subnet* in the nat table?

    ``None`` when that cannot be read -- no iptables, or not root.

    Worth checking separately from the bridge: qemu-bridge.service
    tolerates a failing iptables call so that a host which cannot NAT
    still gets a working bridge, which meant `install --network` and
    `install --verify` both reported success on a host whose kernel
    could not load the MASQUERADE target, while no VM could reach
    anything off-host.
    """
    if not shutil.which("iptables"):
        return None
    r = _run_quiet(["iptables", "-t", "nat", "-S", "POSTROUTING"], check=False)
    if r.returncode != 0:
        return None
    want = f"{subnet}.0/24"
    return any(
        want in line and "MASQUERADE" in line
        for line in (r.stdout or "").splitlines()
    )


def _write_root_file(path: Path, text: str, mode: int = 0o644) -> None:
    """Write *path* as root in a directory other users can write to.

    Anything there that root does not own -- a planted symlink above
    all -- is removed first rather than written through.
    """
    try:
        st: os.stat_result | None = path.lstat()
    except FileNotFoundError:
        st = None
    if st is not None and (not stat.S_ISREG(st.st_mode) or st.st_uid != 0):
        path.unlink()
    fd = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode
    )
    with os.fdopen(fd, "w") as f:
        f.write(text)


def _setup_vhost_net() -> None:
    """Load vhost_net now and at boot, and give the ltvm group the device.

    Best effort: VMs run without it, and a host whose admin blocks the
    module keeps it blocked.
    """
    from . import vhost_net
    from .qemu_run import vhost_net_setting

    if vhost_net_setting() == "off":
        log.info("vhost-net: off in %s; not set up", "/etc/ltvm.conf")
        return
    try:
        vhost_net.ensure()
        log.info("vhost_net loaded, and at boot (%s)", vhost_net.MODULES_LOAD)
    except vhost_net.Blocked as e:
        log.info("vhost-net: %s", e)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as e:
        log.warning("vhost-net not set up: %s", e)


def setup_network(
    host: HostInfo, subnet: str = DEFAULT_SUBNET, force: bool = False
) -> None:
    """Configure fcbr0 bridge, dnsmasq, and NAT."""
    clash = None if force else _subnet_in_use(subnet)
    if clash is not None:
        ifname, addr = clash
        raise RuntimeError(
            f"{subnet}.0/24 is already in use by {ifname} ({addr}).\n"
            f"Installing there gives fcbr0 that network and starts a DHCP "
            f"server on it, which takes {ifname} out -- including the ssh "
            f"session you may be running this from.\n"
            f"Pick another range:  ltvm install --subnet 192.168.200\n"
            f"Or --force to configure {subnet}.0/24 anyway."
        )

    if _network_already_configured(subnet):
        log.info(
            "fcbr0 on %s.0/24 is already served by a dnsmasq ltvm did "
            "not set up -- "
            "leaving network setup untouched",
            subnet,
        )
        # Still persist the subnet file so vm_state.SUBNET reads the
        # right value at import time even when we skip everything else.
        VM_DIR.mkdir(parents=True, exist_ok=True)
        _write_root_file(VM_DIR / "subnet", subnet + "\n")
        return

    log.info("Configuring network bridge (fcbr0) on %s.0/24", subnet)

    # Persist the chosen subnet so vm_state.SUBNET (read at import time
    # from this file in vm_net's process) matches the host bridge.
    # Without this, --subnet would only configure the host side and
    # vm_net.alloc_ip would still hand out 192.168.100.x addresses.
    VM_DIR.mkdir(parents=True, exist_ok=True)
    _write_root_file(VM_DIR / "subnet", subnet + "\n")

    # WSL2: ensure iptables-legacy is used.
    # iptables-nft can misbehave in WSL2 kernels lacking full nftables support.
    if is_wsl2():
        legacy = shutil.which("iptables-legacy")
        if legacy:
            _run(
                ["update-alternatives", "--set", "iptables", legacy],
            )
            alt6 = shutil.which("ip6tables-legacy")
            if alt6:
                _run(
                    ["update-alternatives", "--set", "ip6tables", alt6],
                )
            log.info("WSL2: using iptables-legacy")

    # Only the binary: ltvm-dnsmasq.service runs it.  Debian's dnsmasq
    # package would also enable a host-wide dnsmasq.service.
    if host.pkg_mgr == "dnf":
        _pkg_install(host, "dnsmasq", "iptables-nft")
        if _selinux_enabled() and not shutil.which("semanage"):
            _pkg_install(host, "policycoreutils-python-utils")
    elif host.pkg_mgr == "apt":
        _pkg_install(host, "dnsmasq-base", "iptables")

    # Verify critical deps installed
    for cmd in ("dnsmasq", "iptables"):
        if not shutil.which(cmd):
            raise RuntimeError(
                f"{cmd} not found after install -- "
                "check package manager errors above"
            )

    # sysctl: enable IP forwarding (+ disable bridge netfilter if the
    # br_netfilter module is loadable).  Fresh kernels in nested VMs
    # (notably UTM Ubuntu) don't auto-load br_netfilter, so the
    # bridge-nf-call-* sysctls in our conf reference /proc paths that
    # don't exist yet and `sysctl -p` fails.  Try to load the module +
    # persist; if it's genuinely unavailable (WSL2, minimal containers,
    # chroots), drop the bridge lines from the conf -- there's no
    # bridge<->iptables interaction to disable in that case anyway.
    try:
        br_netfilter_ok = (
            subprocess.run(
                ["modprobe", "br_netfilter"],
                capture_output=True,
                text=True,
            ).returncode
            == 0
        )
    except FileNotFoundError:
        br_netfilter_ok = False

    if br_netfilter_ok:
        Path("/etc/modules-load.d").mkdir(parents=True, exist_ok=True)
        Path("/etc/modules-load.d/br_netfilter.conf").write_text(
            "br_netfilter\n"
        )

    sysctl_src = HOST_CONFIG_DIR / "99-qemu-vms.conf"
    sysctl_text = sysctl_src.read_text()
    if not br_netfilter_ok and not Path("/proc/sys/net/bridge").exists():
        log.warning(
            "br_netfilter not loadable; skipping bridge-nf-call sysctls"
        )
        sysctl_text = "".join(
            line + "\n"
            for line in sysctl_text.splitlines()
            if "bridge-nf-call" not in line
        )
    sysctl_dst = Path("/etc/sysctl.d/99-qemu-vms.conf")
    sysctl_dst.write_text(sysctl_text)
    _run(["sysctl", "-p", str(sysctl_dst)])

    # Generate bridge service with correct subnet
    svc_tmpl = (HOST_CONFIG_DIR / "qemu-bridge.service").read_text()
    svc_text = svc_tmpl.replace("192.168.100", subnet)
    Path("/etc/systemd/system/qemu-bridge.service").write_text(svc_text)

    dnsmasq = shutil.which("dnsmasq")
    assert dnsmasq is not None  # checked above
    hosts_dir = VM_DIR / "hosts.d"
    hosts_dir.mkdir(parents=True, exist_ok=True)
    if _selinux_enabled():
        _label_hosts_dir(hosts_dir)
    dnsmasq_changed = _write_if_changed(
        LTVM_DNSMASQ_CONF, _render_ltvm_dnsmasq_conf(subnet)
    )
    dnsmasq_changed |= _write_if_changed(
        LTVM_DNSMASQ_UNIT_PATH, _render_ltvm_dnsmasq_unit(dnsmasq)
    )

    _run(["systemctl", "daemon-reload"])
    _run(["systemctl", "enable", "--now", "qemu-bridge"])

    # qemu-bridge is Type=oneshot with RemainAfterExit=yes, so a unit
    # left `active` by an earlier run whose bridge is since gone -- an
    # ExecStart that died past `ip link add`, or a bridge deleted by
    # hand -- makes `enable --now` a no-op: systemd starts nothing and
    # the check below fired with "check: systemctl status qemu-bridge",
    # which then reports the unit as active and successful.  Restart it
    # once before concluding the bridge cannot be made.
    if _run_quiet(["ip", "link", "show", "fcbr0"], check=False).returncode:
        log.info("fcbr0 absent after enable --now -- restarting qemu-bridge")
        _run(["systemctl", "restart", "qemu-bridge"])

    # Verify
    r = _run_quiet(["ip", "link", "show", "fcbr0"], check=False)
    if r.returncode != 0:
        raise RuntimeError(
            "fcbr0 bridge not created -- check: systemctl status qemu-bridge"
        )

    _hand_over_from_host_dnsmasq(subnet)
    _start_ltvm_dnsmasq(subnet, restart=dnsmasq_changed)

    from ltvm_pkg import host_firewall

    host_firewall.trust_bridge()

    # NAT is what qemu-bridge.service cannot fail loudly about (its
    # iptables calls are tolerated so a host without NAT still gets a
    # bridge), so say it here, where the user is watching.
    if _nat_masquerade_present(subnet) is False:
        log.warning(
            "no MASQUERADE rule for %s.0/24 -- VMs will reach each other "
            "and the host, but nothing off-host.  The MASQUERADE target "
            "needs xt_MASQUERADE (iptables-nft also needs nft_compat); "
            "see: journalctl -u qemu-bridge",
            subnet,
        )

    log.info("Bridge fcbr0 active at %s.1/24", subnet)


# ------------------------------------------------------------------
# Install scripts
# ------------------------------------------------------------------


def _admin_link_target(d: Path) -> Path:
    """*d*, or the directory it links to when root made the link.

    An admin may move a VM directory to a bigger disk with a symlink
    (Sookie's overlays, 2026-12-17).  A link anyone else owns could
    point root's chown anywhere, so it is refused.
    """
    if not d.is_symlink():
        return d
    target = d.resolve()
    if d.lstat().st_uid != 0 or not target.is_dir() or target.is_symlink():
        raise RuntimeError(f"{d} is a symlink; refusing to share it")
    return target


def _setup_shared_vm_dirs() -> None:
    """Give the ltvm group the VM directories (see ltvm_pkg.rootless)."""
    import grp
    import pwd

    from ltvm_pkg import rootless

    _run(["groupadd", "-f", rootless.GROUP])
    gid = grp.getgrnam(rootless.GROUP).gr_gid
    for d in (
        VM_DIR,
        VM_DIR / "overlays",
        VM_DIR / "sockets",
        VM_DIR / "hosts.d",
    ):
        d.mkdir(parents=True, exist_ok=True)
        d = _admin_link_target(d)
        os.chown(d, 0, gid, follow_symlinks=False)
        d.chmod(rootless.SHARED_DIR_MODE)

    name = os.environ.get("SUDO_USER")
    if not name or name == "root":
        return
    try:
        user = pwd.getpwnam(name)
    except KeyError:
        return
    groups = [rootless.GROUP]
    with contextlib.suppress(KeyError):
        grp.getgrnam("kvm")
        groups.append("kvm")
    before = set(os.getgrouplist(name, user.pw_gid))
    _run(["usermod", "-aG", ",".join(groups), name])
    added = [g for g in groups if grp.getgrnam(g).gr_gid not in before]
    if added:
        log.info(
            "Added %s to %s -- log in again before running VMs without sudo",
            name,
            ", ".join(added),
        )


def _setup_subids() -> None:
    """Give the invoking user subordinate ids for rootless podman builds."""
    import pwd

    from ltvm_pkg import host_subids

    name = os.environ.get("SUDO_USER")
    if not name or name == "root":
        return
    try:
        user = pwd.getpwnam(name)
    except KeyError:
        return
    try:
        host_subids.ensure(name, user.pw_uid)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning(
            "could not give %s subordinate ids (%s): rootless podman "
            "builds will fail -- add a range to /etc/subuid and /etc/subgid",
            name,
            e,
        )


def _setup_bridge_helper(host: HostInfo) -> None:
    """Let an unprivileged QEMU attach to the VM bridge."""
    from ltvm_pkg import rootless

    helper = rootless.installed_helper()
    if helper is None:
        log.warning("qemu-bridge-helper not found: VMs will keep needing sudo")
        return
    if not rootless.is_setuid_root(helper):
        if host.pkg_mgr == "apt" and shutil.which("dpkg-statoverride"):
            listed = _run_quiet(
                ["dpkg-statoverride", "--list", str(helper)], check=False
            )
            if listed.returncode == 0:
                log.warning(
                    "%s has a statoverride that is not setuid root (%s): "
                    "VMs will keep needing sudo",
                    helper,
                    listed.stdout.strip(),
                )
                return
            # A statoverride survives upgrades of the qemu package.
            _run(
                [
                    "dpkg-statoverride",
                    "--update",
                    "--add",
                    "root",
                    "root",
                    "4755",
                    str(helper),
                ]
            )
        else:
            os.chown(helper, 0, 0)
            helper.chmod(0o4755)
        log.info("Made %s setuid root", helper)

    acl = rootless.bridge_acl(helper)
    if rootless.bridge_allowed(rootless.BRIDGE, acl):
        return
    if rootless.bridge_denied(rootless.BRIDGE, acl):
        log.warning(
            "%s denies %s: VMs will keep needing sudo", acl, rootless.BRIDGE
        )
        return
    acl.parent.mkdir(parents=True, exist_ok=True)
    text = acl.read_text() if acl.exists() else ""
    if text and not text.endswith("\n"):
        text += "\n"
    acl.write_text(text + f"allow {rootless.BRIDGE}\n")
    acl.chmod(0o644)
    log.info("Allowed %s in %s", rootless.BRIDGE, acl)


def install_scripts(host: HostInfo) -> None:
    """Install dk-filter and VM dirs."""
    log.info("Installing scripts and VM directories")

    _setup_shared_vm_dirs()
    _setup_subids()
    _setup_bridge_helper(host)
    # After the group exists: it gets read-write /dev/vhost-net.
    _setup_vhost_net()
    from ltvm_pkg import vm_claim

    vm_claim.ensure_claims_dir()

    # Heal existing .info files from installs predating the 0644 default
    # (non-root `ltvm list` would PermissionError otherwise).
    sockets = VM_DIR / "sockets"
    for info in sockets.glob("*.info"):
        with contextlib.suppress(OSError):
            chmod_regular(info, 0o644)

    # dk-filter
    dk = PKG_DIR / "dk-filter"
    if dk.exists():
        dst = Path("/usr/local/bin/dk-filter")
        shutil.copy2(str(dk), str(dst))
        dst.chmod(0o755)

    # pdsh + sshpass for multi-node clusters
    if host.pkg_mgr == "dnf":
        _pkg_install(host, "pdsh", "pdsh-rcmd-ssh", "sshpass")
    elif host.pkg_mgr == "apt":
        _pkg_install(host, "pdsh", "sshpass")

    log.info("Installed to %s", VM_DIR)


# ------------------------------------------------------------------
# SSH config
# ------------------------------------------------------------------

SSH_BLOCK_MARKER = "# lustre-test-vms"


def strip_ssh_block(text: str) -> str:
    """*text* without the stanza setup_ssh() appends, if it is there."""
    # Strip from the marker to the end of ltvm's own stanza --
    # its `Host <subnet>.*` line plus the indented options under
    # it -- and no further.
    #
    # This used to stop skipping only at a blank line, and the
    # block setup_ssh appends ends with "    User root\n" and no
    # blank line after it.  So anything a user had added *below*
    # ltvm's stanza, with no intervening blank line, was skipped
    # to EOF and silently deleted from /root/.ssh/config on any
    # `ltvm install --subnet <other>`.
    lines = text.splitlines(keepends=True)
    out = []
    skip = False
    seen_host = False
    for line in lines:
        if SSH_BLOCK_MARKER in line:
            skip = True
            seen_host = False
            continue
        if not skip:
            out.append(line)
            continue
        stripped = line.strip()
        if stripped == "":
            skip = False
            continue
        if line[:1].isspace():
            continue  # an indented option of ltvm's stanza
        if not seen_host and stripped.startswith("Host "):
            seen_host = True
            continue  # ltvm's own Host line
        # A second unindented directive: somebody else's stanza
        # starts here, and it is not ours to remove.
        skip = False
        out.append(line)
    return "".join(out)


def setup_ssh(subnet: str = DEFAULT_SUBNET) -> None:
    """Configure host SSH for fast VM access."""
    log.info("Configuring SSH for fast VM access")

    ssh_dir = Path("/root/.ssh")
    ssh_dir.mkdir(mode=0o700, exist_ok=True)
    config = ssh_dir / "config"

    if config.exists():
        text = config.read_text()
        if SSH_BLOCK_MARKER in text:
            if f"Host {subnet}." in text:
                log.info("SSH config already current")
                return
            # Subnet changed -- strip old block
            log.info("Updating SSH config for new subnet")
            text = strip_ssh_block(text)
            config.write_text(text)

    block = f"""
{SSH_BLOCK_MARKER}
Host {subnet}.*
    StrictHostKeyChecking no
    UserKnownHostsFile /dev/null
    LogLevel ERROR
    ServerAliveInterval 5
    ServerAliveCountMax 3
    ConnectTimeout 5
    User root
"""
    with config.open("a") as f:
        f.write(block)
    config.chmod(0o600)

    log.info("SSH config updated for %s.*", subnet)


# ------------------------------------------------------------------
# Verify
# ------------------------------------------------------------------


def verify(subnet: str = DEFAULT_SUBNET) -> dict[str, Any]:
    """Check existing setup.  Returns dict of results."""
    results: dict[str, Any] = {}
    macos = is_macos()

    # QEMU (x86_64)
    ver = _qemu_installed_version("x86_64")
    results["qemu"] = {
        "installed": ver is not None,
        "version": ver,
        "path": str(QEMU_PREFIX),
    }
    # QEMU (aarch64)
    ver_arm = _qemu_installed_version("aarch64")
    results["qemu_aarch64"] = {
        "installed": ver_arm is not None,
        "version": ver_arm,
    }

    if macos:
        # macOS uses Hypervisor.framework; no /dev/kvm
        results["kvm"] = {
            "available": True,
            "note": "Hypervisor.framework (macOS)",
        }
        results["bridge"] = {
            "up": True,
            "address": None,
            "note": "not required on macOS",
        }
        results["dnsmasq"] = {"running": True, "note": "not required on macOS"}
        results["firewall"] = {"active": None, "trusted": True}
        results["nat"] = {
            "masquerade": True,
            "subnet": subnet,
            "note": "not required on macOS",
        }
        results["ssh"] = {"configured": True, "note": "not required on macOS"}
        bin_path = socket_vmnet_path()
        results["socket_vmnet"] = {
            "installed": bin_path is not None,
            "path": str(bin_path) if bin_path else None,
            "plist": (
                str(SOCKET_VMNET_PLIST_PATH)
                if SOCKET_VMNET_PLIST_PATH.exists()
                else None
            ),
            "loaded": _socket_vmnet_daemon_loaded(),
            "reachable": socket_vmnet_reachable(),
            "socket": str(socket_vmnet_socket_path()),
        }
    else:
        # KVM
        results["kvm"] = {"available": Path("/dev/kvm").exists()}

        # Bridge
        r = _run_quiet(["ip", "-4", "addr", "show", "fcbr0"], check=False)
        bridge_up = r.returncode == 0
        addr = None
        if bridge_up:
            m = re.search(r"inet (\S+)", r.stdout)
            addr = m.group(1) if m else None
        results["bridge"] = {
            "up": bridge_up,
            "address": addr,
        }

        results["dnsmasq"] = _verify_dnsmasq()
        from ltvm_pkg import host_firewall

        results["firewall"] = host_firewall.status()

        # NAT.  None == "could not read the nat table as this user",
        # which counts as OK below for the same reason the SSH config
        # does: this command changes nothing, and a permission wall is
        # not a finding about the host.
        results["nat"] = {
            "masquerade": _nat_masquerade_present(subnet),
            "subnet": subnet,
        }

        # SSH config.  /root is 0700 on most distros, so a non-root
        # `ltvm install --verify` cannot read this -- and Path.exists()
        # does NOT swallow EACCES (only ENOENT/ENOTDIR/EBADF/ELOOP), so
        # an unguarded probe raised PermissionError straight out of
        # verify() and cmd_setup's blanket `except Exception` turned the
        # whole read-only report into "error: [Errno 13] ...", telling
        # the user nothing about QEMU, the bridge, dnsmasq or podman.
        # "Cannot tell" is reported as such and counts as OK below,
        # because this command makes no changes and a permission wall
        # is not a finding about the host's setup.
        results["ssh"] = _verify_ssh_config()

    # Scripts
    results["ltvm"] = {
        "installed": shutil.which("ltvm") is not None,
        "path": shutil.which("ltvm"),
    }

    # podman
    pv = None
    if shutil.which("podman"):
        r = _run_quiet(["podman", "--version"], check=False)
        m = re.search(r"(\d+\.\d+\.\d+)", r.stdout or "")
        pv = m.group(1) if m else "unknown"
    results["podman"] = {
        "installed": pv is not None,
        "version": pv,
    }

    # zstd (used by release_package publish/fetch)
    zv = None
    zstd_path = shutil.which("zstd")
    if zstd_path:
        r = _run_quiet(["zstd", "--version"], check=False)
        m = re.search(r"v?(\d+\.\d+\.\d+)", r.stdout or "")
        zv = m.group(1) if m else "unknown"
    results["zstd"] = {
        "installed": zstd_path is not None,
        "version": zv,
    }

    # Tab completion, per shell.  Reported because `install` sets it up
    # and this is the "did my install take?" command -- but deliberately
    # not in `all_ok` below.  A completion file that went stale across a
    # version bump is normal and self-heals on the next install, and
    # failing the exit code of `install --verify` over it would cry
    # wolf.  `ltvm doctor` is the check that exits non-zero and fixes it.
    from ltvm_pkg import shell_completion

    results["completion"] = {
        r.shell: {"status": r.status, "path": str(r.path)}
        for r in shell_completion.status()
    }

    from ltvm_pkg import rootless

    rd = rootless.readiness()
    # Informational: sudo remains a working path without it.
    results["unprivileged_vms"] = {
        "ready": rd.ok,
        "helper": str(rd.helper) if rd.helper else None,
        "problems": rd.problems,
    }

    # Overall
    # Only the host's own arch is required; the other is cross-arch.
    native_qemu = "qemu" if _host_qemu_arch() == "x86_64" else "qemu_aarch64"
    checks = [
        results[native_qemu]["installed"],
        results["kvm"]["available"],
        results["bridge"]["up"],
        results["dnsmasq"]["running"],
        # None == "could not read the nat table as this user".
        results["nat"]["masquerade"] is not False,
        # None == "could not read ufw's rules as this user".
        results["firewall"]["trusted"] is not False,
        results["ltvm"]["installed"],
        results["podman"]["installed"],
        results["zstd"]["installed"],
        # None == "could not read /root/.ssh/config as this user".
        results["ssh"]["configured"] is not False,
    ]
    if macos:
        checks.append(results["socket_vmnet"]["installed"])
    results["all_ok"] = all(checks)

    return results


def _verify_dnsmasq() -> dict[str, Any]:
    if _systemctl_ok("is-active", "--quiet", LTVM_DNSMASQ_UNIT):
        return {"running": True, "service": LTVM_DNSMASQ_UNIT}
    if LEGACY_DNSMASQ_CONF.exists():
        return {
            "running": _systemctl_ok("is-active", "--quiet", "dnsmasq"),
            "service": "dnsmasq.service",
            "legacy": True,
        }
    return {"running": False, "service": LTVM_DNSMASQ_UNIT}


def _verify_ssh_config() -> dict[str, Any]:
    """Is ltvm's block in /root/.ssh/config?  ``None`` if unreadable.

    Separated out so the EACCES case is explicit: see the call site in
    ``verify``.
    """
    ssh_config = Path("/root/.ssh/config")
    try:
        if not ssh_config.exists():
            return {"configured": False}
        return {"configured": SSH_BLOCK_MARKER in ssh_config.read_text()}
    except PermissionError:
        return {
            "configured": None,
            "reason": (
                f"cannot read {ssh_config} as this user "
                f"(run under sudo to check it)"
            ),
        }


def print_verify(results: dict[str, Any]) -> None:
    """Print verify results in human-readable form."""

    def ok(msg: str) -> None:
        print(f"  {msg}")

    def fail(msg: str) -> None:
        print(f"  WARNING: {msg}")

    native = _host_qemu_arch()
    for arch, key in (("x86_64", "qemu"), ("aarch64", "qemu_aarch64")):
        q = results.get(key, {})
        if q.get("installed"):
            where = f" at {q['path']}" if q.get("path") else ""
            ok(f"QEMU {arch}: {q['version']}{where}")
        elif arch == native:
            fail(f"QEMU {arch}: not installed")
        else:
            ok(f"QEMU {arch}: not installed (optional, for cross-arch targets)")

    kvm = results["kvm"]
    if kvm.get("note"):
        ok(f"KVM: {kvm['note']}")
    elif kvm["available"]:
        ok("KVM: available")
    else:
        fail("KVM: /dev/kvm not found")

    b = results["bridge"]
    if b.get("note"):
        ok(f"Bridge: {b['note']}")
    elif b["up"]:
        ok(f"Bridge: fcbr0 at {b['address']}")
    else:
        fail("Bridge: fcbr0 not found")

    dns = results["dnsmasq"]
    if dns.get("note"):
        ok(f"dnsmasq: {dns['note']}")
    elif dns.get("legacy"):
        state = "running" if dns["running"] else "NOT running"
        msg = (
            f"dnsmasq: the host's dnsmasq.service serves fcbr0 ({state}), "
            f"as an older ltvm set it up -- sudo ltvm install --network "
            f"moves it to {LTVM_DNSMASQ_UNIT}"
        )
        (ok if dns["running"] else fail)(msg)
    elif dns["running"]:
        ok(f"dnsmasq: {dns.get('service', LTVM_DNSMASQ_UNIT)} running")
    else:
        fail(f"dnsmasq: {dns.get('service', LTVM_DNSMASQ_UNIT)} not running")

    fw = results.get("firewall") or {}
    if fw.get("active"):
        if fw["trusted"] is None:
            ok(f"Firewall: {fw['active']} (cannot read its rules as this user)")
        elif fw["trusted"]:
            ok(f"Firewall: {fw['active']} trusts fcbr0")
        else:
            fail(
                f"Firewall: {fw['active']} does not trust fcbr0 -- guests "
                f"cannot reach the host's DNS or DHCP, and may not be "
                f"routed (sudo ltvm install --network)"
            )

    nat = results.get("nat") or {}
    if nat:
        net = f"{nat.get('subnet', DEFAULT_SUBNET)}.0/24"
        if nat.get("note"):
            ok(f"NAT: {nat['note']}")
        elif nat.get("masquerade") is None:
            ok("NAT: cannot read the nat table as this user (needs root)")
        elif nat["masquerade"]:
            ok(f"NAT: MASQUERADE for {net}")
        else:
            fail(f"NAT: no MASQUERADE for {net} -- VMs cannot reach off-host")

    s = results["ltvm"]
    if s["installed"]:
        ok(f"ltvm: {s['path']}")
    else:
        fail("ltvm: not in PATH")

    p = results["podman"]
    if p["installed"]:
        ok(f"podman: {p['version']}")
    else:
        fail("podman: not installed (needed by ltvm)")

    z = results.get("zstd", {})
    if z.get("installed"):
        ok(f"zstd: {z['version']}")
    else:
        fail("zstd: not installed (needed by ltvm target publish/fetch)")

    comp = results.get("completion") or {}
    if not comp:
        ok("tab completion: no supported shell found")
    else:
        broken = {s: c for s, c in comp.items() if c["status"] != "current"}
        if not broken:
            ok(f"tab completion: {', '.join(sorted(comp))}")
        else:
            for shell in sorted(broken):
                fail(
                    f"tab completion ({shell}): {broken[shell]['status']} "
                    f"-- `ltvm doctor --fix` installs it"
                )

    ssh = results["ssh"]
    if ssh.get("note"):
        ok(f"SSH config: {ssh['note']}")
    elif ssh["configured"] is None:
        ok(f"SSH config: {ssh.get('reason', 'could not check')}")
    elif ssh["configured"]:
        ok("SSH config: configured")
    else:
        fail("SSH config: not configured")

    uv = results.get("unprivileged_vms")
    if uv is not None:
        if uv["ready"]:
            via = (
                f"bridge helper {uv['helper']}"
                if uv["helper"]
                else "socket_vmnet"
            )
            ok(f"unprivileged VMs: ready ({via})")
        else:
            ok("unprivileged VMs: unavailable -- " + "; ".join(uv["problems"]))

    sv = results.get("socket_vmnet")
    if sv is not None:
        if not sv["installed"]:
            fail(
                "socket_vmnet: not installed "
                "(run `ltvm install` or `brew install socket_vmnet`)"
            )
        elif sv["reachable"]:
            ok(f"socket_vmnet: reachable at {sv['socket']}")
        elif sv["loaded"]:
            fail(
                f"socket_vmnet: launchd job loaded but socket "
                f"{sv['socket']} not yet open"
            )
        elif sv["plist"]:
            fail(
                f"socket_vmnet: plist at {sv['plist']} not loaded "
                f"(sudo launchctl bootstrap system {sv['plist']})"
            )
        else:
            fail(
                "socket_vmnet: installed but launchd plist missing "
                "(run `ltvm install`)"
            )

    print()
    if results["all_ok"]:
        print("All checks passed.")
    else:
        print("Some checks failed -- re-run setup for missing components.")


# ------------------------------------------------------------------
# ltvm launcher wrapper
# ------------------------------------------------------------------


def _render_ltvm_launcher(python: str, script: str) -> str:
    """Render the /usr/local/bin/ltvm wrapper script text.

    Pins the Python interpreter so PATH drift on the host (e.g. an older
    /usr/bin/python3 shadowing a brew python) can't send ltvm through a
    Python that fails its own 3.10 floor check.
    """
    return f"#!/bin/sh\nexec '{python}' '{script}' \"$@\"\n"


def _desired_ltvm_launcher(repo_ltvm: Path) -> str:
    return _render_ltvm_launcher(sys.executable, str(repo_ltvm.resolve()))


def _ltvm_launcher_needs_write(link: Path, repo_ltvm: Path) -> bool:
    """True if ``link`` isn't already our exact wrapper for ``repo_ltvm``."""
    desired = _desired_ltvm_launcher(repo_ltvm)
    try:
        if link.is_symlink() or not link.exists():
            return True
        return link.read_text() != desired
    except OSError:
        return True


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _verify_qemu_asset(url: str, local: Path, asset: str) -> None:
    """Check a downloaded QEMU tarball against its published sha256.

    Publishers upload ``<asset>.sha256`` next to the tarball (see
    docs/RELEASING.md).  When it is present the digest must match --
    we are about to extract this archive into /opt as root.  When it
    is absent (assets published before the companion file existed) say
    so loudly rather than failing: refusing outright would strand
    every host whose EL release predates it.
    """
    sha_url = url + ".sha256"
    sha_file = local.with_suffix(local.suffix + ".sha256")
    r = _run(
        ["curl", "-fsSL", sha_url, "-o", str(sha_file)],
        check=False,
        quiet=True,
    )
    if r.returncode != 0 or not sha_file.is_file():
        log.warning(
            "no published sha256 for %s -- extracting an unverified "
            "archive into %s as root.  Ask a maintainer to upload "
            "%s.sha256 alongside the asset.",
            asset,
            QEMU_PREFIX,
            asset,
        )
        return

    expected = sha_file.read_text().split()[0].strip().lower()
    actual = _sha256_file(local)
    if actual != expected:
        raise RuntimeError(
            f"Checksum mismatch for pre-built QEMU asset {asset}:\n"
            f"  expected {expected}\n"
            f"  actual   {actual}\n"
            f"Refusing to extract it into {QEMU_PREFIX}.  Re-run to "
            f"retry the download; if it persists, the published asset "
            f"may have been corrupted or replaced."
        )
    log.info("Verified %s against published sha256", asset)


def _current_secure_path() -> list[str]:
    """The secure_path sudo is configured with right now, as a list.

    Under sudo, $PATH *is* secure_path, so asking sudo to print it is
    the most reliable read that doesn't parse /etc/sudoers.  Falls back
    to the conventional set when sudo can't be consulted.
    """
    try:
        r = subprocess.run(
            ["sudo", "-n", "printenv", "PATH"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if r.returncode == 0 and r.stdout.strip():
            return [p for p in r.stdout.strip().split(":") if p]
    except (OSError, subprocess.SubprocessError):
        pass
    return ["/sbin", "/bin", "/usr/sbin", "/usr/bin"]


def _install_sudoers_fragment(path: Path) -> None:
    """Make `sudo ltvm` work without clobbering the distro's secure_path.

    Some distros (Rocky 9, RHEL) ship a secure_path that excludes
    /usr/local/bin, so `sudo ltvm` fails with "command not found".  The
    fix used to be a hardcoded, unscoped
    ``Defaults secure_path="/sbin:/bin:/usr/sbin:/usr/bin:
    /usr/local/sbin:/usr/local/bin"``.  sudoers.d is included at the
    end of /etc/sudoers and the last Defaults wins, so that replaced
    secure_path for *every user and every command*, silently dropping
    whatever the distro had put there -- on Ubuntu that includes
    /snap/bin, so `sudo snap install ...` started reporting
    "snap: command not found" after `ltvm install`.

    Derive the value from the secure_path in force, add only what is
    missing, and skip the directive entirely when nothing is missing.
    Validate with visudo before installing: a parse error in
    /etc/sudoers.d disables sudo altogether.
    """
    wanted = ["/usr/local/sbin", "/usr/local/bin"]
    current = _current_secure_path()
    missing = [d for d in wanted if d not in current]

    # The session identity VM claims use (ltvm_pkg.vm_claim) must survive
    # `sudo ltvm ...`, or a session's own claim would refuse it.
    lines = [
        'Defaults env_keep += "LTVM_OWNER_ID LTVM_OWNER_PID'
        ' CLAUDE_CODE_SESSION_ID CLAUDE_PID"'
    ]
    if missing:
        merged = ":".join(current + missing)
        lines.insert(0, f'Defaults secure_path="{merged}"')
    body = "\n".join(lines) + "\n"

    tmp = path.with_name(f".{path.name}.tmp")
    try:
        tmp.write_text(body)
        tmp.chmod(0o440)
        check = subprocess.run(
            ["visudo", "-cf", str(tmp)], capture_output=True, text=True
        )
        if check.returncode != 0:
            log.warning(
                "refusing to install %s: visudo rejected it: %s",
                path,
                (check.stderr or check.stdout or "").strip(),
            )
            return
        tmp.replace(path)
        path.chmod(0o440)
    except OSError as e:
        log.warning("could not install sudoers fragment %s: %s", path, e)
        return
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass

    if missing:
        log.info(
            "sudo secure_path extended with %s via %s", ", ".join(missing), path
        )
    else:
        log.info(
            "sudo secure_path already sufficient; %s sets env_keep only", path
        )


def _install_ltvm_launcher(link: Path, repo_ltvm: Path) -> bool:
    """Install a shell wrapper at ``link`` that exec()s the repo's ltvm
    under the Python currently executing this code.

    Returns True if a write was performed, False if the existing wrapper
    was already identical (no sudo rewrite needed).
    """
    if not _ltvm_launcher_needs_write(link, repo_ltvm):
        return False

    _sudo_install_text(_desired_ltvm_launcher(repo_ltvm), link, "0755")
    log.info("ltvm launcher installed to %s -> %s", link, sys.executable)
    return True


def _check_stale_ltvm_launcher(link: Path) -> None:
    """Warn if ``link`` is a wrapper pinning a Python that no longer exists.

    Happens after a Homebrew Python version change or a pyenv cleanup:
    the old wrapper still points at a binary that's gone, so any `ltvm`
    invocation fails with a cryptic /bin/sh exec error before Python runs.
    """
    try:
        if not link.exists() or link.is_symlink():
            return
        text = link.read_text()
    except OSError:
        return
    m = re.search(r"^exec '([^']+)'", text, flags=re.MULTILINE)
    if not m:
        return
    pinned = m.group(1)
    if Path(pinned).exists():
        return
    log.warning(
        "stale ltvm launcher at %s points to missing Python %s; "
        "re-run `./ltvm install` to repin it.",
        link,
        pinned,
    )


# ------------------------------------------------------------------
# Top-level orchestration
# ------------------------------------------------------------------


def _run_setup_macos(
    steps: list[str] | None = None,
    force: bool = False,
) -> None:
    if os.geteuid() == 0:
        raise RuntimeError(
            "Do not run `ltvm install` as root on macOS: Homebrew refuses "
            "to run as root.  Run it as your normal user -- it will invoke "
            "sudo only for the specific operations that need it."
        )

    all_steps = steps is None
    active: set[str] = set(steps or ["qemu", "network", "podman"])

    log.info("Host: macOS %s (%s)", platform.mac_ver()[0], platform.machine())

    ltvm_script = REPO_ROOT / "ltvm"
    link = Path("/usr/local/bin/ltvm")
    _check_stale_ltvm_launcher(link)
    need_launcher = ltvm_script.exists() and _ltvm_launcher_needs_write(
        link, ltvm_script
    )
    if "qemu" in active or need_launcher:
        _sudo_prime(
            f"Installing ltvm on macOS needs sudo for /opt/qemu and {link}"
        )

    if "qemu" in active:
        install_qemu_macos(force=force)
        install_image_tools_macos(force=force)
        from ltvm_pkg import vm_claim

        vm_claim.ensure_claims_dir()

    if "network" in active:
        # The ltvm group before socket_vmnet's plist, which makes the
        # socket that group's; and hosts.d before dnsmasq, which reads it
        # at start.
        _setup_shared_vm_dirs_macos()
        install_socket_vmnet_macos(force=force)
        install_socket_vmnet_launchd_macos(force=force)
        install_sshpass_macos(force=force)
        install_dnsmasq_macos(force=force)
        install_dnsmasq_reload_macos(force=force)

    if "podman" in active:
        install_podman_macos(force=force)

    if ltvm_script.exists():
        if need_launcher:
            _install_ltvm_launcher(link, ltvm_script)
        else:
            log.info("ltvm launcher already current at %s", link)

    if all_steps:
        _record_host_setup()
        log.info("")
        log.info("Install complete.")
        log.info("")
        log.info("Note: VMs use socket_vmnet (vmnet-shared) for networking;")
        log.info(
            "a small dnsmasq is bound to %s for VM<->VM name resolution.",
            DEFAULT_VMNET_GATEWAY,
        )
        log.info("")
        log.info("Next:")
        log.info("  ltvm target fetch rocky9")


def _record_host_setup() -> None:
    """Note that this host now has every install step this ltvm knows.

    Only a full install records: one step alone leaves the others as
    they were.  A failure costs a stale-host notice, not the install.
    """
    from ltvm_pkg import host_setup_version as hsv

    try:
        hsv.write_record()
    except Exception as e:  # noqa: BLE001
        log.warning(
            "could not record host setup in %s: %s", hsv.record_path(), e
        )
        return
    log.info(
        "Host setup version %d recorded in %s",
        hsv.HOST_SETUP_VERSION,
        hsv.record_path(),
    )


def run_setup(
    steps: list[str] | None = None,
    subnet: str | None = None,
    force: bool = False,
) -> None:
    """Run host setup.

    steps: list of step names, or None for all.
           Valid: "qemu", "network", "install", "ssh".
    """
    if is_macos():
        _run_setup_macos(steps=steps, force=force)
        return

    if os.geteuid() != 0:
        raise RuntimeError("Must run as root")

    # Resolve once: setup_network and setup_ssh must agree on the range,
    # and so must the VM_DIR/subnet file vm_net reads later.
    subnet = choose_subnet(subnet)

    host = HostInfo()
    log.info("Host: %s", host)

    check_prerequisites(host)

    all_steps = steps is None
    active: set[str] = set(steps or ["qemu", "network", "install", "ssh"])

    # KVM: hard-fail on full setup, warn on individual
    # steps
    if all_steps:
        check_kvm(require=True)
    else:
        check_kvm(require=False)

    if "qemu" in active:
        install_qemu(host, force=force)
    if "network" in active:
        setup_network(host, subnet=subnet, force=force)
    if "install" in active:
        install_scripts(host)
    if "ssh" in active:
        setup_ssh(subnet=subnet)

    # Always install the ltvm launcher in PATH
    ltvm_script = REPO_ROOT / "ltvm"
    if ltvm_script.exists():
        link = Path("/usr/local/bin/ltvm")
        _check_stale_ltvm_launcher(link)
        _install_ltvm_launcher(link, ltvm_script)

        # Some distros (Rocky 9, RHEL) ship sudoers with secure_path that
        # excludes /usr/local/bin, so `sudo ltvm` would fail with "command
        # not found".  Also preserve the session-scoped VM owner through
        # `sudo ltvm cluster create` on hosts where VMs still need root.
        # Drop in a sudoers fragment for both settings.
        sudoers_d = Path("/etc/sudoers.d")
        if sudoers_d.is_dir():
            _install_sudoers_fragment(sudoers_d / "ltvm")

    # Install tab completion for every shell this host has.  The
    # shellcode is baked into the system completion directory rather
    # than loaded via `register-python-argcomplete` at shell startup:
    # that script lives in the venv's bin/, which `sudo ltvm install`
    # does not have on PATH, and baking it keeps completion working if
    # the venv is later rebuilt or moved.
    #
    # Never fatal.  Tab completion is a convenience, and an install
    # that otherwise succeeded should not report failure because a
    # completion directory was read-only.
    from ltvm_pkg import shell_completion

    advice = shell_completion.argcomplete_missing()
    if advice:
        # One line of advice beats one raw ImportError per shell.
        log.warning(
            "Tab completion needs argcomplete: %s (then: ltvm doctor --fix)",
            advice,
        )
    else:
        for result in shell_completion.install():
            if result.status in ("installed", "unchanged"):
                log.info("Tab completion (%s): %s", result.shell, result.path)
            elif result.status == "failed":
                log.warning(
                    "Tab completion (%s) failed at %s: %s",
                    result.shell,
                    result.path,
                    result.detail,
                )
            else:
                log.debug(
                    "Tab completion (%s) skipped: %s",
                    result.shell,
                    result.detail,
                )

    from ltvm_pkg import host_cpufreq, site_config

    if host_cpufreq.slow_cpus() and not host_cpufreq.left_alone():
        ok, done = host_cpufreq.apply()
        if ok:
            log.info(
                "cpufreq governor: %s ([host] cpufreq = leave in %s opts out)",
                done,
                site_config.path(),
            )
        else:
            log.warning("cpufreq governor: %s", done)

    from ltvm_pkg import host_ksm

    if host_ksm.wanted():
        ok, done = host_ksm.apply()
        if ok:
            log.info(
                "KSM: %s ([host] ksm = leave in %s opts out)",
                done,
                site_config.path(),
            )
        else:
            log.warning("KSM: %s", done)
    elif host_ksm.running() is not None and host_ksm.ksmtuned_active():
        note = host_ksm.ksmtuned_note()
        if note:
            log.info("%s", note)
    if host_ksm.running() is not None and not host_ksm.ksmtuned_installed():
        log.info("KSM: %s", host_ksm.KSMTUNED_HINT)

    if all_steps:
        _record_host_setup()
        log.info("")
        log.info("Install complete.")
        log.info("")
        log.info("Next:")
        log.info("  ltvm target fetch rocky9")
        log.info(
            "  ltvm create co1-test --target rocky9 --vcpus 2 --mdt-disks 1 --ost-disks 2"
        )
        log.info("  ltvm llmount co1-test")
