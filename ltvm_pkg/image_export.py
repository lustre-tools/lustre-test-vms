"""Export a built ltvm base.ext4 into a self-contained bootable disk.

The normal ltvm boot path uses QEMU microvm mode and passes the
kernel separately via `-kernel`.  That's perfect for our own use,
but leaves the rootfs dependent on ltvm (no bootloader, no kernel
inside the image).

`ltvm target export` packages the rootfs + matching kernel + GRUB2
into a single bootable disk image (qcow2 by default) that any plain
QEMU or libvirt can boot with just `-drive file=...`.  The disk is GPT
and carries GRUB for both BIOS and UEFI firmware: GCE's H4D offers
legacy BIOS only as a fallback, and that BIOS cannot read its NVMe boot
disk.

`--format gce` wraps that same disk as a Google Compute Engine
custom image (`disk.raw` in an oldgnu-format tar.gz) and applies the
guest tweaks GCE needs -- DHCP networking in place of ltvm's
cmdline-assigned addresses, and a UUID-based fstab.  Upload the
result to a GCS bucket and `gcloud compute images create ... --source-uri`.

Every format grows its root partition and filesystem at boot to fill
the disk it is given, so a small image serves any boot disk size.

Uses losetup + mount, so every external command is invoked through
``sudo_run`` from ``ltvm_pkg.priv``.  The CLI wrapper primes sudo
upfront so the user gets a single password prompt.  Tooling: parted,
mkfs.ext4, mkfs.vfat, grub2-install and grub2-mkimage (grub-* on
Debian), GRUB's x86_64-efi modules, qemu-img.
"""

from __future__ import annotations

import logging
import platform
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

from ltvm_pkg.artifact_lock import picking, uses_artifacts
from ltvm_pkg.image_store import current_image
from ltvm_pkg.priv import sudo_run
from ltvm_pkg.vm_state import QEMU_IMG

if TYPE_CHECKING:
    from .target_config import TargetConfig

log = logging.getLogger(__name__)

# Headroom above the source rootfs, covering /boot additions (kernel,
# initramfs, grub modules/core.img) plus a little slack.
_HEADROOM_MB = 512
# GPT, in MiB: GRUB's BIOS core.img in its own partition, then the EFI
# system partition, then root.  Root goes last so ltvm-growroot can
# extend it to the end of whatever disk the image lands on.
_BIOS_BOOT_MIB = (1, 2)
_ESP_MIB = (2, 130)
_ROOT_START_MIB = _ESP_MIB[1]

# Where Debian's grub-efi-amd64-bin and RHEL's grub2-efi-x64-modules
# both put GRUB's UEFI modules.
GRUB_EFI_DIR = Path("/usr/lib/grub/x86_64-efi")
# And where grub-pc-bin and grub2-pc-modules put its BIOS modules.
# EL's grub2-tools has grub2-install without them.
GRUB_PC_DIR = Path("/usr/lib/grub/i386-pc")


def grub_module_dirs() -> list[tuple[str, Path, str, str]]:
    """The GRUB modules export needs: (kind, dir, apt pkg, dnf pkg)."""
    return [
        ("BIOS", GRUB_PC_DIR, "grub-pc-bin", "grub2-pc-modules"),
        ("UEFI", GRUB_EFI_DIR, "grub-efi-amd64-bin", "grub2-efi-x64-modules"),
    ]


def x86_grub_packaged() -> bool:
    """Can this host's package manager install GRUB's x86 modules?

    The exported disk boots through GRUB's i386-pc and x86_64-efi
    modules.  Debian and Ubuntu build grub-pc-bin and
    grub-efi-amd64-bin only for x86 hosts.  EL ships its x86_64-efi
    modules to every arch, but grub2-pc-modules only to x86.  So export
    cannot run on any other host.
    """
    return platform.machine() in ("x86_64", "amd64")


X86_GRUB_NOTE = (
    "`ltvm target export` needs an x86_64 host: EL, Debian and Ubuntu "
    "package GRUB's i386-pc modules only for x86"
)

# Formats `export_image` knows how to write.  "gce" is "raw", rounded
# up to a whole GiB and tarred the way Google's image import wants.
_FORMATS = ("qcow2", "raw", "gce")

# GCE requires the image tarball to hold exactly one file, named
# `disk.raw`, and requires its size to be a whole number of GiB.
_GCE_DISK_NAME = "disk.raw"
_MB_PER_GIB = 1024


def _run(
    cmd: list[str], quiet: bool = False
) -> subprocess.CompletedProcess[str]:
    """Run *cmd* under sudo (no-op prefix if already root).

    Export touches /dev/loopN, mounts and root-owned fs contents, so
    every external command goes through sudo regardless of euid.
    """
    log.info("Running: %s", " ".join(str(c) for c in cmd))
    return sudo_run(cmd, check=True, quiet=quiet)


