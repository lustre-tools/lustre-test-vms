"""Data models and constants for QEMU VM management."""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import json
import logging
import mmap
import os
import re
import sys
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from . import whpx_state
from .lockfiles import lock_file, remove_held
from .nic_spec import NicSpec, NicSpecError, load_stored, parse_speed
from .qemu_config import QEMU_PREFIX, qemu_bin_dir


def _atomic_write(
    path: Path,
    text: str,
    mode: int = 0o644,
    *,
    noninteractive: bool = False,
) -> None:
    """Write ``text`` to ``path`` atomically.

    Delegates to ``priv.atomic_write`` so .info / subnet / etc.
    writes into the root-owned ``VM_DIR`` work transparently when
    ltvm runs as the invoking user (sudo-fallback inside the helper).
    ``noninteractive`` restricts that fallback to ``sudo -n``; see
    ``VMInfo.update_deploy``.
    """
    from .priv import atomic_write as _priv_atomic_write

    _priv_atomic_write(path, text, mode=mode, noninteractive=noninteractive)


# ── constants ────────────────────────────────────────────
# Configurable via environment variables; defaults match the
# standard install layout from `ltvm setup`.

VM_DIR = Path(os.environ.get("LTVM_VM_DIR", "/opt/qemu-vms"))

log = logging.getLogger(__name__)
QEMU_BIN = qemu_bin_dir(QEMU_PREFIX)
QEMU_IMG = str(QEMU_BIN / "qemu-img")


def qemu_binary_for_arch(
    arch: str = "x86_64", *, bin_dir: Path | None = None
) -> str:
    """Find the emulator in the selected installation."""
    import shutil

    if bin_dir is None:
        bin_dir = QEMU_BIN
    name = f"qemu-system-{arch}"
    candidate = bin_dir / name
    if (
        arch != "x86_64"
        and not candidate.exists()
        and "LTVM_QEMU_PREFIX" not in os.environ
        and bin_dir == QEMU_PREFIX / "bin"
    ):
        return shutil.which(name) or str(candidate)
    return str(candidate)


@functools.cache
def qemu_mentions(qemu: str, text: bytes) -> bool:
    """Whether *text* is in the binary *qemu*, for a feature that no
    option of QEMU's lists."""
    try:
        with (
            open(qemu, "rb") as f,
            mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as image,
        ):
            return image.find(text) != -1
    except (OSError, ValueError):
        return False


def accel_for(arch: str) -> str:
    """The accelerator QEMU runs an *arch* guest with: kvm, hvf or tcg.

    The host's native one only when the host arch matches the guest
    (accelerators can't run a different ISA): KVM on Linux, HVF on
    macOS.  Cross-arch VMs fall back to TCG emulation.

    LTVM_FORCE_TCG=1 forces software emulation regardless of arch.
    Needed for guest kernels whose translation granule the host
    hypervisor cannot provide (Apple Silicon HVF has no 64 KiB granule,
    so a CONFIG_ARM64_64K_PAGES guest dies in early MMU setup with no
    console output at all).
    """
    import platform

    names = {"x86_64": ("x86_64", "amd64"), "aarch64": ("aarch64", "arm64")}
    if os.environ.get("LTVM_FORCE_TCG") == "1":
        return "tcg"
    if platform.machine() not in names.get(arch, ()):
        return "tcg"
    return "hvf" if platform.system() == "Darwin" else "kvm"


def qemu_machine_for_arch(arch: str = "x86_64") -> str:
    """Return the -machine argument for a given arch."""
    accel = accel_for(arch)
    if arch == "x86_64":
        # q35 matches the aarch64 'virt' path: PCIe root complex, full
        # device set, virtio-*-pci drivers.  Benchmarked against microvm
        # at ~+300 ms create-to-ssh (within create-path noise) with no
        # measurable memory delta, in exchange for:
        #   * one device-wiring model shared with aarch64
        #   * PCIe passthrough (vfio-pci) becomes possible
        #   * PCIe hotplug of disks/NICs (currently destroy/recreate)
        #   * QEMU version floor drops (microvm needs 4.0+; q35 is older)
        # Kernel cmdline and root=/dev/vda are unchanged; virtio-blk-pci
        # still presents as /dev/vda to the guest.
        return f"q35,accel={accel}"
    if arch == "aarch64":
        # its=off under nested KVM on Apple Silicon (see
        # _nested_kvm_on_apple): MSIs routed through the emulated ITS
        # lose wakeups there, and the guest sits in cpu_do_idle forever
        # a few seconds after init.  Without an ITS, virtio-pci falls
        # back to wired INTx interrupts, which are delivered reliably.
        its = ",its=off" if accel == "kvm" and _nested_kvm_on_apple() else ""
        return f"virt,accel={accel},gic-version=max{its}"
    return f"virt,accel={accel}"


def _nested_kvm_on_apple(cpuinfo: Path = Path("/proc/cpuinfo")) -> bool:
    """True when this Linux host runs on an Apple CPU (implementer 0x61).

    On Apple Silicon /dev/kvm exists inside a VM with nested
    virtualization enabled by the macOS hypervisor, so KVM guests here are
    nested ones.  There, a guest whose virtio-pci MSIs go through the
    GICv3 ITS boots past init and then stops taking interrupts: the
    vCPU idles in WFI with nothing ever waking it (verified on an M3
    Pro, macOS 26.5, Ubuntu 26.04's 7.0 kernel, QEMU 10.2.1, rocky9
    guest; trapping WFI in the L1 KVM does not help).  With its=off the
    same guest boots in ~9 s and runs CPU-bound work at the L1's own
    speed, 3-40x faster than TCG.
    """
    try:
        with cpuinfo.open() as f:
            for line in f:
                key, _, value = line.partition(":")
                if key.strip() == "CPU implementer":
                    return value.strip().lower() == "0x61"
    except OSError:
        pass
    return False


DISK_SIZE_BYTES = 500 * 1024 * 1024  # 500 MiB default

# QEMU cache modes a VM's disks may take (--disk-cache).
DISK_CACHE_MODES = ("none", "writeback", "writethrough", "directsync", "unsafe")
# The mode of a VM that names none, unless /etc/ltvm.conf's `[storage]
# disk_cache` names another.  unsafe drops QEMU's host fdatasync on each
# guest flush: the guest still sees its flushes complete in order, and
# only a host crash can lose what it wrote, which a test VM can afford.
DEFAULT_DISK_CACHE = "unsafe"
# The cache mode of a disk that two QEMUs open at once.  Both must use
# the same one: a write one process holds in the host page cache is
# invisible to the other's O_DIRECT reads, and the MMP block is exactly
# such a write.  "none" bypasses the host cache on both sides, as a
# shared SAN LUN would.
SHARED_DISK_CACHE = "none"
DISK_CACHE_SITE_SECTION = "storage"
DISK_CACHE_SITE_KEY = "disk_cache"
_disk_cache_warned: set[str] = set()


def default_disk_cache() -> str:
    """`[storage] disk_cache` from /etc/ltvm.conf, else unsafe.  A bad
    value warns once and is ignored, as the other site settings are."""
    import configparser

    from . import site_config

    site = site_config.path()
    try:
        parser = site_config.load()
        mode = parser.get(
            DISK_CACHE_SITE_SECTION, DISK_CACHE_SITE_KEY, fallback=""
        ).strip()
    except configparser.Error as e:
        problem = f"ignoring [{DISK_CACHE_SITE_SECTION}] in {site}: {e}"
    else:
        if not mode or mode in DISK_CACHE_MODES:
            return mode or DEFAULT_DISK_CACHE
        problem = (
            f"ignoring [{DISK_CACHE_SITE_SECTION}] {DISK_CACHE_SITE_KEY} "
            f"in {site}: {mode!r} is not one of {', '.join(DISK_CACHE_MODES)}"
        )
    if problem not in _disk_cache_warned:
        _disk_cache_warned.add(problem)
        print(f"warning: {problem}", file=sys.stderr)
    return DEFAULT_DISK_CACHE


# qemu-img preallocation modes for the data disks (--disk-prealloc).
# Unset makes them sparse, as truncate does.
DISK_PREALLOC_MODES = ("falloc", "full")

# Root (OS) disk.  The overlay is grown to this at create time and the
# guest's rc.local resize2fs's the root filesystem into it on every
# boot, so raising it is all it takes to give a VM more room.
ROOT_SIZE_BYTES = 8 * 1024 * 1024 * 1024  # 8 GiB default

# ltvm repo root -- single source of truth in paths.py so target_config
# (build side) and vm_state (runtime side) cannot drift.  Imported here
# rather than at the top of the file because vm_state.py is a hub other
# modules import from; isolating the helper import prevents an
# initialization cycle (paths.py -> vm_state.py -> paths.py).  E402 is
# suppressed deliberately for that reason.
from .paths import find_ltvm_root  # noqa: E402

_LTVM_ROOT = find_ltvm_root()
TARGETS_YAML = _LTVM_ROOT / "targets" / "targets.yaml"


@dataclass
class OSArtifacts:
    image: Path
    kernel: Path
    default_mem: int = 2048
    arch: str = "x86_64"


