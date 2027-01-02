# Kernel builds and the Lustre compatibility gate

Read this before changing `kernel_build.py`, `kernel-build-inner*.sh`,
`upstream_kernel.py`, `lustre_compat.py`, or the kernel config fragment,
overlay and build helpers in `targets/common/`; or before adding a
kernel from a new distro family.  All of those scripts and fragments are
in every kernel's input hash ([artifacts.md](artifacts.md)).

## Inputs from the Lustre tree

`ltvm build kernel` parses the Lustre tree for the
target's slice: `lustre/kernel_patches/`
- `targets/<lustre_target>.target.in` (else the generated `.target`):
  SRPM version
- `kernel_configs/kernel-<ver>-<target>-<arch>.config`
- `series/<target>.series` + `patches/` -- patch series

then merges
[targets/common/kernel-config.fragment](../../targets/common/kernel-config.fragment)
(plus the per-target `kernels.config` from `targets.yaml`) and builds
vmlinux/vmlinuz/modules/build-tree inside the build container.

## Config layers

Two layers of config go on top of the base config:

- **The shared overlay**,
  [targets/common/kernel-config.overlay](../../targets/common/kernel-config.overlay),
  is best effort.  It goes in first and is never forced: what the
  kernel will not take after `olddefconfig` (an unmet dependency, a
  select, a symbol it lacks) is listed in the build log and in the
  kernel's meta.json as `config_overlay_missed`, and the build goes on.
  It holds what every kernel should have but no single target needs to
  boot: InfiniBand for ko2iblnd, BPF with BTF for bpftrace and drgn,
  the multi-gen LRU on at boot (as RHEL and Debian ship it), the
  function and syscall tracers, hung task and lockup reports, THP,
  netem, the debug and fault-injection facilities, and the hardware a
  headless microvm never has (DRM, sound, media, wireless, staging)
  turned off.  The deb-built kernels that start from defconfig get
  the tooling from here; a distro config already has it.
- **The forced fragment** is `kernel-config.fragment`, the per-arch
  `kernel-config-<arch>.fragment`, then the target's `kernels.config`.
  Its values are forced in before and after `olddefconfig`.  A symbol a
  target sets drops out of the overlay; a symbol it sets to `null`
  (`CONFIG_DRM: null`) is whited out of both shared files, which leaves
  it to the kernel's own config.

The four inner scripts share the overlay logic through
`targets/common/kernel-config-overlay.sh`, and the build steps that are
the same for every family (forcing the fragment, the make runs, filling
`/output`) through `targets/common/kernel-build-common.sh`, both staged
beside them with `cross-compile-env.sh`.  The overlay, these helpers and
the whiteouts are all inputs to every kernel's hash.  SRPMs cache under
`artifacts/<target>/<arch>/cache/` with a Rocky-vault fallback for older
minors.

Sources are downloaded by `download.to_cache`
([ltvm_pkg/download.py](../../ltvm_pkg/download.py)), and so are ZFS's
tarballs and efa_verbs.h; `target fetch` uses its `to_file`.  It has the
limits (15 seconds to connect, 2 minutes without data, 30 minutes in
all), the 3 retries, the checksum and the mode.  A 404 is not tried again
where the file can be at another URL, as an SRPM can.
`tests/test_download.py` lists what else may run curl or urlopen.

Each family has a function in `kernel_build.py` (`_build_kernel_srpm`,
`_deb`, `_suse`, `_upstream`) that says where its kernel comes from, as a
`_KernelSource`: the version and so the directory, the inner script and
its environment, what to download, and what of it decides about a
rebuild.  Everything else is `_build_from`, once for all: the staleness
check, the staging directory, the container, and the outputs.  The
Debian family's version is not known before the build, so a newer
linux-source in the container does not make its kernel stale.

## The modules kept of a distro's config

RHEL, SUSE and Debian configs build a module for nearly every device and
protocol.  A guest loads about 25 of them, and compiling the rest was
most of a kernel build.  So the three inner scripts that can start from
such a config (EL, SUSE, deb) source
[targets/common/kernel-modules-trim.sh](../../targets/common/kernel-modules-trim.sh):
`trim_modules` runs the kernel's own `make localmodconfig` with
[targets/common/kernel-modules.keep](../../targets/common/kernel-modules.keep)
in place of lsmod's output, which turns off every other module.  It runs
on the distro's config before the overlay and the forced fragment, so a
symbol either of those or a target's `kernels.config` sets to `m` needs
no line in the list.  Kernels that start from defconfig (mainline,
Ubuntu) have few modules and are not trimmed.