def _ensure_dir(path: Path) -> None:
    """``mkdir -p`` *path*, falling back to sudo only when the user
    can't create it directly (e.g. inside a root-owned mount)."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        return
    except PermissionError:
        pass
    sudo_run(["mkdir", "-p", str(path)], quiet=True)


def _sudo_write_text(path: Path, text: str, mode: int = 0o644) -> None:
    """Write *text* to *path*, falling back to sudo only when the
    user can't write directly (e.g. inside a root-owned mount)."""
    try:
        path.write_text(text)
        path.chmod(mode)
        return
    except PermissionError:
        pass
    log.info("Writing (sudo): %s", path)
    subprocess.run(
        ["sudo", "tee", str(path)],
        input=text,
        text=True,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    subprocess.run(["sudo", "chmod", f"{mode:o}", str(path)], check=True)


def _which_or_die(
    names: list[str], pkgs: str = "grub2-pc / grub-pc-bin"
) -> str:
    """Return the first binary found on PATH, else raise."""
    for n in names:
        if shutil.which(n) is not None:
            return n
    raise RuntimeError(
        f"None of {names} found on PATH -- install one ({pkgs}) and retry"
    )


def _check_gnu_tar() -> None:
    """Fail fast unless PATH's tar is GNU tar.

    The GCE tarball must be in GNU (oldgnu) format with sparse
    members; bsdtar -- the default `tar` on macOS and on some
    minimal images -- can write neither, and would silently produce
    a tarball Google's image import rejects.
    """
    if shutil.which("tar") is None:
        raise RuntimeError("tar not found on PATH -- needed for --format gce")
    r = subprocess.run(
        ["tar", "--version"], capture_output=True, text=True, check=False
    )
    if "GNU tar" not in (r.stdout or ""):
        found = (r.stdout or "").splitlines()
        raise RuntimeError(
            "GNU tar is required for --format gce (the GCE image tarball "
            "must be oldgnu format) -- found "
            f"{found[0] if found else 'an unrecognised tar'}"
        )


def _check_host_tools(image_format: str = "qcow2") -> dict[str, str]:
    """Verify every tool the export needs is installed.

    Only qcow2 export needs the installed qemu-img.
    """
    needed = [
        "parted",
        "mkfs.ext4",
        "mkfs.vfat",
        "losetup",
        "mount",
        "umount",
        "e2fsck",
        "blkid",
    ]
    missing = [t for t in needed if shutil.which(t) is None]
    if image_format == "qcow2" and shutil.which(QEMU_IMG) is None:
        missing.append("qemu-img")
    if missing:
        raise RuntimeError(
            f"missing host tool(s): {', '.join(missing)} -- "
            f"install parted, e2fsprogs, dosfstools, util-linux and run ltvm install"
        )
    if image_format == "gce":
        _check_gnu_tar()
    if not x86_grub_packaged():
        raise RuntimeError(X86_GRUB_NOTE)
    # grub2-* on RHEL/Rocky, grub-* on Debian/Ubuntu.
    grub = _which_or_die(["grub2-install", "grub-install"])
    mkimage = _which_or_die(
        ["grub2-mkimage", "grub-mkimage"], "grub2-tools / grub-common"
    )
    for kind, d, apt, dnf in grub_module_dirs():
        if not d.is_dir():
            raise RuntimeError(
                f"no GRUB {kind} modules at {d} -- install "
                f"{dnf} (RHEL) or {apt} (Debian/Ubuntu)"
            )
    return {"grub_install": grub, "grub_mkimage": mkimage}


def _image_size_mb(rootfs: Path, kernel_dir: Path) -> int:
    rootfs_mb = rootfs.stat().st_size // (1024 * 1024)
    kernel_mb = 0
    for f in ("vmlinuz", "vmlinux"):
        p = kernel_dir / f
        if p.exists():
            kernel_mb += p.stat().st_size // (1024 * 1024)
    return rootfs_mb + kernel_mb + _HEADROOM_MB + _ROOT_START_MIB


def _losetup_attach(image: Path) -> str:
    """losetup --partscan and return the /dev/loopN device."""
    r = sudo_run(
        ["losetup", "--show", "-f", "-P", str(image)],
        check=True,
        quiet=True,
    )
    return r.stdout.strip()


def _fsck_partition(part: str) -> None:
    """Check the just-written rootfs, and act on the answer.

    Called while the loop device is still attached, and asserts that:
    this used to run *after* ``losetup -d``, where ``part``
    ("<loop>p1") no longer exists, so e2fsck exited "No such file or
    directory" into ``check=False, quiet=True`` and every
    ``ltvm target export`` shipped with its final consistency check
    silently skipped -- a filesystem damaged by the ``cp -a`` +
    ``grub2-install`` pass converted and published as good.

    e2fsck exit codes: 0 clean, 1|2 errors corrected, >=4 not
    corrected or an operational failure.  Corrections are worth saying
    out loud; anything above them means the disk about to be published
    is not sound.
    """
    if not Path(part).exists():
        raise RuntimeError(
            f"cannot fsck {part}: no such device.  The partition must "
            f"still be attached when this runs."
        )
    r = sudo_run(["e2fsck", "-fy", part], check=False, quiet=True)
    if r.returncode in (1, 2):
        log.warning(
            "e2fsck corrected errors on %s (rc=%d) -- the exported disk "
            "is consistent but something wrote badly",
            part,
            r.returncode,
        )
    elif r.returncode != 0:
        raise RuntimeError(
            f"e2fsck failed on {part} (rc={r.returncode}); refusing to "
            f"publish a disk whose filesystem did not check out.\n"
            f"{(r.stdout or '') + (r.stderr or '')}"
        )


def _losetup_detach(dev: str) -> None:
    sudo_run(["losetup", "-d", dev], check=False, quiet=True)


def _grub_subdir(grub_install: str) -> str:
    """The /boot subdirectory this host's GRUB builds look in."""
    return "grub" if Path(grub_install).name == "grub-install" else "grub2"


def _write_grub_cfg(
    boot_dir: Path,
    kver: str,
    fs_uuid: str,
    grub_install: str = "grub2-install",
) -> None:
    """Write a minimal serial-friendly grub.cfg.

    Points root= at the filesystem UUID so the image is portable
    across whatever /dev/{sda,vda,nvme0n1}p1 name the host hands out.

    Writes to BOTH /boot/grub/ and /boot/grub2/: the running bootloader
    looks at the path its binary was compiled for (Debian grub-install
    -> /boot/grub, RHEL grub2-install -> /boot/grub2), which may differ
    from whatever grub2 package the guest rootfs expects to find its
    config in.  Duplicating is cheap (<1 KiB) and makes the image
    portable whether you export on a Debian or RHEL host.
    """
    cfg_dir = boot_dir / _grub_subdir(grub_install)
    _ensure_dir(cfg_dir)
    cfg_text = (
        "set timeout=2\n"
        "serial --unit=0 --speed=115200\n"
        "terminal_input console serial\n"
        "terminal_output console serial\n"
        "\n"
        "menuentry 'ltvm' {\n"
        f"    search --no-floppy --fs-uuid --set=root {fs_uuid}\n"
        f"    linux /boot/vmlinuz-{kver} root=UUID={fs_uuid} rw "
        "console=tty0 console=ttyS0,115200 "
        "net.ifnames=0 biosdevname=0\n"
        f"    initrd /boot/initramfs-{kver}.img\n"
        "}\n"
    )
    _sudo_write_text(cfg_dir / "grub.cfg", cfg_text)


def _install_grub_efi(
    esp_mnt: Path,
    boot_dir: Path,
    fs_uuid: str,
    subdir: str,
    grub_mkimage: str,
    scratch: Path,
) -> None:
    """Put a UEFI GRUB on the ESP that reads the BIOS path's grub.cfg.

    Built with grub-mkimage rather than grub-install, whose EFI mode is
    distro-patched both ways: Ubuntu's switches to a Secure Boot shim
    layout whenever grub-efi-amd64-signed is installed, and RHEL's
    refuses EFI targets without --force.  At the removable-media path,
    so firmware finds it with no NVRAM boot entry.
    """
    mods = boot_dir / subdir / "x86_64-efi"
    _run(["mkdir", "-p", str(mods)], quiet=True)
    _run(["cp", "-r", f"{GRUB_EFI_DIR}/.", str(mods)], quiet=True)

    early = scratch / "grub-efi-early.cfg"
    early.write_text(
        f"search --no-floppy --fs-uuid --set=root {fs_uuid}\n"
        f"set prefix=($root)/boot/{subdir}\n"
    )
    efi_boot = esp_mnt / "EFI" / "BOOT"
    _run(["mkdir", "-p", str(efi_boot)], quiet=True)
    _run(
        [
            grub_mkimage,
            "-O",
            "x86_64-efi",
            "-d",
            str(GRUB_EFI_DIR),
            "-p",
            f"/boot/{subdir}",
            "-c",
            str(early),
            "-o",
            str(efi_boot / "BOOTX64.EFI"),
            "part_gpt",
            "ext2",
            "search",
            "normal",
        ]
    )


def _has_gve(dst_mnt: Path, kver: str) -> bool:
    """Whether the image's kernel has gve, the driver for gVNIC -- the
    NIC GCE's newer machine families use."""
    mdir = dst_mnt / "usr" / "lib" / "modules" / kver
    if any(
        (mdir / "kernel" / "drivers" / "net" / "ethernet" / "google").rglob(
            "gve.ko*"
        )
    ):
        return True
    builtin = mdir / "modules.builtin"
    return builtin.exists() and "/gve.ko" in builtin.read_text()


def _fs_uuid(dev: str) -> str:
    r = sudo_run(
        ["blkid", "-s", "UUID", "-o", "value", dev],
        check=True,
        quiet=True,
    )
    uuid = r.stdout.strip()
    if not uuid:
        raise RuntimeError(f"blkid returned no UUID for {dev}")
    return uuid


def _sudo_read_text(path: Path, missing_ok: bool = False) -> str:
    """Read *path*, falling back to sudo only when the user can't
    read it directly (e.g. inside a root-owned mount).

    Never uses ``Path.exists()`` to decide: under a root-owned 0700
    directory that reports False for a file that is really there,
    which would turn an append into a clobber.
    """
    try:
        return path.read_text()
    except FileNotFoundError:
        if missing_ok:
            return ""
        raise
    except PermissionError:
        pass
    r = sudo_run(["cat", str(path)], check=not missing_ok, quiet=True)
    return r.stdout if r.returncode == 0 else ""


def _rewrite_fstab_root(dst_mnt: Path, fs_uuid: str) -> None:
    """Point the exported image's fstab "/" entry at *fs_uuid*.

    The base image ships ``/dev/vda / ext4 ...`` because ltvm's own
    microvm boot hands the rootfs over as one unpartitioned virtio
    disk.  An exported disk is partitioned and its device name
    depends on the hypervisor -- /dev/vda1 under virtio-blk,
    /dev/sda1 on GCE's virtio-scsi, /dev/nvme0n1p1 on NVMe -- so any
    literal device node is wrong somewhere.  The UUID is right
    everywhere, and matches the root= the grub.cfg already emits.
    """
    fstab = dst_mnt / "etc" / "fstab"
    lines = _sudo_read_text(fstab, missing_ok=True).splitlines()

    out: list[str] = []
    replaced = False
    for line in lines:
        fields = line.split()
        if (
            not line.lstrip().startswith("#")
            and len(fields) >= 2
            and fields[1] == "/"
        ):
            fields[0] = f"UUID={fs_uuid}"
            out.append("  ".join(fields))
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"UUID={fs_uuid}  /  ext4  defaults,noatime  0 1")
    _sudo_write_text(fstab, "\n".join(out) + "\n")