def resolve_os_artifacts(
    os_name: str,
    arch: str = "x86_64",
    kernel: str | None = None,
    variant: str = "base",
) -> OSArtifacts:
    """Return image, kernel paths and defaults for a target OS.

    Looks in artifacts/<os>/ in the repo (from fetch or build).
    No separate install step needed.

    ``kernel`` may be:
      - None: use the target's default kernel and its paired image.
      - a kernel name (short or full, e.g. ``5.14-rhel9.7`` or
        ``5.14-rhel9.7-5.14.0-611.13.1.el9_7_lustre``): resolved to the
        matching kernel dir under artifacts/<os>/kernels/.

    To use an out-of-tree vmlinuz, symlink or copy it into
    artifacts/<os>/kernels/<name>/vmlinuz and pass the name.
    """
    # Resolve target config via the single TargetConfig source of truth
    # rather than re-parsing targets.yaml here.  TargetConfig owns
    # schema validation and default resolution.
    from .target_config import TargetConfig

    try:
        tc = TargetConfig(os_name, arch=arch, variant=variant)
    except ValueError as e:
        # TargetConfig raises ValueError for unknown target; callers
        # expect FileNotFoundError from this helper.
        raise FileNotFoundError(str(e)) from e

    # resolve_kernel honours a variant kernel pin (e.g. mofed-24 pins
    # to rhel9.5 because MOFED 24.10's source predates rhel9.7's
    # NETIF_F_NETNS_LOCAL backport) and falls back to default_kernel
    # for base / unpinned variants.  Bare default_kernel would ignore
    # the pin and route the VM to the wrong image.
    kernel_suffix = tc.resolve_kernel(None)
    default_mem = tc.default_mem

    effective_arch = tc.arch
    default_arch = "x86_64"

    output_dir = tc.output_dir

    arch_hint = (
        f" --arch {effective_arch}" if effective_arch != default_arch else ""
    )

    # ── Step 1: Resolve the kernel directory name we should use. ──
    #
    # --kernel takes a name (short or full lustre-target, e.g.
    # ``5.14-rhel9.7`` or ``5.14-rhel9.7-5.14.0-503.40.1.el9_5``).
    # Exact match first, then prefix match against kernels/.
    kern: Path | None = None
    kernel_dirname: str | None = None
    kernels_root = output_dir / "kernels"

    if kernel:
        # A kernel name is one artifact *directory* name, so it has to
        # be a single path component.  Python's "/" makes
        # `kernels_root / "/abs/dir"` yield "/abs/dir", so an absolute
        # value escaped the artifacts tree entirely: the kernel was
        # taken from /abs/dir/vmlinuz and the image looked for at
        # /abs/dir/base.ext4, a pair with no relationship to the
        # target.  A relative value with a separator escapes the same
        # way.  Easy to reach, because --kernel's help said "Explicit
        # kernel path" (it is a version name; fixed) and the file
        # completer invited one.
        if Path(kernel).is_absolute() or len(Path(kernel).parts) != 1:
            raise FileNotFoundError(
                f"--kernel takes a kernel version name, not a path: "
                f"{kernel!r}\n"
                f"Names are the directory names under "
                f"{kernels_root}  (see: ltvm build status)"
            )
        # Exact match first, then prefix match -- via the shared
        # resolver, so a VM boots the same kernel that `build status`
        # and `target publish` reason about.  This used to pick the
        # newest by mtime, which is a different question: rebuilding an
        # older point release most recently made `ltvm create` choose
        # it while everything else chose the newer one, pairing a
        # kernel with another build's modules.
        from .target_config import matching_kernel_dirs, resolve_kernel_dir

        cand = kernels_root / kernel
        if cand.is_dir():
            kernel_dirname = kernel
        else:
            if matching_kernel_dirs(kernels_root, kernel):
                kernel_dirname = resolve_kernel_dir(kernels_root, kernel)
            else:
                raise FileNotFoundError(
                    f"No kernel matching {kernel!r} for '{os_name}' "
                    f"(arch={effective_arch})\n"
                    f"Run: ltvm build kernel {os_name} "
                    f"--kernel {kernel}{arch_hint}  "
                    f"(or: ltvm target fetch {os_name}{arch_hint})"
                )
    else:
        # No override: use default kernel suffix. If the default
        # isn't built, fail loudly rather than silently using
        # some other built kernel -- the caller must opt in via
        # --kernel to use a non-default.
        if kernel_suffix:
            from .target_config import (
                matching_kernel_dirs,
                resolve_kernel_dir,
            )

            cand = kernels_root / kernel_suffix
            if cand.is_dir():
                kernel_dirname = kernel_suffix
            elif matching_kernel_dirs(kernels_root, kernel_suffix):
                # The target's default, not something the user typed:
                # resolve quietly.  The create banner prints the full
                # kernel dir it settled on.
                kernel_dirname = resolve_kernel_dir(
                    kernels_root, kernel_suffix, warn=False
                )
        if kernel_dirname is None and kernels_root.is_dir():
            any_built = sorted(
                d.name for d in kernels_root.iterdir() if d.is_dir()
            )
            if any_built:
                built_list = ", ".join(any_built)
                raise FileNotFoundError(
                    f"Default kernel {kernel_suffix!r} for "
                    f"'{os_name}' (arch={effective_arch}) is not "
                    f"built.\n"
                    f"Built kernels: {built_list}\n"
                    f"Run: ltvm build kernel {os_name} "
                    f"--kernel {kernel_suffix}{arch_hint}  "
                    f"(to build the default), or re-run with "
                    f"--kernel <existing> to use one of the "
                    f"kernels already built."
                )

    if kernel_dirname is None:
        raise FileNotFoundError(
            f"No kernels built for '{os_name}' "
            f"(arch={effective_arch})\n"
            f"Run: ltvm target fetch {os_name}{arch_hint}  "
            f"(or: ltvm build kernel {os_name}{arch_hint})"
        )

    # Pick the actual kernel binary file if the caller didn't pass a path.
    if kern is None:
        from .kernel_store import current_kernel

        kdir = kernels_root / kernel_dirname
        # The versioned file, which no rebuild overwrites (kernel_store).
        kern = current_kernel(kdir)
        if kern is None:
            raise FileNotFoundError(
                f"Kernel directory exists but has no vmlinuz/vmlinux: "
                f"{kdir}\n"
                f"A build may be in progress, was interrupted, or "
                f"failed partway through.  Check: ltvm build status"
            )

    # ── Step 2: Locate the image paired with this kernel. ──
    # Layout (the image file itself is named by image_store):
    #   artifacts/<os>[/<arch>]/images/<kernel-dirname>/            (base)
    #   artifacts/<os>[/<arch>]/images/<kernel-dirname>/<variant>/  (variant)
    from .image_store import current_image

    base_img_dir = output_dir / "images" / kernel_dirname
    img_dir = base_img_dir if variant == "base" else base_img_dir / variant
    img = current_image(img_dir)
    if img is None:
        variant_hint = f" --variant {variant}" if variant != "base" else ""
        raise FileNotFoundError(
            f"No image for '{os_name}' kernel={kernel_dirname} "
            f"variant={variant} (arch={effective_arch})\n"
            f"Run: ltvm build image {os_name} "
            f"--kernel {kernel_dirname}{arch_hint}{variant_hint}  "
            f"(or: ltvm target fetch {os_name}{arch_hint})"
        )

    return OSArtifacts(
        image=img, kernel=kern, default_mem=default_mem, arch=effective_arch
    )


OVERLAYS = VM_DIR / "overlays"
SOCKETS = VM_DIR / "sockets"
BRIDGE = "fcbr0"


def _read_subnet() -> str:
    """Return the persisted subnet, or the default.

    `ltvm setup --subnet X` writes the chosen subnet to VM_DIR/subnet
    so that vm_net.alloc_ip() (which runs in a separate process from
    setup) sees the same value as the host bridge config.  Without this
    file, --subnet would only configure the host side and VMs would
    silently get IPs from the wrong range.

    On macOS the default has to track the socket_vmnet gateway
    (LTVM_VMNET_GATEWAY, 192.168.105.1 by default) -- otherwise
    alloc_ip hands out 192.168.100.x IPs while the guest DHCPs onto
    the 192.168.105.x vmnet, and wait_for_ssh hangs talking to a
    nonexistent address.
    """
    env = os.environ.get("LTVM_SUBNET")
    if env:
        return env
    f = VM_DIR / "subnet"
    if f.is_file():
        v = f.read_text().strip()
        if v:
            return v
    # One return, not one per platform: mypy evaluates sys.platform,
    # so a return after an early darwin one is "unreachable" on a Mac.
    subnet = "192.168.100"
    if sys.platform == "darwin":
        gw = os.environ.get("LTVM_VMNET_GATEWAY", "192.168.105.1")
        subnet = gw.rsplit(".", 1)[0]
    return subnet