**One more module.** For every target, a name in `kernel-modules.keep`,
in the group that says why.  For one target, its symbol in
`kernels.config`.  Either makes the kernels it touches stale.

**What goes besides modules.** Dropping a module can change a structure
that the rest of the kernel uses, in two ways.  A header can test
whether the module is enabled at all: `struct net_device` has a pointer
for TIPC, MPLS and 802.15.4 each.  And a built-in symbol without a
prompt goes when only dropped modules select it: `PCI_DOE`, which only
CXL selects, adds a member to `struct pci_dev`.  The list keeps the small
modules behind the ones found in EL, in a group of their own.
`trim_report` names every dropped symbol that a shared header tests, in
the build log and as `config_trim_lost` in meta.json.  Most of those
headers are a dropped driver's, so it says where to look and no more.

**Checking a shorter list, or a new kernel.** Build the kernel without
the trim and with it, and compare them:

```bash
scripts/kernel_layout_diff.py OLD NEW       # kernel artifact directories
```

It compares the checksum of every symbol that `vmlinux` exports, which
covers the types it uses all the way down, and names the structures that
differ.  The first list passed a check of symbol names and failed this
one: 2,675 of 11,848 checksums differed, from six features' fields in
four networking structures.  Debian needed eight more modules than EL,
bcache for a field of `struct task_struct` among them.  With those kept,
EL 8.10, 9.9 and 10.3 and Debian 13 differ in `struct fb_info` and
`struct gpio_chip` alone, in 128 to 147 checksums, all of frame buffer
and GPIO functions.  Compare the same version: between two updates of
SLES 15 SP7, SUSE's own changes showed as eleven more.  Lustre's `config.h` must come out the same on both
kernels too.

## Where the build runs

The inner scripts unpack and build in `/build`, which
`_run_kernel_podman` makes an anonymous volume: a plain directory in
podman's storage, removed with the container (`podman rm --volumes` when
ltvm is interrupted).  It must not be in the container's own layer.
Rootless podman on Ubuntu (Sookie) mounts that with fuse-overlayfs, one
process that serves every open and stat of the build, so -j28 kept 8
CPUs busy and compiled 218 files a minute; on a volume it kept 26 busy
and compiled about 550.  `podman info` shows `Native Overlay Diff:
false` on such a host.

## Ownership of the build's files

The container's tar and `rsync -a` run as container root and keep a
source tarball's owners, so the Ubuntu trees' files (uid 2001 in the
tarball) landed in build-tree/ as one of the user's subuids, which the
user cannot delete.  `_run_kernel_podman` therefore hands them back
after every build, failed ones included, and `target clean` and `ltvm
clean` do the same when a removal is refused
(`podman_run.reclaim_ownership`, `podman_run.rmtree`).  This is done in
Python rather than in the inner scripts, whose bytes are in every
kernel's hash.

## Lustre/Kernel Compatibility Gate

`ltvm` checks Lustre tree compatibility with the target's
`lustre.mode` (`server_ldiskfs` / `server_zfs` / `client`)
before any Lustre-involving build.

```bash
ltvm target validate rocky9 --lustre-tree ~/lustre-release
# Exit: 0 compatible (or warning), 1 refused, 2 could not tell

# Bypass a refusal (not hard errors):
ltvm build all rocky9 --lustre-tree ~/lustre-release --force-compat
```

A server series comes from `which_patch` when it is listed there.
Otherwise it is chosen the way Lustre's configure chooses it: by
version for vanilla and Debian kernels (`vanilla_ldiskfs_series`;
configure has no Debian case), by base
version and ABI for Ubuntu ones (`ubuntu_ldiskfs_series`), by
filename for the rest.  When a kernel build-tree exists, the series is
then applied in order to a scratch copy of the files it touches, as
the ldiskfs build stages them -- each patch on top of the ones before,
with GNU patch, because BSD patch rejects hunks GNU patch's fuzz takes.
A host with no GNU patch (stock macOS) skips that step and says so.