def _inject_ssh_key(dst_mnt: Path, pubkey: Path) -> None:
    """Append *pubkey* to root's authorized_keys inside the image.

    Appends rather than replaces: the base image already holds the
    shared inter-VM ltvm key there, and dropping it would break
    VM-to-VM ssh for anyone using the export as a cluster node.
    """
    key_text = pubkey.read_text().strip()
    if not key_text:
        raise ValueError(f"ssh key file is empty: {pubkey}")

    ssh_dir = dst_mnt / "root" / ".ssh"
    _ensure_dir(ssh_dir)
    sudo_run(["chmod", "700", str(ssh_dir)], check=False, quiet=True)

    auth = ssh_dir / "authorized_keys"
    existing = _sudo_read_text(auth, missing_ok=True)
    if key_text in existing:
        return
    if existing and not existing.endswith("\n"):
        existing += "\n"
    _sudo_write_text(auth, existing + key_text + "\n", mode=0o600)


# NetworkManager keyfile for the GCE guest.  eth0 is the right name
# because the grub.cfg we emit already pins net.ifnames=0/biosdevname=0.
_GCE_NM_PROFILE = """\
# Written by `ltvm target export --format gce`.
[connection]
id=ltvm-gce
type=ethernet
interface-name=eth0
autoconnect=true
autoconnect-priority=100

[ipv4]
method=auto

[ipv6]
method=disabled
"""