def _read_extra_subnet() -> str:
    """Return the subnet every extra (--nic) NIC is addressed from.

    Overridable with ``$LTVM_EXTRA_SUBNET`` or ``VM_DIR/extra-subnet``
    so a host whose real network already uses the default can move it.
    """
    env = os.environ.get("LTVM_EXTRA_SUBNET")
    if env:
        return env
    f = VM_DIR / "extra-subnet"
    if f.is_file():
        v = f.read_text().strip()
        if v:
            return v
    return "172.16.100"


def _validate_subnet6(prefix: str, source: str) -> str:
    """Check an overriding /64 prefix is four hextets.

    Only the shape is checked: an override may use short hextets, and
    then gets short addresses, which is the operator's choice.
    """
    hextets = prefix.split(":")
    if len(hextets) != 4:
        raise ValueError(
            f"{source} must be exactly four colon-separated hextets "
            f"(a /64 prefix with no trailing '::'), got {prefix!r}"
        )
    for h in hextets:
        if not 1 <= len(h) <= 4:
            raise ValueError(
                f"{source} hextet {h!r} is not 1-4 hex digits: {prefix!r}"
            )
        try:
            int(h, 16)
        except ValueError:
            raise ValueError(
                f"{source} hextet {h!r} is not hexadecimal: {prefix!r}"
            ) from None
    return prefix


def _read_extra_subnet6() -> str:
    """Return the /64 prefix every extra (--nic) NIC is addressed from.

    Overridable with ``$LTVM_EXTRA_SUBNET6`` or ``VM_DIR/extra-subnet6``,
    mirroring ``_read_extra_subnet()``.  The default keeps every address
    at full width; an override is taken as given.
    """
    env = os.environ.get("LTVM_EXTRA_SUBNET6")
    if env:
        return _validate_subnet6(env, "LTVM_EXTRA_SUBNET6")
    f = VM_DIR / "extra-subnet6"
    if f.is_file():
        v = f.read_text().strip()
        if v:
            return _validate_subnet6(v, str(f))
    return "fd17:2016:1000:f100"


SUBNET = _read_subnet()
GATEWAY = f"{SUBNET}.1"
# Extra NICs share ONE network of their own -- the Lustre network --
# separate from mgmt.  Separate from mgmt because two scope-link routes
# for the mgmt prefix made the guest send all peer traffic out eth0.
# Shared between the extras because LNet multi-rail is several NIs on
# one LNet network; a network per NIC index would instead give one
# rail each on o2ib0 and o2ib1.  Two NICs on one subnet is ordinary
# Linux multi-homing, and needs the source-based policy routing that
# targets/common/rc.local installs.
EXTRA_SUBNET = _read_extra_subnet()
# Every network ltvm hands out is a /24.  Guest-side prefix length is
# carried on the kernel cmdline (fc_nic_prefixes=) rather than being
# hardcoded in rc.local.
PREFIX_LEN = 24
# The extra NICs additionally carry one static ULA each, from a single
# /64 that echoes EXTRA_SUBNET.  Mgmt (eth0) stays IPv4 only.
EXTRA_SUBNET6 = _read_extra_subnet6()
PREFIX_LEN6 = 64


def nic_ip6(ipv4: str) -> str:
    """The IPv6 address paired with an extra NIC's IPv4 address.

    The interface ID spells out the four IPv4 octets, each as 'f'
    followed by the octet zero-padded to three decimal digits, so
    172.16.100.203 pairs with

        fd17:2016:1000:f100:f172:f016:f100:f203

    The leading 'f' puts every hextet above 0x1000, which is what keeps
    the address at its full 39-character width: no hextet can lose a
    leading zero and none can be zero, so inet_ntop can never emit a
    '::'.  The NID is then 43 characters against LNET_NIDSTR_SIZE of
    64, versus 19 for the longest IPv4 NID.

    The encoding is injective in the whole IPv4 address, so uniqueness
    is inherited from the IPv4 allocator -- there is deliberately no
    second allocator and no second uniqueness rule.
    """
    octets = ipv4.split(".")
    if len(octets) != 4:
        raise ValueError(f"not an IPv4 address: {ipv4!r}")
    return ":".join([EXTRA_SUBNET6] + [f"f{int(o):03d}" for o in octets])


def subnet_for_nic(idx: int) -> str:
    """Return the /24 prefix NIC *idx* is addressed from.

    Index 0 is the mgmt NIC (eth0); 1..N are the extras (eth1..ethN),
    which all share EXTRA_SUBNET.
    """
    if idx == 0:
        return SUBNET
    if EXTRA_SUBNET == SUBNET:
        raise ValueError(
            f"extra-NIC subnet {EXTRA_SUBNET}.0/24 is the mgmt subnet; "
            f"set LTVM_EXTRA_SUBNET to a different network"
        )
    return EXTRA_SUBNET


MARKER = "# qemu-vm"
ROOT_PASSWORD = "initial0"
# How long create and start wait for a guest to answer ssh.  First boot
# has taken over 30s beside a Lustre build, and the wait ends as soon as
# ssh answers or QEMU exits, so the default is generous.  Cross-arch
# (TCG) boots are 5-20x slower again: LTVM_SSH_TIMEOUT.
#
# LTVM_SSH_TIMEOUT_DEFAULT replaces the 120 when LTVM_SSH_TIMEOUT is not
# set: `cluster create` hands it to its per-node children (see
# CLUSTER_SSH_TIMEOUT), so a user's explicit LTVM_SSH_TIMEOUT still wins
# and an emulated guest is still scaled (ssh_wait_budget looks only at
# LTVM_SSH_TIMEOUT).
SSH_TIMEOUT = int(
    os.environ.get("LTVM_SSH_TIMEOUT")
    or os.environ.get("LTVM_SSH_TIMEOUT_DEFAULT")
    or "120"
)
# What `cluster create` waits per node for ssh unless LTVM_SSH_TIMEOUT
# says otherwise.  The nodes boot at once and share the host's CPU and
# disk, and four rocky9 nodes did not answer in 120s.  Only a ceiling:
# the wait ends as soon as ssh answers.
CLUSTER_SSH_TIMEOUT = 400


def cluster_ssh_timeout() -> int:
    """Per-node ssh wait for `cluster create`: LTVM_SSH_TIMEOUT if set,
    else CLUSTER_SSH_TIMEOUT."""
    return int(os.environ.get("LTVM_SSH_TIMEOUT") or CLUSTER_SSH_TIMEOUT)


DEFAULT_TARGET = "rocky9"


def lustre_libdir(os_family: str = "rhel") -> str:
    """Return the on-VM Lustre library directory for the given OS family.

    rhel uses /usr/lib64; debian uses /usr/lib.  This is the single
    source of truth for that path; deploy.py and vm_cluster.py both
    derive everything else from it.
    """
    return "/usr/lib/lustre" if os_family == "debian" else "/usr/lib64/lustre"


# Exit codes
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_NOT_FOUND = 2
EXIT_TIMEOUT = 3
EXIT_UNREACHABLE = 4
# suite run with a selection, or a queue's mandatory subtests: nothing
# failed, but a requested subtest did not pass (or, with --require ran,
# did not run).
EXIT_UNMET = 5
# suite run --wait: a subtest ran far past its usual time, so the wait
# ended with the run still going.
EXIT_HUNG = 6


# ── VM data ──────────────────────────────────────────────


def remote_dir() -> Path:
    """Where the copies of other hosts' VM records live."""
    return SOCKETS / "remote"


def has_record(name: str) -> bool:
    """Whether VM *name* exists, here or on another host that this one
    drives."""
    return any((d / f"{name}.info").exists() for d in (SOCKETS, remote_dir()))


