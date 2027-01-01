# Exported disks, and running ltvm inside a VM it built

Read this before changing `ltvm target export` (`image_export.py`) or
`ltvm make-install`, `make-uninstall` and `make-reinstall`
(`local_install.py`, `cli/make.py`).

## Exporting Images

`ltvm target export` repackages a built image + its
kernel + GRUB2 into one self-contained bootable disk -- for
people (or clouds) that don't have the ltvm runtime.

The disk is GPT and boots under both BIOS and UEFI: a BIOS
boot partition holding GRUB's core.img, an EFI system
partition holding a `BOOTX64.EFI` at the removable-media
path (so no NVRAM entry is needed), then root, last so it
can grow.  Both loaders read the same `grub.cfg`.  UEFI is
not optional on GCE's H4D: it falls back to legacy BIOS, and
that BIOS cannot read its NVMe boot disk.  The UEFI loader is
built with `grub-mkimage`, not `grub-install`, whose EFI mode
is distro-patched both ways (Ubuntu's switches to a Secure
Boot shim layout when `grub-efi-amd64-signed` is installed;
RHEL's refuses without `--force`).  Host needs `dosfstools`
and GRUB's x86_64-efi modules (`grub-efi-amd64-bin` /
`grub2-efi-x64-modules`); `ltvm install` and `ltvm doctor`
cover both.  Export needs `losetup` and `mount`, so it is
Linux-only: on macOS doctor prints a note instead of counting
the missing tools as issues.

```bash
ltvm target export rocky9                      # bootable qcow2
ltvm target export rocky9 --format raw
ltvm target export rocky9 --format gce \
    --disk-size-gb 20 --ssh-key ~/.ssh/id_ed25519.pub
```

`--format gce` writes the `disk.raw` tar.gz (oldgnu format,
whole-GiB disk) that Google Compute Engine's custom-image
import requires, and fixes up the guest for it: an explicit
NetworkManager DHCP profile for eth0, because ltvm's own
images take their address from the `fc_ip=` kernel cmdline
that GCE never passes.  The fstab `/` entry is rewritten to
`UUID=` for *every* format -- the image ships `/dev/vda`,
which is right only for ltvm's unpartitioned microvm boot.

The printed `gcloud compute images create` line carries
`--guest-os-features=UEFI_COMPATIBLE,GVNIC` (GVNIC only when
the image's kernel has `gve`).  Leave `UEFI_COMPATIBLE` off
and GCE boots the image through legacy BIOS; GVNIC is the NIC
the newer families (C4D, H4D) use.

Every format also gets `ltvm-growroot.service`, which grows
the root partition and its ext4 at boot to fill the disk.
The export sizes the partition to the image, and the disk it
boots from -- a GCE boot disk sized at instance creation, a
`qemu-img resize`d qcow2 -- is usually bigger.  It needs
`sfdisk`, which Debian and Ubuntu ship in the separate
`fdisk` package; the export warns when the image lacks it.

A base image ships no Google guest agent, so GCE cannot
inject SSH keys: export rocky10's `gce` variant
(`--variant gce`), which carries it, or pass `--ssh-key` to
bake a key in.  `--format gce` turns off password SSH and
locks root, but the image is otherwise ltvm's lab build --
don't open port 22 to the world.

## Running ltvm inside a VM it built

`deploy-lustre` runs on the build host and pushes Lustre
*into* a VM over ssh.  The `make-*` commands are the other
direction: ltvm running **inside** a machine it produced --
an ltvm VM, or a cloud node booted from `ltvm target export
--format gce` -- installing Lustre onto that machine's own
root filesystem.

```bash
# on the node, from a Lustre checkout:
ltvm make-install --lustre-tree ~/lustre-release
ltvm make-uninstall
ltvm make-reinstall --lustre-tree ~/lustre-release
```

The build still happens in the target's build container
(the VM image ships the runtime packages, not the
toolchain), so the node needs podman plus a
`ltvm target fetch <target>` first.  It is the build of `ltvm build
lustre`, and takes its options, except `--compile-only`; the variant is
the machine's own.

On an EL8/EL9 image the distro `python3` (3.6 / 3.9) is
below ltvm's 3.10 floor, and ltvm restarts itself under
the 3.11 the image now ships:

```bash
dnf install -y podman            # not in the image
/path/to/ltvm make-install --lustre-tree .
```

Images built before this was added need
`dnf install -y python3.11 python3.11-pyyaml` too.

**Two preconditions**, both enforced for all three
commands: you must be on a machine ltvm built, and inside
a Lustre source tree.  They unpack a tree onto `/`, and
the machine where you'd most likely type one by accident
is your build host.  `--force` overrides the first.

Being an ltvm machine is established by any of three, in
order:

1. `/etc/ltvm-image.json`, baked in by `ltvm build image`
   -- authoritative, and the only one that names the
   variant and kernel;
2. ltvm's kernel cmdline (`fc_ip=` / `fc_name=`), which
   `qemu_run` passes -- this is what identifies every VM
   from an image built before the stamp existed;
3. ltvm's setup scripts under `/usr/local/sbin` -- what
   identifies a cloud node, which gets no ltvm cmdline.

Target resolution prefers the stamp, then `--target`, then
an `/etc/os-release` guess -- and an ambiguous guess
(rocky9 vs rocky9-64k) is an error asking for `--target`,
not a coin flip.  A derived target on the same OS and arch
(rocky10-kasan) loses to its base, which is what an unstamped
machine came from.  Without a stamp the kernel is matched to
whatever is **running** rather than the target's default,
since modules built for the wrong release won't load.

`make-uninstall` works from the manifest at
`/var/lib/ltvm/lustre-install.json` that install writes, not
from `make uninstall` (the node has no configured source
tree), so it removes exactly what ltvm put there.  It
unloads Lustre modules first and refuses if they won't
unload; `--no-unload` and `--force` override.

Verified end-to-end by the three scripts under `tests/e2e/`
(deliberately not named `test_*.py`, and excluded from pytest
collection -- they write to `/`, so run them only in a
throwaway machine):
[local_install_rootfs.py](../../tests/e2e/local_install_rootfs.py)
(any Linux rootfs),
[make_install_vm.py](../../tests/e2e/make_install_vm.py) (a real
Lustre DESTDIR in a real ltvm VM: depmod, `modprobe
lustre`, then unloading it again), and
[export_pipeline_rootfs.py](../../tests/e2e/export_pipeline_rootfs.py)
(the real `target export` pipeline).