# sshd drop-in for the GCE guest.  The name sorts BEFORE the image's
# own 99-ltvm.conf on purpose: sshd takes the FIRST value it obtains
# for these keywords, so a lower-numbered file wins.
_GCE_SSHD_HARDENING = """\
# Written by `ltvm target export --format gce`.
#
# The base image ships ltvm's lab defaults -- root with an empty
# password, PermitRootLogin yes, PermitEmptyPasswords yes (see
# 99-ltvm.conf).  Those are fine on a private hypervisor and are an
# instant root shell for anyone who can reach port 22 of a cloud
# instance.  This file sorts first, and sshd keeps the first value it
# obtains for a keyword, so these win over 99-ltvm.conf.
#
# Key-based root login still works: pass --ssh-key to `target export`.
PermitEmptyPasswords no
PasswordAuthentication no
KbdInteractiveAuthentication no
"""

_NM_UNIT_CANDIDATES = (
    "usr/lib/systemd/system/NetworkManager.service",
    "lib/systemd/system/NetworkManager.service",
)

# Grows the root partition, then its ext4, into whatever disk the image
# lands on.  Runs every boot and does nothing once the partition reaches
# the end of the disk.  sfdisk --no-reread skips the in-use check a
# mounted root would fail; partx then resizes the kernel's view of the
# one partition, which works while it is mounted.
_GROWROOT_SCRIPT = """\
#!/bin/bash
# Written by `ltvm target export`.  Grow the root partition, and the
# ext4 on it, to fill the disk: export sizes the partition to the
# image, and the disk it boots from is usually bigger.
set -u
mnt=${1:-/}
src=$(findmnt -no SOURCE "$mnt") || exit 0
src=$(readlink -f "$src")
sys=/sys/class/block/${src#/dev/}
# A whole-disk root, as under ltvm's own microvm boot, has no table.
[[ -r $sys/partition ]] || exit 0
num=$(<"$sys/partition")
disk=/dev/$(basename "$(readlink -f "$sys/..")")
disk_end=$(<"/sys/class/block/${disk#/dev/}/size")
part_end=$(($(<"$sys/start") + $(<"$sys/size")))
# Alignment and GPT's backup header leave up to 1 MiB unused at the end.
((disk_end - part_end > 2048)) || exit 0
if ! command -v sfdisk >/dev/null; then
    echo "ltvm-growroot: no sfdisk, $src stays at its exported size" >&2
    exit 0
fi
echo "ltvm-growroot: growing $src to fill $disk"
echo ", +" | sfdisk -q --no-reread --no-tell-kernel -N "$num" "$disk" &&
    partx -u --nr "$num" "$disk" &&
    resize2fs "$src"
"""