@dataclass
class VMInfo:
    name: str
    ip: str
    pid: int = 0
    tap: str = ""
    mac: str = ""
    vcpus: int = 2
    mem: int = 2048
    mdt_disks: int = 0
    ost_disks: int = 0
    # Data disks after those, which the VM's layout does not use: a fork of
    # a base template keeps the template's whole set (vm_fork.Template).
    spare_disks: int = 0
    disk_size: int = DISK_SIZE_BYTES  # per-disk size in bytes
    root_size: int = ROOT_SIZE_BYTES  # root (OS) disk size in bytes
    image: str = ""  # base image path; empty = default (rocky9)
    kernel: str = ""  # kernel path; empty = default (vmlinux)
    created: int = 0  # epoch seconds when VM was created
    last_boot: int = 0  # epoch seconds when QEMU was last started
    last_deploy: int = 0  # epoch seconds when last deploy ran
    build_path: str = ""  # Lustre build tree last deployed
    setup_source: str = ""
    # The SETTINGS that the last deploy left, and under "deploy" its
    # last_deploy: an older ltvm's deploy changes only that one, and then
    # these are out of date and the guest's cfg/local.sh says (load_nodes).
    lustre: dict[str, Any] = field(default_factory=dict)
    kver: str = ""  # kernel version running in the VM
    base_image: str = ""  # base image name (e.g. rocky9-base.ext4)
    # Size and mtime of the image file at create time (image_store); a
    # start refuses an overlay whose base image no longer matches.
    image_id: str = ""
    # Size and mtime of the kernel file at create time (kernel_store); a
    # start refuses a VM whose kernel no longer matches its modules.
    kernel_id: str = ""
    os_id: str = ""  # OS identifier (e.g. rocky9, ubuntu24)
    arch: str = "x86_64"  # CPU architecture (x86_64, aarch64)
    disable_nesting: bool = False  # No nested virtualization under WHPX.
    nesting: bool = False  # Arm EL2 under macOS HVF, off unless asked for.
    creator: str = (
        ""  # username that created the VM (SUDO_USER, or "" for legacy)
    )
    # Opaque lifecycle owner/session ID.  New creates always set this from
    # --owner-id, LTVM_OWNER_ID, or a typed pid:<n> fallback.  None preserves
    # compatibility with .info files written before ownership was introduced.
    owner_id: str | None = None
    creation_id: str = ""
    variant: str = "base"  # target variant (e.g. mofed); "base" is the default
    # Extra NICs beyond the mgmt NIC (eth0), in order, as parsed from
    # --nic (see nic_spec.NicSpec).
    # The management NIC is *not* included here -- this list describes
    # additional NICs that will be wired as eth1, eth2, ... in the guest.
    # Backward compat: older .info files (pre-nic field) load as an empty
    # list, so existing single-NIC VMs behave exactly as before.
    nics: list[NicSpec] = field(default_factory=list)

    # Per-extra-NIC IPs.  Index i in nic_ips is the IP for the
    # corresponding entry in nics (i.e. eth{i+1} in the guest).  Always
    # len(nic_ips) == len(nics) on a freshly-created VM; older .info
    # files without this field load as an empty list.  Mgmt IP stays
    # in `self.ip`.
    nic_ips: list[str] = field(default_factory=list)

    # Per-extra-NIC IPv6 addresses, index-parallel to nics and to
    # nic_ips.  Recorded at create time so the guest and deploy read
    # one fact rather than each recomputing it.  Older .info files
    # without this field load as an empty list, and a VM with none is
    # addressed exactly as before.  Mgmt (eth0) is IPv4 only.
    nic_ip6s: list[str] = field(default_factory=list)

    # For passthrough NICs: which host driver owned each BDF before we
    # bound it to vfio-pci.  Populated by cmd_create after
    # vfio.bind_to_vfio(); consumed by cmd_destroy to rebind the device
    # to its original driver.  Serialised as BDF=drv|BDF=drv in the
    # .info file.  Empty when no passthrough NICs are attached.
    passthrough_drivers: dict[str, str] = field(default_factory=dict)

    # Extra kernel command-line arguments from --kernel-args, appended
    # after ltvm's own on every boot.  Empty on older .info files.
    kernel_args: str = ""

    # Simulated NUMA nodes (--numa-nodes): the vCPUs and memory split
    # evenly across this many nodes, one socket each.  0 is none.
    numa_nodes: int = 0
    # Their distance table (--numa-dist), as numa_dist.format_matrix
    # writes it.  Empty is QEMU's default: 10 local, 20 remote.
    numa_dist: str = ""

    # Guest RAM is kept out of the host's page merging (--no-ksm): QEMU
    # gets mem-merge=off.  Older .info files load as False.
    no_ksm: bool = False
    # --page-reporting / --no-page-reporting: True or False as the VM
    # asked, None for the host's default ([memory] page_reporting in
    # /etc/ltvm.conf).  See page_reporting.py.
    page_reporting: bool | None = None
    # --guest-reclaim / --no-guest-reclaim, the same way ([memory]
    # guest_reclaim).  See guest_reclaim.py.
    guest_reclaim: bool | None = None
    # --init-on-free / --no-init-on-free, None for what guest reclaim
    # makes of it.
    init_on_free: bool | None = None
    # --kdump / --no-kdump: True or False as the VM asked, None for the
    # host's default ([crash] kdump in /etc/ltvm.conf).  See host_dump.py.
    kdump: bool | None = None

    # shmrdma (--shmrdma): "auto" for the daemon ltvm runs for this
    # user, or the vhost-user socket of one run by hand.  Guest RAM is
    # then a shared memfd that the daemon maps, and the guest gets an
    # RDMA device through which the daemon copies between guests.
    # Empty is none.
    shmrdma: str = ""
    # Whether the image file the VM was created on has the shmrdma
    # guest module.  None on older .info files: ask the image's meta.
    shmrdma_kmod: bool | None = None

    # Host NUMA node the VM is bound to (--host-node): its memory is
    # allocated there and its QEMU runs on that node's CPUs.  -1 is
    # none.
    host_node: int = -1

    # --pin / --no-pin: True or False as the VM asked, None for the
    # host's default ([host] pin in /etc/ltvm.conf).  See vcpu_pin.py.
    pin: bool | None = None
    # The host CPUs this VM's QEMU was pinned to at its last start, a
    # cpulist.  They are held only while that QEMU runs.
    pin_cpus: str = ""
    # --l3-bind / --no-l3-bind: True or False as the VM asked, None for
    # the host's default ([host] l3_bind in /etc/ltvm.conf).  See
    # l3_bind.py.
    l3_bind: bool | None = None
    # The L3 group's CPUs this VM's QEMU was bound to at its last start,
    # a cpulist.  Held only while that QEMU runs.
    l3_cpus: str = ""

    # P2PDMA memory (--p2pmem SIZE[:near=NIC]): an ivshmem device whose
    # BAR the guest's ltvm_p2pmem.ko publishes as P2P memory.  Empty is
    # none.  See p2pmem.py.
    p2pmem: str = ""

    # The shmrdmad sockets the VM's QEMU was last started against,
    # resolved: which daemon it is attached to, whoever asks.
    shm_sockets: list[str] = field(default_factory=list)
    # pid:start of the ltvm daemon those sockets reached at launch
    shm_daemon: str = ""

    # Failover pairs (--share-disks / --disks-from).  A VM with
    # share_disks opens its data disks so that one other QEMU can open
    # them too. A VM with disks_from attaches its primary's MDT/OST
    # disks in the same order, so both guests see the same /dev/vd*
    # names. Older .info files
    # load as neither.
    share_disks: bool = False
    disks_from: str = ""

    # Where the data disks live (--disk-dir), the QEMU cache mode of
    # the root overlay and the disks (--disk-cache) and how the data
    # disks were preallocated (--disk-prealloc).  Empty is the overlays
    # directory, ltvm's default cache (default_disk_cache(), read at
    # each start) and sparse files, which is what older .info files
    # load as.
    disk_dir: str = ""
    disk_cache: str = ""
    disk_prealloc: str = ""
    nvme_sizes: list[int] = field(default_factory=list)  # bytes, in drive order
    ost_pi: str = ""

    # QEMU's versioned machine type, set at create (qemu_run.machine_for).
    # Empty for a VM made before ltvm recorded it: it keeps the command
    # line it was made with, which its memory snapshots depend on.
    machine: str = ""

    # Link speed in Mbps eth0 advertises (--eth0-speed); None is
    # nic_spec.DEFAULT_SPEED, 0 none.  Extra NICs carry their own.
    eth0_speed: int | None = None
    # For a node of a cluster that spans hosts (`cluster create
    # --node-host`): the ssh destination of the host whose ltvm runs this
    # VM.  Its record here is a copy of that host's, kept under
    # SOCKETS/remote/ so nothing that manages local QEMU processes sees
    # it, and its IP is spelled IP~HOST, which ssh reaches through HOST.
    remote_host: str = ""

    # "" is the host's native accelerator (KVM, HVF); "whpx" is a
    # Windows QEMU started from WSL2 (whpx.py).
    backend: str = ""
    backend_state: whpx_state.State = field(default_factory=whpx_state.State)

    # Keep the serial port and VM generation ID across snapshot restores.
    cluster_fork: bool = False
    # It is about to start from a saved boot, not to boot; for admission,
    # and not in its record.
    resumes: bool = False
    fork_ram: str = ""
    fork_network: str = ""
    fork_hostname: str = ""
    fork_mb: int = 0
    ssh_port: int = 0
    # The host's port for the agent of guest_commands.py in a fork.
    command_port: int = 0

    # Commands use timewarp on it without an option (`ltvm vm timewarp`).
    # In the .info file only when on, as the lines above.
    timewarp: bool = False

    @property
    def ssh_host(self) -> str:
        return f"ltvm-fork/{self.name}" if self.fork_ram else self.ip

    @property
    def fork_key_path(self) -> Path:
        return SOCKETS / f"{self.name}.hostkey"

    @property
    def identity_path(self) -> Path:
        return SOCKETS / f"{self.name}.identity"

    @property
    def fork_lan(self) -> Path:
        """The socket of a fork's or fork template's network: its
        cluster's or, for a single VM with shared RAM, one of its own."""
        return Path(self.fork_network or SOCKETS / f".fn-{self.name}" / "s")

    @property
    def info_path(self) -> Path:
        if self.remote_host:
            return remote_dir() / f"{self.name}.info"
        return SOCKETS / f"{self.name}.info"

    @property
    def pid_path(self) -> Path:
        return SOCKETS / f"{self.name}.pid"

    @property
    def log_path(self) -> Path:
        return SOCKETS / f"{self.name}.log"

    @property
    def socket_path(self) -> Path:
        return SOCKETS / f"{self.name}.qmp"

    @property
    def _overlays(self) -> Path:
        if self.backend:
            return whpx_state.overlays_of(self)
        return OVERLAYS

    @property
    def overlay_path(self) -> Path:
        return self._overlays / f"{self.name}.qcow2"

    @property
    def disk_dir_path(self) -> Path:
        return Path(self.disk_dir) if self.disk_dir else self._overlays

    def disk_path(self, n: int) -> Path:
        return self.disk_dir_path / f"{self.name}-disk{n}.img"

    def disk_paths(self) -> list[Path]:
        """This VM's own data disks, vdb onwards."""
        return [
            self.disk_path(n)
            for n in range(
                1, self.mdt_disks + self.ost_disks + self.spare_disks + 1
            )
        ]

    def nvme_paths(self) -> list[Path]:
        return [
            self.disk_dir_path / f"{self.name}-nvme{n}.img"
            for n in range(len(self.nvme_sizes))
        ]

    @property
    def cache_mode(self) -> str:
        """The cache mode of the root overlay, NVMe disks and unshared
        data disks.  Shared data disks are always none (qemu_run)."""
        return self.disk_cache or default_disk_cache()

    @property
    def data_cache_mode(self) -> str:
        """The cache mode of the data disks: none when they are shared."""
        if self.share_disks or self.disks_from:
            return SHARED_DISK_CACHE
        return self.cache_mode

    @property
    def shared_ram(self) -> bool:
        """Guest RAM is a shared memfd: a shmrdma device or shmnet NIC."""
        return bool(self.shmrdma) or any(n.on_switch for n in self.nics)

    @property
    def unmerged_ram(self) -> bool:
        """Overcommit does not cover the guest's RAM: KSM cannot merge it,
        or it is a fork's, whose measured budget has no slack to share."""
        return self.shared_ram or self.no_ksm or bool(self.fork_ram)

    @property
    def first_extra_nic(self) -> int:
        return 2 if self.fork_network else 1

    def extra_nics(self) -> list[tuple[int, NicSpec, str, str]]:
        """Return ``(index, nic, tap_name, mac)`` tuples for extra NICs.

        The mgmt NIC (index 0, eth0, type 'tcp', stored in ``self.tap`` /
        ``self.mac``) is *not* included -- that one is wired by the
        existing single-NIC path.  Extra NICs start at index 1, the
        first entry of ``self.nics``, or at 2 in a cluster fork, whose
        eth1 is its private segment.

        TAP names use the ``-<idx>`` suffix (tap-<vm>-1, tap-<vm>-2, ...)
        so destroy/doctor can find them with a prefix match against the
        mgmt TAP name.
        """
        from .vm_net import extra_mac_for_name, extra_tap_for_name

        # A fork's devices keep the MACs its guest was saved with.
        mac_name = (
            Path(self.fork_ram).parent.name if self.fork_ram else self.name
        )
        return [
            (
                idx,
                nic,
                extra_tap_for_name(self.name, idx),
                extra_mac_for_name(mac_name, idx),
            )
            for idx, nic in enumerate(self.nics, start=self.first_extra_nic)
        ]

    def save(self) -> None:
        # Atomic write via tempfile + rename so a SIGKILL mid-save
        # cannot leave a half-written .info file (which would parse
        # back as a VM with empty IP/PID/etc).
        if self.owner_id is not None:
            from .vm_owner import validate_owner_id

            validate_owner_id(self.owner_id)
        text = (
            f"NAME={self.name}\n"
            f"IP={self.ip}\n"
            + (
                f"FORK_RAM={self.fork_ram}\nFORK_MB={self.fork_mb}\n"
                f"SSH_PORT={self.ssh_port}\n"
                f"COMMAND_PORT={self.command_port}\n"
                f"FORK_NETWORK={self.fork_network}\nFORK_HOSTNAME={self.fork_hostname}\n"
                if self.fork_ram
                else ""
            )
            + ("CLUSTER_FORK=1\n" if self.cluster_fork else "")
            + f"PID={self.pid}\n"
            f"TAP={self.tap}\n"
            f"MAC={self.mac}\n"
            f"VCPUS={self.vcpus}\n"
            f"MEM={self.mem}\n"
            f"MDT_DISKS={self.mdt_disks}\n"
            f"OST_DISKS={self.ost_disks}\n"
            + (f"SPARE_DISKS={self.spare_disks}\n" if self.spare_disks else "")
            + f"DISK_SIZE={self.disk_size}\n"
            f"ROOT_SIZE={self.root_size}\n"
            f"IMAGE={self.image}\n"
            f"KERNEL={self.kernel}\n"
            f"CREATED={self.created}\n"
            f"LAST_BOOT={self.last_boot}\n"
            f"LAST_DEPLOY={self.last_deploy}\n"
            f"BUILD_PATH={self.build_path}\n"
            f"SETUP_SOURCE={self.setup_source}\n"
            f"KVER={self.kver}\n"
            f"BASE_IMAGE={self.base_image}\n"
            f"IMAGE_ID={self.image_id}\n"
            f"KERNEL_ID={self.kernel_id}\n"
            f"OS_ID={self.os_id}\n"
            f"ARCH={self.arch}\n"
            f"DISABLE_NESTING={int(self.disable_nesting)}\n"
            f"NESTING={int(self.nesting)}\n"
            f"CREATOR={self.creator}\n"
            f"OWNER_ID={self.owner_id or ''}\n"
            f"CREATION_ID={self.creation_id}\n"
            f"VARIANT={self.variant}\n"
            # NICs are joined with '|' -- a spec like
            # 'passthrough:0000:00:02.0,node=1' holds both ':' and ',',
            # and '|' is in no NIC spec.
            f"NICS={'|'.join(str(n) for n in self.nics)}\n"
            # Per-extra-NIC IPs, same index order as NICS.  '|' stays
            # unambiguous because IPs don't contain it.
            f"NIC_IPS={'|'.join(self.nic_ips)}\n"
            # Per-extra-NIC IPv6 addresses, same index order.  '|'
            # again: an IPv6 address contains ':' but never '|'.
            f"NIC_IP6S={'|'.join(self.nic_ip6s)}\n"
            # BDF=driver pairs for passthrough NICs so destroy can
            # rebind.  Empty unless the VM has passthrough NICs.
            f"PASSTHROUGH_DRIVERS="
            f"{'|'.join(f'{bdf}={drv}' for bdf, drv in self.passthrough_drivers.items())}\n"
            f"KERNEL_ARGS={self.kernel_args}\n"
            f"NUMA_NODES={self.numa_nodes}\n"
            f"NUMA_DIST={self.numa_dist}\n"
            f"NO_KSM={int(self.no_ksm)}\n"
            f"PAGE_REPORTING={'' if self.page_reporting is None else int(self.page_reporting)}\n"
            f"GUEST_RECLAIM={'' if self.guest_reclaim is None else int(self.guest_reclaim)}\n"
            f"INIT_ON_FREE={'' if self.init_on_free is None else int(self.init_on_free)}\n"
            f"KDUMP={'' if self.kdump is None else int(self.kdump)}\n"
            f"SHMRDMA={self.shmrdma}\n"
            f"SHMRDMA_KMOD={'' if self.shmrdma_kmod is None else int(self.shmrdma_kmod)}\n"
            f"HOST_NODE={'' if self.host_node < 0 else self.host_node}\n"
            f"PIN={'' if self.pin is None else int(self.pin)}\n"
            f"PIN_CPUS={self.pin_cpus}\n"
            f"L3_BIND={'' if self.l3_bind is None else int(self.l3_bind)}\n"
            f"L3_CPUS={self.l3_cpus}\n"
            f"P2PMEM={self.p2pmem}\n"
            f"SHM_SOCKETS={'|'.join(self.shm_sockets)}\n"
            f"SHM_DAEMON={self.shm_daemon}\n"
            f"SHARE_DISKS={int(self.share_disks)}\n"
            f"DISKS_FROM={self.disks_from}\n"
            f"DISK_DIR={self.disk_dir}\n"
            f"DISK_CACHE={self.disk_cache}\n"
            f"DISK_PREALLOC={self.disk_prealloc}\n"
            f"NVME_SIZES={','.join(str(size) for size in self.nvme_sizes)}\n"
            f"OST_PI={self.ost_pi}\n"
            f"MACHINE={self.machine}\n"
            f"ETH0_SPEED={'' if self.eth0_speed is None else self.eth0_speed}\n"
            f"BACKEND={self.backend}\n"
            f"{whpx_state.dump(self.backend_state)}"
            + (f"REMOTE_HOST={self.remote_host}\n" if self.remote_host else "")
            + ("TIMEWARP=1\n" if self.timewarp else "")
            + (f"LUSTRE={json.dumps(self.lustre)}\n" if self.lustre else "")
        )
        if self.remote_host:
            self.info_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(self.info_path, text)

    @property
    def _lock_path(self) -> Path:
        return SOCKETS / f".{self.name}.info.lock"

    @contextmanager
    def _info_lock(self, *, noninteractive: bool = False) -> Iterator[None]:
        """Per-VM exclusive lock for read-modify-write of the .info file.

        Two processes can call e.g. update_pid() and update_deploy() concurrently
        on the same VM (cluster deploy + a manual `ltvm start`).  Without this
        lock, both read the same text, both rename, the second write wins and
        the first update is silently lost.

        `cluster create` locks the cluster's name with it, which has no
        .info, and an update can come after the VM's destroy.  Nobody
        would remove the file of either, so it goes with the lock.
        """
        try:
            SOCKETS.mkdir(parents=True, exist_ok=True)
        except PermissionError:
            pass  # lock_file escalates to create the file if it must
        with lock_file(self._lock_path, noninteractive=noninteractive):
            try:
                yield
            finally:
                if not has_record(self.name):
                    remove_held(self._lock_path)

    def _update_fields(
        self, fields: dict, *, noninteractive: bool = False
    ) -> None:
        """Update multiple fields in the info file atomically (single write).

        Held under a per-VM flock so concurrent updaters can't lose writes.
        Raises VMNotFound if the .info file is gone (e.g. concurrent
        destroy or partially rolled-back create) -- the previous silent
        no-op left in-memory VMInfo state diverged from disk with no
        signal to the caller.

        ``noninteractive``: the lock and the write may use ``sudo -n``
        but never prompt; a write that would need a password raises
        PermissionError instead.
        """
        with self._info_lock(noninteractive=noninteractive):
            if not self.info_path.exists():
                raise VMNotFound(self.name)
            text = self.info_path.read_text()
            for key, value in fields.items():
                pattern = rf"^{key}=.*$"
                replacement = f"{key}={value}"
                if re.search(pattern, text, flags=re.MULTILINE):
                    text = re.sub(
                        pattern,
                        lambda _m: replacement,
                        text,
                        flags=re.MULTILINE,
                    )
                else:
                    text = text.rstrip("\n") + f"\n{replacement}\n"
            _atomic_write(self.info_path, text, noninteractive=noninteractive)

    def _update_field(self, key: str, value: str | int) -> None:
        """Update a single field in the info file (add if missing)."""
        self._update_fields({key: value})

    def update_pid(self, pid: int) -> None:
        self.pid = pid
        self._update_field("PID", pid)

    def update_timewarp(self, on: bool) -> None:
        self.timewarp = on
        self._update_field("TIMEWARP", int(on))

    def update_pin_cpus(self, cpus: str) -> None:
        self.pin_cpus = cpus
        self._update_field("PIN_CPUS", cpus)

    def update_l3_cpus(self, cpus: str) -> None:
        self.l3_cpus = cpus
        self._update_field("L3_CPUS", cpus)

    def update_last_boot(self, epoch: int) -> None:
        self.last_boot = epoch
        self._update_field("LAST_BOOT", epoch)

    def update_deploy(
        self,
        epoch: int,
        build_path: str,
        kver: str,
        setup_source: str = "",
        lustre: dict[str, Any] | None = None,
    ) -> None:
        """Record a deploy, and the settings (*lustre*) that it left on a
        single VM.  Never prompts for a password.

        deploy-lustre and cluster deploy are unprivileged commands, and
        this bookkeeping is the only reason they write into SOCKETS at
        all.  SOCKETS is root-owned on a standard install, so the write
        can only land through sudo: do that when sudo needs no password
        (cached timestamp, NOPASSWD) and raise PermissionError
        otherwise, for the caller to warn about and go on.  Prompting
        here stalled every unattended deploy driven by an agent.
        """
        self.last_deploy = epoch
        self.build_path = build_path
        self.setup_source = setup_source
        self.kver = kver
        fields = {
            "LAST_DEPLOY": epoch,
            "BUILD_PATH": build_path,
            "KVER": kver,
            "SETUP_SOURCE": setup_source,
        }
        self.update_lustre(lustre or {}, fields)

    def update_lustre(
        self, settings: dict[str, Any], fields: dict[str, Any] | None = None
    ) -> None:
        """Record what the last deploy set, {} for unknown, and *fields*
        with it.  Never prompts for a password."""
        had = self.lustre
        self.lustre = settings and {"deploy": self.last_deploy, **settings}
        line = json.dumps(self.lustre) if self.lustre else ""
        fields = {**(fields or {}), **({"LUSTRE": line} if had or line else {})}
        if fields:
            self._update_fields(fields, noninteractive=True)

    @staticmethod
    def load(name: str, *, sockets: Path | None = None) -> VMInfo:
        path = (sockets or SOCKETS) / f"{name}.info"
        if not path.exists():
            path = remote_dir() / f"{name}.info"
        if not path.exists():
            raise VMNotFound(name)
        try:
            return VMInfo._parse(name, path.read_text())
        except ValueError as e:
            raise RecordError(
                f"{e} (in the record of VM '{name}', {path}: it is "
                f"damaged, or a newer ltvm wrote it)"
            ) from e

    @staticmethod
    def _parse(name: str, text: str) -> VMInfo:
        vals = {}
        for line in text.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                vals[k] = v

        def _int(key: str, default: int) -> int:
            return int(vals.get(key, default))

        # Parse the pipe-delimited NIC list.  A missing NICS= line (old
        # .info files predating the multi-NIC feature) parses as the
        # empty list, keeping single-NIC VMs behaving exactly as before.
        # An empty NICS= line (no extra NICs requested at create time)
        # also parses as the empty list -- "".split("|") returns [""]
        # which we must filter out.
        nics_raw = vals.get("NICS", "")
        nics_list = [load_stored(s) for s in nics_raw.split("|") if s]

        nic_ips_raw = vals.get("NIC_IPS", "")
        nic_ips_list = [s for s in nic_ips_raw.split("|") if s]

        # Missing on .info files written before extras carried IPv6.
        nic_ip6s_raw = vals.get("NIC_IP6S", "")
        nic_ip6s_list = [s for s in nic_ip6s_raw.split("|") if s]

        # PASSTHROUGH_DRIVERS is BDF=drv|BDF=drv|... (empty when no
        # passthrough NICs).  Missing on older .info files.
        pt_raw = vals.get("PASSTHROUGH_DRIVERS", "")
        pt_drivers: dict[str, str] = {}
        for entry in pt_raw.split("|"):
            if "=" in entry:
                bdf, drv = entry.split("=", 1)
                pt_drivers[bdf] = drv

        return VMInfo(
            name=vals.get("NAME", name),
            ip=vals.get("IP", ""),
            cluster_fork=vals.get("CLUSTER_FORK") == "1",
            fork_ram=vals.get("FORK_RAM", ""),
            fork_network=vals.get("FORK_NETWORK", ""),
            fork_hostname=vals.get("FORK_HOSTNAME", ""),
            fork_mb=_int("FORK_MB", 0),
            ssh_port=_int("SSH_PORT", 0),
            command_port=_int("COMMAND_PORT", 0),
            pid=_int("PID", 0),
            tap=vals.get("TAP", ""),
            mac=vals.get("MAC", ""),
            vcpus=_int("VCPUS", 2),
            mem=_int("MEM", 2048),
            mdt_disks=_int("MDT_DISKS", 0),
            ost_disks=_int("OST_DISKS", 0),
            spare_disks=_int("SPARE_DISKS", 0),
            disk_size=_int("DISK_SIZE", DISK_SIZE_BYTES),
            root_size=_int("ROOT_SIZE", ROOT_SIZE_BYTES),
            image=vals.get("IMAGE", ""),
            kernel=vals.get("KERNEL", ""),
            created=_int("CREATED", 0),
            last_boot=_int("LAST_BOOT", 0),
            last_deploy=_int("LAST_DEPLOY", 0),
            build_path=vals.get("BUILD_PATH", ""),
            setup_source=vals.get("SETUP_SOURCE", ""),
            lustre=_lustre_record(vals.get("LUSTRE", "")),
            kver=vals.get("KVER", ""),
            base_image=vals.get("BASE_IMAGE", ""),
            image_id=vals.get("IMAGE_ID", ""),
            kernel_id=vals.get("KERNEL_ID", ""),
            os_id=vals.get("OS_ID", ""),
            arch=vals.get("ARCH", "x86_64"),
            disable_nesting=vals.get("DISABLE_NESTING") == "1",
            nesting=vals.get("NESTING") == "1",
            creator=vals.get("CREATOR", ""),
            owner_id=vals.get("OWNER_ID") or None,
            creation_id=vals.get("CREATION_ID", ""),
            variant=vals.get("VARIANT", "base"),
            nics=nics_list,
            nic_ips=nic_ips_list,
            nic_ip6s=nic_ip6s_list,
            passthrough_drivers=pt_drivers,
            kernel_args=vals.get("KERNEL_ARGS", ""),
            numa_nodes=int(vals.get("NUMA_NODES") or 0),
            numa_dist=vals.get("NUMA_DIST", ""),
            no_ksm=vals.get("NO_KSM") == "1",
            page_reporting=(
                vals["PAGE_REPORTING"] == "1"
                if vals.get("PAGE_REPORTING")
                else None
            ),
            guest_reclaim=(
                vals["GUEST_RECLAIM"] == "1"
                if vals.get("GUEST_RECLAIM")
                else None
            ),
            init_on_free=(
                vals["INIT_ON_FREE"] == "1"
                if vals.get("INIT_ON_FREE")
                else None
            ),
            kdump=vals["KDUMP"] == "1" if vals.get("KDUMP") else None,
            shmrdma=vals.get("SHMRDMA", ""),
            shmrdma_kmod=(
                vals["SHMRDMA_KMOD"] == "1"
                if vals.get("SHMRDMA_KMOD")
                else None
            ),
            host_node=int(vals.get("HOST_NODE") or -1),
            pin=vals["PIN"] == "1" if vals.get("PIN") else None,
            pin_cpus=vals.get("PIN_CPUS", ""),
            l3_bind=vals["L3_BIND"] == "1" if vals.get("L3_BIND") else None,
            l3_cpus=vals.get("L3_CPUS", ""),
            p2pmem=vals.get("P2PMEM", ""),
            shm_sockets=[
                s for s in vals.get("SHM_SOCKETS", "").split("|") if s
            ],
            shm_daemon=vals.get("SHM_DAEMON", ""),
            share_disks=vals.get("SHARE_DISKS", "0") == "1",
            disks_from=vals.get("DISKS_FROM", ""),
            disk_dir=vals.get("DISK_DIR", ""),
            disk_cache=vals.get("DISK_CACHE", ""),
            disk_prealloc=vals.get("DISK_PREALLOC", ""),
            nvme_sizes=[
                int(size)
                for size in vals.get("NVME_SIZES", "").split(",")
                if size
            ],
            ost_pi=vals.get("OST_PI", ""),
            machine=vals.get("MACHINE", ""),
            eth0_speed=_load_speed(vals.get("ETH0_SPEED", "")),
            remote_host=vals.get("REMOTE_HOST", ""),
            backend=vals.get("BACKEND", ""),
            backend_state=whpx_state.load(vals),
            timewarp=vals.get("TIMEWARP") == "1",
        )

    @staticmethod
    def all_names() -> list[str]:
        """This host's VMs."""
        return [f.stem for f in sorted(SOCKETS.glob("*.info"))]

    @staticmethod
    def remote_names() -> list[str]:
        """The cluster nodes on other hosts that this host drives."""
        return [f.stem for f in sorted(remote_dir().glob("*.info"))]