## Ubuntu servers

This is `ubuntu2604-server`.  configure treats a kernel as Ubuntu's only
when its utsrelease.h defines `UTS_UBUNTU_RELEASE_ABI`, which Ubuntu's
packaging writes and a kbuild from linux-source does not, and reads the
ABI from the release's second field.  So the target pins the exact
source upload (`kernel_deb_source: linux-source-7.0.0=7.0.0-14.14`),
sets `CONFIG_LOCALVERSION="-14-lustre"`, and
`kernel_build._mark_ubuntu_abi` adds the line to the build-tree.  Miss
either and Lustre quietly builds the vanilla `ldiskfs-7.0-ml` series
instead.  The kernel is defconfig plus ubuntu2604's options plus the
target's own.  It needs `CONFIG_KPROBES`, without which every Lustre
module fails to load with -EOPNOTSUPP (libcfs finds
`kallsyms_lookup_name` through a kprobe); the shared overlay sets it for
every target, since arm64's defconfig leaves it off.

## Debian's kernel config

This is `debian13`.  The container stages Debian's own config for both
arches, from the linux-image packages of the upload the source is pinned
to, in `$KERNEL_DEB_CONFIG_DIR` (`config-amd64`, `config-arm64`);
`kernel-build-inner-deb.sh` starts from `config-<deb arch>` there
instead of defconfig.  Containers that do not stage one (the Ubuntu
targets) keep defconfig.

## SLES kernels

This is `opensuse156`.  A target with `kernel_suse_source` (the GitHub
organisation) builds a SLES kernel from SUSE's own release tags, not an
SRPM: `kernel_build._build_kernel_suse` reads the version
(`lnxmaj`+`lnxmin`, "6.4.0") and release from Lustre's SLES `.target` (a
kernels.available `srpm_version: <version>-<release>` picks another tag)
and downloads `rpm-<version>-<release>` from SUSE/kernel, the expanded
source, and that tag's `config/<arch>/default` from SUSE/kernel-source.
The expanded tree matched applying the tag's `series.conf` to the
vanilla tarball, except one drm CI text file (checked 2026-10-13).  It
saves applying 60,000 patches: one `patch` process each takes most of an
hour, and one `patch` run for all of them loses a file that a revert
deletes and a later patch recreates. `CONFIG_SUSE_KERNEL` is what makes
Lustre's configure take it for SUSE's (and install modules under
`updates/`).  The kernel is named `6.4.0-<release>_lustre-default`.  No
module carries SUSE's "supported" mark, so the image sets
`allow_unsupported_modules 1`, as SLES sites running Lustre do.  The
userspace is Leap 15.6 (`os_family: suse`, zypper; systemd runs
`/etc/init.d/boot.local`, not `/etc/rc.local`). SUSE paths stay in
`targets/opensuse156/` (`setup-suse.sh` replaces
`common/setup-kdump.sh`) so no other target's image hash moves.  The
build container points `CONFIG_SITE` at SUSE's site-config, the
counterpart of EL's `/usr/share/config.site`, so Lustre installs under
`/usr/lib64` there too, the path SLES's own Lustre packages use.

## SLES 16

SLES 16 (`opensuse160`, kernel `6.12-sles16.0`, client, x86_64 only) is
the same build on a Leap 16.0 userspace, which differs from 15.6 in ways
kept inside `targets/opensuse160/`: the kernel is built with GCC 13
(`GCC_VERSION` in SUSE's rpm/config.sh; Leap 16's gcc is 15), linked
first on the container's PATH; site-config's file is
`<arch>-pc-linux-gnu`; there is no rc-local generator, so the image has
an `ltvm-rc-local.service`; PAM's and sudo's files live in
/usr/lib/pam.d and /usr/etc, so `setup-ssh.sh` gets /etc copies; and
Whamcloud's sles16 e2fsprogs RPMs carry /lib64 and /sbin links that
collide on the merged /usr, so the target installs them with `rpm
--excludepath` through its own `install-e2fsprogs-wc.sh`.  Its kernel
installs modules under the container kmod's `/usr/lib/modules`, which
`_move_usr_lib_modules` puts back at `modules/lib/modules`.