_GROWROOT_UNIT = """\
# Written by `ltvm target export`.
[Unit]
Description=Grow the root partition and filesystem to fill the disk
After=local-fs.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/ltvm-growroot

[Install]
WantedBy=multi-user.target
"""

# Where util-linux puts sfdisk.  Debian and Ubuntu ship it in the
# separate `fdisk` package, which their base install leaves out.
_SFDISK_PATHS = ("usr/sbin/sfdisk", "usr/bin/sfdisk")


def _lock_root_password(dst_mnt: Path) -> bool:
    """Lock root's password in the image's /etc/shadow.

    ltvm images ship ``root::`` -- an empty password field, meaning
    root logs in with no password at all.  Combined with the image's
    ``PermitEmptyPasswords yes`` that is a credential-free root shell,
    which is exactly what must not boot on a public address.

    Locking replaces the empty field with ``!``, which no password
    hashes to.  It does not disable the account: key-based SSH and the
    serial-console autologin both still work, so a locked root is not
    a lockout.

    Returns True if the file was rewritten.  /etc/shadow's mode (0000
    on RHEL) is preserved -- writing it 0644 would itself be a finding.
    """
    shadow = dst_mnt / "etc" / "shadow"
    text = _sudo_read_text(shadow, missing_ok=True)
    if not text:
        log.warning("no /etc/shadow in the image; not locking root")
        return False

    out: list[str] = []
    changed = False
    for line in text.splitlines():
        fields = line.split(":")
        # An already-locked or hashed root ("!...", "*", a real hash)
        # is left alone -- only the empty-password case is rewritten,
        # so re-exporting an image twice is a no-op.
        if len(fields) >= 2 and fields[0] == "root" and fields[1] == "":
            fields[1] = "!"
            changed = True
            out.append(":".join(fields))
        else:
            out.append(line)
    if not changed:
        return False
    _sudo_write_text(shadow, "\n".join(out) + "\n", mode=0o000)
    return True


def _harden_gce_ssh(dst_mnt: Path) -> None:
    """Turn off password auth and lock root, for a cloud-bound image.

    Called only for ``--format gce``.  The qcow2/raw exports keep the
    lab defaults: those boot on someone's own hypervisor, where
    passwordless root between nodes is the point.
    """
    sshd_dir = dst_mnt / "etc" / "ssh" / "sshd_config.d"
    _ensure_dir(sshd_dir)
    _sudo_write_text(
        sshd_dir / "00-ltvm-gce-hardening.conf",
        _GCE_SSHD_HARDENING,
        mode=0o600,
    )
    locked = _lock_root_password(dst_mnt)
    log.info(
        "GCE hardening: password auth disabled%s",
        ", root password locked" if locked else "",
    )


# The binary google-guest-agent-manager.service runs.  Present only in
# images built from a variant that installs the agent (rocky10's `gce`).
_GUEST_AGENT_BIN = "usr/bin/google_guest_agent_manager"


def _has_guest_agent(dst_mnt: Path) -> bool:
    """Whether the image carries the Google guest agent, which is what
    lets GCE install SSH keys from project and instance metadata."""
    return (dst_mnt / _GUEST_AGENT_BIN).exists()