def _load_speed(raw: str) -> int | None:
    """ETH0_SPEED as saved: empty is the default."""
    try:
        return parse_speed(raw) if raw else None
    except NicSpecError:
        log.warning("ignoring unreadable ETH0_SPEED=%s", raw)
        return None


class CommandError(RuntimeError):
    """A command's error and exit code, which run_handler reports.

    *json_line*: the stream, "stdout" or "stderr", on which --json prints
    it as one line, for the commands that always did.  *hint*: what to do
    about it, which --json gives apart.
    """

    def __init__(
        self,
        msg: str,
        code: int = EXIT_ERROR,
        json_line: str = "",
        hint: str = "",
    ) -> None:
        super().__init__(msg)
        self.exit_code = code
        self.json_line = json_line
        self.hint = hint


class RecordError(RuntimeError, ValueError):
    """A VM's or a cluster's record that does not load: damaged, or
    written by an ltvm that knows more than this one."""


class VMNotFound(Exception):
    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"VM '{name}' not found")


class ClusterNotFound(Exception):
    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"cluster '{name}' not found")


# ── Cluster data ─────────────────────────────────────────


# Where a cluster's MDTs go across its MDS hosts.  round-robin is
# Autotest's: with 2 hosts and 4 MDTs, mds1 and mds3 on the first host,
# mds2 and mds4 on the second.  consecutive fills each host in turn.
MDT_PLACEMENTS = ("round-robin", "consecutive")


def mdt_layout(mds: list[Any], placement: str) -> list[tuple[Any, int]]:
    """Each MDT in index order (mds1 first) as (MDS node, which of that
    node's MDT disks).

    Round-robin deals one MDT to each host that has a disk left, in node
    order, then starts again, so hosts with fewer disks drop out and the
    rest carry on.  Any placement but "consecutive" is round-robin.
    """
    if placement == "consecutive":
        return [(n, d) for n in mds for d in range(n.mdt_disks)]
    out = []
    for d in range(max((n.mdt_disks for n in mds), default=0)):
        out += [(n, d) for n in mds if d < n.mdt_disks]
    return out


@dataclass
class ClusterNode:
    name: str
    roles: list[str]
    mdt_disks: int = 0
    ost_disks: int = 0
    ip: str = ""
    # For a failover partner (`cluster create --failover`): the node
    # whose disks this one attaches and whose targets it can mount.
    failover_for: str = ""
    # In a cluster that spans hosts (`--node-host`): the ssh destination
    # of the host this node runs on ("" for this host), and its address
    # on the network the nodes share across hosts, which the nodes'
    # /etc/hosts names it by.
    host: str = ""
    addr: str = ""
    # In a cluster that mixes fabrics, where addr is on the hosts'
    # Ethernet: the node's address on InfiniBand, when it has a VF.
    ib_addr: str = ""
    # `cluster create --mgt-disk`: the MGS shares its host with an MDS,
    # and the MGT is a disk of its own after that host's MDTs.
    mgt_disk: bool = False

    @property
    def is_server(self) -> bool:
        """True for a node that mounts targets: a server role, or a
        failover partner that takes them over."""
        return (
            self.is_mgs or self.is_mds or self.is_oss or bool(self.failover_for)
        )

    @property
    def is_mgs(self) -> bool:
        return "mgs" in self.roles

    @property
    def own_mgt(self) -> bool:
        """True for an MGS whose MGT is a disk of its own, not MDT0."""
        return self.is_mgs and (self.mgt_disk or not self.is_mds)

    @property
    def mdt_slots(self) -> int:
        """Disks passed to create --mdt-disks, including a separate MGT."""
        return self.mdt_disks + int(self.own_mgt)

    def create_spec(self) -> str:
        """Node argument for cluster create. A separate MGT on an MDS
        also needs --mgt-disk."""
        fields = ["+".join(self.roles), self.name]
        if self.is_mds:
            fields.append(str(self.mdt_disks))
        if self.is_oss:
            fields.append(str(self.ost_disks))
        return ":".join(fields)

    @property
    def is_mds(self) -> bool:
        return "mds" in self.roles

    @property
    def is_oss(self) -> bool:
        return "oss" in self.roles

    @property
    def is_client(self) -> bool:
        return "client" in self.roles