def _apply_gce_guest_config(dst_mnt: Path) -> None:
    """Make the rootfs usable as a GCE custom image.

    ltvm images take their address from the kernel cmdline
    (``fc_ip=``/``fc_gw=``, parsed by rc.local) because the microvm
    boot path has no DHCP server.  GCE passes no ltvm cmdline and
    hands out address, routes, DNS and the metadata server over DHCP
    instead, so rc.local's network block is simply skipped and the
    instance would boot with no networking at all.

    Fix: an explicit NetworkManager profile for eth0.  Explicit is
    what makes it work -- setup-network.sh sets ``no-auto-default=*``
    to stop NM fighting rc.local, but that only suppresses NM's
    *implicit* default wired connection, not a profile on disk.
    """
    nm_dir = dst_mnt / "etc" / "NetworkManager" / "system-connections"
    _ensure_dir(nm_dir)
    # NM ignores a keyfile that is group- or world-readable.
    _sudo_write_text(
        nm_dir / "ltvm-gce.nmconnection", _GCE_NM_PROFILE, mode=0o600
    )

    unit = next(
        (c for c in _NM_UNIT_CANDIDATES if (dst_mnt / c).exists()), None
    )
    if unit is None:
        log.warning(
            "NetworkManager.service not found in the image; the GCE "
            "instance may come up without networking"
        )
        return
    # Offline `systemctl enable` for a WantedBy=multi-user.target unit is
    # exactly this symlink -- doing it by hand avoids needing a host
    # systemctl that understands --root.
    wants = dst_mnt / "etc" / "systemd" / "system" / "multi-user.target.wants"
    _ensure_dir(wants)
    sudo_run(
        ["ln", "-sf", "/" + unit, str(wants / "NetworkManager.service")],
        check=False,
        quiet=True,
    )


def _install_growroot(dst_mnt: Path) -> None:
    """Grow the root partition to fill the disk at boot.

    Export sizes the partition to the image, and the disk it is booted
    from -- a GCE boot disk in particular, whose size is chosen at
    instance creation -- is usually bigger.  Without this the extra
    space sits past the end of the partition, where rc.local's
    resize2fs cannot reach it.
    """
    units = dst_mnt / "etc" / "systemd" / "system"
    wants = units / "multi-user.target.wants"
    sbin = dst_mnt / "usr" / "local" / "sbin"
    _ensure_dir(wants)
    _ensure_dir(sbin)
    _sudo_write_text(sbin / "ltvm-growroot", _GROWROOT_SCRIPT, mode=0o755)
    _sudo_write_text(units / "ltvm-growroot.service", _GROWROOT_UNIT)
    sudo_run(
        [
            "ln",
            "-sf",
            "/etc/systemd/system/ltvm-growroot.service",
            str(wants / "ltvm-growroot.service"),
        ],
        check=False,
        quiet=True,
    )
    if not any((dst_mnt / p).exists() for p in _SFDISK_PATHS):
        log.warning(
            "No sfdisk in this image, so its root partition will not "
            "grow at boot; size the disk with --disk-size-gb instead"
        )


def _round_up_gib_mb(size_mb: int) -> int:
    """Round *size_mb* up to a whole GiB.  GCE rejects an image whose
    disk.raw is not a whole number of gigabytes."""
    return ((size_mb + _MB_PER_GIB - 1) // _MB_PER_GIB) * _MB_PER_GIB


def _package_gce(raw: Path, output: Path) -> None:
    """Pack *raw* into the tarball GCE's image import expects.

    One member, named exactly ``disk.raw``, oldgnu tar format, gzip
    compressed.  ``-S`` keeps the sparse regions sparse so a mostly
    empty multi-GiB disk still packs in seconds instead of streaming
    gigabytes of zeroes through gzip.  ``-C`` keeps the member name
    bare -- a leading path component makes GCE reject the tarball.
    """
    if raw.name != _GCE_DISK_NAME:
        raise RuntimeError(
            f"GCE tarball member must be named {_GCE_DISK_NAME}, got {raw.name}"
        )
    # tar's built-in -z is single-threaded gzip, and on a multi-GiB
    # rootfs it is the export: 89s of a 90s run, ~46 MiB/s of input.
    # pigz emits an ordinary gzip stream, which is all GCE requires, and
    # uses every core -- 16x on a 28-core host for the same output size.
    pigz = shutil.which("pigz")
    compress = ["-I", pigz] if pigz else ["-z"]
    if not pigz:
        log.info("pigz not found; falling back to single-threaded gzip")
    log.info("Packing %s -> %s (oldgnu tar.gz)", raw.name, output)
    subprocess.run(
        [
            "tar",
            "--format=oldgnu",
            "-S",
            *compress,
            "-cf",
            str(output),
            "-C",
            str(raw.parent),
            _GCE_DISK_NAME,
        ],
        check=True,
    )


@uses_artifacts("target_config", picking)
def export_image(
    target_config: TargetConfig,
    kernel: str | None,
    output: Path,
    image_format: str = "qcow2",
    force: bool = False,
    disk_size_gb: int | None = None,
    ssh_key: Path | None = None,
    info: dict[str, object] | None = None,
) -> Path:
    """Build a self-contained bootable disk for the given target.

    Args:
        target_config: target whose image + kernel to package.
        kernel: optional kernel selector (short or full); defaults
                to the target's default kernel.
        output: destination file path (parent will be created).
        image_format: "qcow2", "raw", or "gce" (a disk.raw tar.gz for
                Google Compute Engine's custom-image import).
        force: overwrite *output* if it exists.
        disk_size_gb: grow the disk to this many GiB instead of
                sizing it to the rootfs.  Must be at least as large
                as the rootfs needs.  Only a floor: the root
                partition grows at boot into any larger disk.
        ssh_key: public key file to append to root's authorized_keys
                inside the image.
        info: if given, filled with facts about the exported image --
                for gce, ``guest_agent``: whether GCE can inject SSH keys
                from metadata.

    Returns:
        The final written path.
    """
    if image_format not in _FORMATS:
        raise ValueError(
            f"unknown format: {image_format!r} "
            f"(expected one of {', '.join(_FORMATS)})"
        )
    if output.exists() and not force:
        raise FileExistsError(f"{output} exists; use --force to overwrite")
    if ssh_key is not None and not ssh_key.exists():
        raise FileNotFoundError(f"ssh key file not found: {ssh_key}")

    tools = _check_host_tools(image_format)
    grub_install = tools["grub_install"]
    grub_mkimage = tools["grub_mkimage"]

    kernel_name = target_config.resolve_kernel(kernel)
    base_ext4 = current_image(target_config.image_output_dir(kernel))
    if base_ext4 is None:
        raise FileNotFoundError(
            f"No image for {target_config.name} kernel={kernel_name}. "
            f"Build first: ltvm build image {target_config.name}"
        )

    kdir = target_config.kernel_output_dir(kernel)
    vmlinuz = kdir / "vmlinuz"
    if not vmlinuz.exists():
        raise FileNotFoundError(
            f"No vmlinuz at {vmlinuz}. "
            f"Build first: ltvm build kernel {target_config.name}"
        )

    kver_file = kdir / "build-tree" / "include" / "config" / "kernel.release"
    if not kver_file.exists():
        raise FileNotFoundError(
            f"Cannot read kernel release from {kver_file}. "
            f"Kernel build tree incomplete."
        )
    kver = kver_file.read_text().strip()

    t0 = time.monotonic()
    size_mb = _image_size_mb(base_ext4, kdir)
    if disk_size_gb is not None:
        requested_mb = disk_size_gb * _MB_PER_GIB
        if requested_mb < size_mb:
            raise ValueError(
                f"--disk-size-gb {disk_size_gb} is too small: this image "
                f"needs at least {size_mb} MiB"
            )
        size_mb = requested_mb
    if image_format == "gce":
        size_mb = _round_up_gib_mb(size_mb)
    log.info(
        "Exporting %s (kernel %s) -> %s (%s, ~%d MiB)",
        target_config.name,
        kernel_name,
        output,
        image_format,
        size_mb,
    )

    tmpdir = Path(tempfile.mkdtemp(prefix="ltvm-export-"))
    raw = tmpdir / "disk.raw"
    src_mnt = tmpdir / "src"
    dst_mnt = tmpdir / "dst"
    esp_mnt = tmpdir / "esp"
    src_mnt.mkdir()
    dst_mnt.mkdir()
    esp_mnt.mkdir()
    loop: str | None = None
    src_loop: str | None = None

    try:
        # 1. Create a sparse raw disk and partition it.
        with raw.open("wb") as fp:
            fp.truncate(size_mb * 1024 * 1024)
        _run(
            [
                "parted",
                "-s",
                str(raw),
                "mklabel",
                "gpt",
                "mkpart",
                "bios",
                f"{_BIOS_BOOT_MIB[0]}MiB",
                f"{_BIOS_BOOT_MIB[1]}MiB",
                "set",
                "1",
                "bios_grub",
                "on",
                "mkpart",
                "esp",
                "fat32",
                f"{_ESP_MIB[0]}MiB",
                f"{_ESP_MIB[1]}MiB",
                "set",
                "2",
                "esp",
                "on",
                "mkpart",
                "root",
                "ext4",
                f"{_ROOT_START_MIB}MiB",
                "100%",
            ]
        )

        # 2. Attach loop (with partscan) and format ESP and root.
        loop = _losetup_attach(raw)
        esp = f"{loop}p2"
        part = f"{loop}p3"
        for _ in range(20):
            if Path(part).exists():
                break
            time.sleep(0.1)
        if not Path(part).exists():
            raise RuntimeError(f"{part} did not appear after partscan")
        _run(["mkfs.vfat", "-F", "32", "-n", "ESP", esp], quiet=True)
        _run(["mkfs.ext4", "-q", "-L", "rootfs", part])

        # 3. Copy rootfs contents via fs-level cp -a.
        src_loop = _losetup_attach(base_ext4)
        _run(["mount", "-o", "ro", src_loop, str(src_mnt)])
        _run(["mount", part, str(dst_mnt)])
        _run(
            [
                "cp",
                "-a",
                "--reflink=auto",
                f"{src_mnt}/.",
                str(dst_mnt),
            ]
        )
        _run(["umount", str(src_mnt)])
        _losetup_detach(src_loop)
        src_loop = None

        # 4. Drop in kernel + initramfs.  image_build bakes these into
        #    /boot already; re-copy defensively so older images also work.
        #    dst_mnt is a root-owned mount, so the mkdir and cp's run via
        #    sudo.
        boot = dst_mnt / "boot"
        _run(["mkdir", "-p", str(boot)], quiet=True)
        _run(["cp", "-p", str(vmlinuz), str(boot / f"vmlinuz-{kver}")])
        initramfs_src = kdir / f"initramfs-{kver}.img"
        if initramfs_src.exists():
            _run(
                [
                    "cp",
                    "-p",
                    str(initramfs_src),
                    str(boot / f"initramfs-{kver}.img"),
                ]
            )
        elif not (boot / f"initramfs-{kver}.img").exists():
            log.warning(
                "No initramfs for %s; boot will likely fail. "
                "Rebuild the image so dracut bakes one in.",
                kver,
            )

        # 5. Install GRUB2 (i386-pc BIOS).  --boot-directory points at
        #    the mounted target fs; no chroot needed.
        fs_uuid = _fs_uuid(part)
        _write_grub_cfg(boot, kver, fs_uuid, grub_install=grub_install)

        # 5a. Guest-side fixups, while the rootfs is still mounted.
        #     The fstab rewrite and root growth are unconditional: the
        #     partition they deal with exists in every exported disk
        #     and in no ltvm microvm one.
        _rewrite_fstab_root(dst_mnt, fs_uuid)
        _install_growroot(dst_mnt)
        if image_format == "gce":
            _apply_gce_guest_config(dst_mnt)
            _harden_gce_ssh(dst_mnt)
            agent = _has_guest_agent(dst_mnt)
            log.info(
                "Google guest agent: %s",
                "present" if agent else "absent (no metadata SSH keys)",
            )
            if info is not None:
                info["guest_agent"] = agent
                info["guest_os_features"] = ["UEFI_COMPATIBLE"] + (
                    ["GVNIC"] if _has_gve(dst_mnt, kver) else []
                )
        if ssh_key is not None:
            _inject_ssh_key(dst_mnt, ssh_key)

        _run(
            [
                grub_install,
                "--target=i386-pc",
                f"--boot-directory={boot}",
                "--modules=part_gpt ext2 biosdisk",
                loop,
            ]
        )
        _run(["mount", esp, str(esp_mnt)])
        _install_grub_efi(
            esp_mnt,
            boot,
            fs_uuid,
            _grub_subdir(grub_install),
            grub_mkimage,
            tmpdir,
        )
        _run(["umount", str(esp_mnt)])

        # 6. Tidy up.  The check runs BEFORE the detach -- see
        #    _fsck_partition for why that ordering is load-bearing.
        _run(["umount", str(dst_mnt)])
        _fsck_partition(part)
        _losetup_detach(loop)
        loop = None

        # 7. Convert to final format.
        output.parent.mkdir(parents=True, exist_ok=True)
        if image_format == "raw":
            shutil.move(str(raw), str(output))
        elif image_format == "gce":
            _package_gce(raw, output)
        else:
            _run(
                [
                    QEMU_IMG,
                    "convert",
                    "-f",
                    "raw",
                    "-O",
                    "qcow2",
                    "-c",
                    str(raw),
                    str(output),
                ]
            )

        elapsed = time.monotonic() - t0
        size_final_mb = output.stat().st_size / (1024 * 1024)
        log.info(
            "Wrote %s (%.0f MiB, %.0fs)",
            output,
            size_final_mb,
            elapsed,
        )
        return output

    finally:
        for m in (src_mnt, esp_mnt, dst_mnt):
            sudo_run(["umount", str(m)], check=False, quiet=True)
        for d in (src_loop, loop):
            if d:
                _losetup_detach(d)
        shutil.rmtree(tmpdir, ignore_errors=True)