# What a deploy sets and a record keeps, by ClusterInfo's fields.
SETTINGS = (
    "ip_family",
    "ost_count",
    "fstype",
    "fstypes",
    "mdt_placement",
    "ram",
)


def _settings(data: dict[str, Any]) -> dict[str, Any]:
    """SETTINGS in *data*, a record's, with the defaults of what it has not."""
    return {
        "ip_family": str(data.get("ip_family") or ""),
        "ost_count": int(data.get("ost_count") or 0),
        "fstype": str(data.get("fstype") or ""),
        "fstypes": dict(data.get("fstypes") or {}),
        "mdt_placement": str(data.get("mdt_placement") or ""),
        "ram": bool(data.get("ram")),
    }


def _lustre_record(text: str) -> dict[str, Any]:
    """The LUSTRE line of a VM's record, {} for one that is no use: the
    guest is read then, as for a record without the line."""
    try:
        data = json.loads(text)
        _settings(data)
    except (ValueError, TypeError, AttributeError):
        return {}
    return dict(data)


@dataclass
class ClusterInfo:
    name: str
    nodes: list[dict]
    # Copied to every member VM at create time.  None accepts cluster state
    # written before owner metadata existed.
    owner_id: str | None = None
    # The address family ("ipv4" / "ipv6") of the NIDs the last
    # `cluster deploy` wrote, so a bare redeploy keeps it.  "" for a
    # cluster never deployed with --ip-family.
    ip_family: str = ""
    # The --ost-count the last `cluster deploy` was given, kept the same
    # way; 0 for one OST per OSS disk.
    ost_count: int = 0
    # The backend the last `cluster deploy` ran it on; "" before that
    # was recorded.
    fstype: str = ""
    # The backend of the MDTs, OSTs or MGT ("mdt", "ost", "mgt") that it
    # ran on another one, by --mdt-fstype and the like.
    fstypes: dict[str, str] = field(default_factory=dict)
    # How the last `cluster deploy` placed MDTs on the MDS hosts: ""
    # for round-robin (Autotest's), "consecutive" for each host's MDTs
    # in a run.
    mdt_placement: str = ""
    # The ost_count is that of --ram-osts, which the next deploy undoes.
    ram: bool = False

    # Whether this is load_nodes()'s record of one VM, and how a command
    # on it starts, for messages.  Not fields: the file has neither.
    single: ClassVar[bool] = False
    command: ClassVar[str] = "ltvm cluster"

    @property
    def path(self) -> Path:
        return SOCKETS / f"{self.name}.cluster"

    def settings(self) -> dict[str, Any]:
        """SETTINGS, without those at their default."""
        return {k: v for k in SETTINGS if (v := getattr(self, k))}

    def set(self, settings: dict[str, Any]) -> None:
        """Have these SETTINGS, and the defaults of the rest."""
        vars(self).update(_settings(settings))

    def record(self) -> dict[str, Any]:
        """What the .cluster file holds, and ClusterInfo() takes."""
        return {
            "name": self.name,
            "nodes": self.nodes,
            "owner_id": self.owner_id,
            **self.settings(),
        }

    def save(self, *, noninteractive: bool = False) -> None:
        # Atomic write via tempfile + rename so a SIGKILL or disk-full
        # mid-write cannot leave a half-written .cluster file (which
        # would fail JSON parse on the next load).
        if self.owner_id is not None:
            from .vm_owner import validate_owner_id

            validate_owner_id(self.owner_id)
        text = json.dumps(self.record(), indent=2) + "\n"
        _atomic_write(self.path, text, noninteractive=noninteractive)

    @staticmethod
    def load(name: str) -> ClusterInfo:
        path = SOCKETS / f"{name}.cluster"
        if not path.exists():
            raise ClusterNotFound(name)
        try:
            data = json.loads(path.read_text())
            if not isinstance(data, dict) or "nodes" not in data:
                raise ValueError("missing 'nodes'")
            if not isinstance(data["nodes"], list):
                raise ValueError("'nodes' is not a list")
            return ClusterInfo(
                name=data.get("name", name),
                nodes=data["nodes"],
                owner_id=data.get("owner_id"),
                **_settings(data),
            )
        except (ValueError, TypeError, OSError) as e:
            # A truncated, hand-edited or newer file: an error that says
            # what to do, not a traceback from deep inside a listing.
            raise RecordError(
                f"corrupt cluster state at {path}: {e}\n"
                f"  remove the file and recreate the cluster with "
                f"`ltvm cluster create`"
            ) from e

    @staticmethod
    def all_names() -> list[str]:
        return [f.stem for f in sorted(SOCKETS.glob("*.cluster"))]

    def orphaned(self) -> bool:
        """True when every member VM is gone, so the record means nothing.

        `cluster create` saves the record only after every node exists,
        so a create in progress is never orphaned.
        """
        return bool(self.nodes) and len(self.missing()) == len(self.nodes)

    def missing(self) -> list[str]:
        """The nodes whose VMs are gone, those on other hosts included."""
        return [n.name for n in self.get_nodes() if not has_record(n.name)]

    def get_nodes(self) -> list[ClusterNode]:
        """Parse the stored node dicts into ClusterNode objects.

        Unknown keys are dropped rather than raising TypeError: a
        .cluster file written by a *newer* ltvm that added a node
        field would otherwise make every older ltvm's `cluster list`
        traceback -- and cmd_cluster_list calls this outside its
        try/except, so one such file aborts the whole listing.
        """
        known = {f.name for f in dataclasses.fields(ClusterNode)}
        out: list[ClusterNode] = []
        for n in self.nodes:
            if not isinstance(n, dict):
                raise RecordError(
                    f"corrupt cluster state for {self.name!r}: "
                    f"node entry is {type(n).__name__}, expected object"
                )
            extra = sorted(set(n) - known)
            if extra:
                log.warning(
                    "cluster %s: ignoring unknown node field(s) %s "
                    "(written by a newer ltvm?)",
                    self.name,
                    ", ".join(extra),
                )
            try:
                node = ClusterNode(**{k: v for k, v in n.items() if k in known})
                for key, kind in (
                    ("name", str),
                    ("roles", list),
                    ("mdt_disks", int),
                    ("ost_disks", int),
                ):
                    if not isinstance(value := getattr(node, key), kind):
                        raise TypeError(f"a node's {key!r} is {value!r}")
                out.append(node)
            except TypeError as e:
                raise RecordError(
                    f"corrupt cluster state for {self.name!r}: {e}"
                ) from e
        return out

    def mgs_node(self) -> ClusterNode:
        for n in self.get_nodes():
            if n.is_mgs:
                return n
        raise RuntimeError(f"cluster {self.name!r} has no MGS node")

    def mds_nodes(self) -> list[ClusterNode]:
        return [n for n in self.get_nodes() if n.is_mds]

    def mdt_hosts(self) -> list[tuple[ClusterNode, int]]:
        """Each MDT in index order, placed as ``mdt_placement`` says."""
        return mdt_layout(self.mds_nodes(), self.mdt_placement)

    def oss_nodes(self) -> list[ClusterNode]:
        return [n for n in self.get_nodes() if n.is_oss]

    def client_nodes(self) -> list[ClusterNode]:
        return [n for n in self.get_nodes() if n.is_client]

    def node(self, name: str) -> ClusterNode:
        for n in self.get_nodes():
            if n.name == name:
                return n
        raise RuntimeError(f"cluster {self.name!r} has no node {name!r}")

    def failover_partners(self) -> dict[str, str]:
        """Map each node that has a failover partner to that partner."""
        return {
            n.failover_for: n.name for n in self.get_nodes() if n.failover_for
        }

    def local_node(self) -> ClusterNode:
        """The node the cluster block in cfg/local.sh treats as local:
        the first client, else the MGS node.  Whole-cluster test runs
        (llmount.sh, auster) start there."""
        clients = self.client_nodes()
        return clients[0] if clients else self.mgs_node()


class _OneNode(ClusterInfo):
    """load_nodes()'s record of a single VM."""

    single = True
    command = "ltvm"

    def save(self, *, noninteractive: bool = True) -> None:
        """Save the settings, the rest being the VM's own."""
        VMInfo.load(self.name).update_lustre(self.settings())


def one_node(vm: VMInfo) -> ClusterInfo:
    """*vm* as a cluster of one node that holds every role, with the
    settings of its last deploy if its record has them."""
    node = {
        "name": vm.name,
        "roles": ["mgs", "mds", "oss", "client"],
        "mdt_disks": vm.mdt_disks,
        "ost_disks": vm.ost_disks,
        "ip": vm.ip,
    }
    known = vm.lustre if vm.lustre.get("deploy") == vm.last_deploy else {}
    return _OneNode(vm.name, [node], vm.owner_id, **_settings(known))


def clusters_of_vms() -> dict[str, str]:
    """Every VM that is a node of a cluster, with the cluster's name.  A
    cluster whose record cannot be read is left out."""
    out: dict[str, str] = {}
    for name in ClusterInfo.all_names():
        with contextlib.suppress(
            ClusterNotFound, RuntimeError, ValueError, OSError
        ):
            nodes = ClusterInfo.load(name).get_nodes()
            out.update((node.name, name) for node in nodes)
    return out


def nodes_of(names: Iterable[str]) -> list[str]:
    """*names* with the nodes of a cluster in place of its name, unless a
    VM has the name too.  One that nothing has stays, for the command to
    refuse."""
    out: dict[str, None] = {}
    for name in names:
        found = [name]
        with contextlib.suppress(
            VMNotFound, ClusterNotFound, RuntimeError, ValueError, OSError
        ):
            c = load_nodes(name, "vm", "cluster")
            found = [n.name for n in c.get_nodes()]
        out.update(dict.fromkeys(found))
    return list(out)


def warn_of_namesake(name: str, nodes: Iterable[str] | None = None) -> None:
    """Say so if a new VM *name* is not in the cluster that has the name
    too, or a new cluster of *nodes* does not have the VM."""
    if nodes is None:
        both = ClusterInfo(name, []).path.exists()
        both = both and clusters_of_vms().get(name) != name
    else:
        both = has_record(name) and name not in nodes
    if both:
        print(
            f"warning: {name} is now the name of a VM and of a cluster that "
            f"it is not in: `ltvm cluster` commands take it as the cluster, "
            f"and the others as the VM",
            file=sys.stderr,
        )


def load_nodes(name: str, *kinds: str) -> ClusterInfo:
    """The record of *name*, a cluster or a single VM.

    Code that works on a cluster's nodes then does the same for a VM: to
    it, a VM is a cluster of one node that holds every role.  That record
    is made from the VM's own (one_node), which keeps the settings of its
    last deploy in one line.

    The line goes with the last deploy or has no say.  A VM made before
    there was one, deployed by an ltvm that does not know it, or whose
    root disk went back to a snapshot has no settings here, and its
    cfg/local.sh says (local_sh.take_over).

    *kinds* ("vm", "cluster") are what it may be, in the order to look: a
    cluster first unless they say.  Raises ClusterNotFound if it may only
    be a cluster, else VMNotFound.
    """
    first, *others = kinds or ("cluster", "vm")
    try:
        if first == "cluster":
            return ClusterInfo.load(name)
        vm = VMInfo.load(name)
    except ClusterNotFound:
        if not others:
            raise
        return load_nodes(name, *others)
    except VMNotFound:
        for other in others:
            with contextlib.suppress(ClusterNotFound):
                return load_nodes(name, other)
        raise
    return one_node(vm)
