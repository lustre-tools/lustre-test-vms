# Targets, package lists, images and variants

Read this before changing `targets/targets.yaml`, a Dockerfile or
anything under `targets/`, `target_config.py`'s registry, or
`image_build.py` and `mofed_kmod_build.py`; and before adding a target,
a kernel or a variant. Kernel sources and config are in
[kernel-builds.md](kernel-builds.md), and almost every file here is in
an input hash ([artifacts.md](artifacts.md)).

## Target configuration

Targets live in [targets/targets.yaml](../../targets/targets.yaml).
Per-target keys:

| Key | Example | Description |
|---|---|---|
| os_family | rhel | Package manager family |
| os_name / os_version | rocky / 9.7 | Distro + version |
| container_image | rockylinux:9 | Build-container base |
| lustre.mode | server_ldiskfs | Compat gate mode |
| zfs.version | 2.4.4 | ZFS release `--zfs` builds (does not enable it) |
| kernels.default | 5.14-rhel9.9 | Default kernel |
| kernels.available | [5.14-rhel9.9, ...] | Buildable kernels |
| kernels.config | {CONFIG_XEN_PVH: y} | Per-target config overrides (null whites out a shared entry) |
| kernels.arch_config | {aarch64: {CONFIG_NFP: n}} | Overrides for one arch's kernel, on top of kernels.config; moves only that arch's kernel hash |
| variants | {mofed-24: {...}} | Optional add-on variants |

## Local targets

A target that only some hosts or users need lives outside the checkout,
so it is not an uncommitted edit that `git pull` and `ltvm update` stop
on (`target_config.local_target_dirs`).  Two layers, each a directory
holding a `targets.yaml` with a `targets:` mapping and a `<name>/`
directory per target, laid out as in `targets/`:

- the host's: `[targets] local = /etc/ltvm/targets.d` in
  `/etc/ltvm.conf`, for every user;
- the user's: `LTVM_LOCAL_TARGETS`, else `$XDG_CONFIG_HOME/ltvm/targets.d`
  (`~/.config`) when it exists.  It wins a name both define, and an
  empty `LTVM_LOCAL_TARGETS` turns it off.

`_load_registry` merges them in and records each one's directory under
`LOCAL_DIRS_KEY`, which is all `TargetConfig.target_dir` reads, so every
command sees them.  A local entry may only add a target: one that names
a checkout target is ignored with a warning.  The build context is still
`targets/`, so a local target's Dockerfiles COPY from `common/` and the
checkout's target directories (as rocky10-16k's reads rocky10's package
lists), not from their own directory.  Its input hashes do not depend on
where it lives, so moving a target out of the checkout leaves what it
built current.  Artifacts are keyed by name only: a user's override of
a host target builds into the same shared `artifacts/<name>/`, and the
two definitions rebuild over each other, so give an override its own
name unless it replaces the host's for everyone using that tree.  On
macOS the directories must be ones the podman machine mounts (under
`/Users`).

## Package lists

Shared in `targets/common/`:
`packages-base.txt` (every image),
`packages-server.txt` (every image, client-mode targets included),
`packages-test.txt`, `packages-debug.txt`,
`packages-dev.txt` (build container only).
Per-target `packages-os.txt` adds OS-specific packages.
Non-RHEL targets add `package-map.txt` to translate names.

Format: one package per line, `#` comments, blanks OK.

## /etc/hosts

The Debian and Ubuntu base images have no `/etc/hosts`, or an empty
one, so their `image.Dockerfile` COPYs `targets/common/hosts` over it.
Rocky and openSUSE bases ship a real one, which is kept.  The first ssh
of `vm create`/`vm start`, and a cluster deploy, write the same lines
into a guest whose file is missing or empty (images built before this).

## Adding a New Target OS

1. Add a `targets.yaml` entry (required keys above).
2. Create `targets/<name>/` with `container.Dockerfile`,
   `image.Dockerfile`, `packages-os.txt`.  A target that differs from
   another in targets.yaml alone has symlinks to the other's two
   Dockerfiles and nothing else (rocky10-16k).
3. `package-map.txt` if non-RHEL.
4. `ltvm build all <name> --lustre-tree <path>`.
5. Add its container, kernel and image to `GOLDEN` in
   `tests/test_input_hash_stability.py`; nothing fails without them, and
   nothing then guards the target's hashes.

For a new kernel minor on an **existing** OS, just add
the short name to `kernels.available` (which makes nothing
already built stale) -- no Dockerfile
changes needed as long as the Lustre tree has the
`.target` / `.series` / `.config` for it.

## Variants

A target may declare `variants:` in `targets.yaml` --
overlay Dockerfiles (under `targets/<name>/variants/`)
that layer on top of the base container/image, pinned
to a specific kernel.  See rocky9's `mofed-24` for the
canonical example: an overlay container/image pair plus
a kernel pin and `params:` consumed by the Dockerfile.

rocky8's and rocky9's `selinux` variant is image only, one overlay for
both (`targets/common/selinux.image.Dockerfile`): the targeted policy,
setools-console and `SELINUX=enforcing`.  An image whose
`/etc/selinux/config` turns SELinux on is labelled when it is built
(`image_build._selinux_labels`): a `podman run` of the finished image
looks up every path's label in its own policy, as restorecon would,
and a script under the extract's fakeroot sets them (fakeroot keeps
`security.selinux` for mke2fs -d to write) and removes `/.autorelabel`.
A relabel at first boot took 8 minutes on a loaded host, on every VM.
Images without SELinux get an empty map and are built as before.  The
macOS build runs in a container and is not labelled, so it keeps
`/.autorelabel` and its first boot relabels and reboots, with a
drop-in that prints to the console every 20 s so create's ssh wait
sees it still booting.  The overlay adds no
policy module: the stock policy does not let unconfined_r change to
user_r or guest_r, so sanity-selinux test_4 skips, as in Autotest.  An
image-only variant builds Lustre in the base container and shares its
staging (`container_variant_for`), so a cluster that mixes it with base
nodes builds Lustre once.

## Image

Built as a container via podman, exported to ext4 with `mke2fs -d` under
fakeroot (rootless).  Installs `packages-{base,server,test,debug}.txt` +
`packages-os.txt`, source-built tools (IOR, mdtest, iozone, pjdfstest,
FlameGraph, drgn), Whamcloud's e2fsprogs, passwordless root SSH, serial
console autologin, kdump pre-configured (vmlinuz + initramfs baked in at
build time; used only by a VM booted with `--kdump`, see
[vm-lifecycle.md](vm-lifecycle.md), Crash dumps).  No kernel inside the
image -- QEMU passes it via `-kernel`.

### e2fsprogs

e2fsprogs is the Whamcloud ("-wc") release CI runs, at the one tag
`DEFAULT_E2FS_TAG` in `targets/common/build-e2fsprogs.sh` pins for the
build containers and images alike.  EL and SUSE images install
Whamcloud's own packages for it from downloads.whamcloud.com
(`install-e2fsprogs-wc.sh`), the ones Autotest installs, so `rpm -q
e2fsprogs` names it and a distro update cannot put the distro's back.
Whamcloud publishes them for EL 8, 9 and 10 (x86_64, aarch64) and SLES
15 SP4 to SP7 and 16 (x86_64; Leap 15.N takes SLES 15 SPN's); an image
with none (Debian, Ubuntu, Leap on aarch64) builds the same tag from
source.  Build containers still build it from source, for the headers
Lustre's ldiskfs build compiles against.  Bumping the tag moves every
container and image hash, not the kernels'.  Its MMP wait matters:
1.47.3-wc3 and later wait about 2 s on a cleanly unmounted target where
earlier ones waited about 11 s (LU-19784), which every test that
remounts an MMP target pays.

### The shmrdma and p2pmem guest drivers

The shmrdma guest driver (`shmrdma/kmod/`) is built per kernel in the
build container (`ltvm_pkg/shmrdma.py`; for a cross-arch image it is
cross-compiled there with `ARCH=`/`CROSS_COMPILE=`, against an overlay
of the tree given host programs by `cross-host-tools.sh` as for Lustre's
cross builds ([lustre-build.md](lustre-build.md)); cached under
`kernels/<k>/shmrdma/`, or `~/.cache/ltvm/shmrdma/` for a user who does
not own the kernel, by ZFS's ownership rules, [zfs.md](zfs.md)) and
copied into `/lib/modules/<kver>/extra/` in the final stage; its sources
are an image hash input (not for a MOFED variant, which never carries
it).  A kernel it does not build for gets an image without it
(`shmrdma_kmod: false` in meta.json), which `create --shmrdma` refuses;
so does an image that installs MOFED's kmods, which replace the ib_core
the module is built against.  meta.json's `shmrdma_kmod_images` says
which versioned image files have it, and a fetch carries the old entries
over; a VM records its own file's answer as `SHMRDMA_KMOD` in its
`.info` at create, which start and `vm set --shmrdma` check (an older VM
adopts a yes from the meta).  docs/SHMRDMA.md covers the daemon and the
device. `ltvm_p2pmem.ko`, the driver for `--p2pmem`'s ivshmem device, is
built in the same run where the kernel has `CONFIG_PCI_P2PDMA` (the
Makefile reads autoconf.h, since kbuild leaves CONFIG_* unset for M=
builds on EL10 and 6.13+) and baked beside it; meta.json's `p2pmem_kmod`
says whether the image has it.

### What an ssh command into a guest costs

On a cluster the framework sends every remote command as a new pdsh ssh,
so the image keeps that path short (`setup-ssh.sh`): the EL profile.d
scripts that `bash -c` would source for nothing (environment-modules'
tclsh, scl-init, debuginfod, which2, the colour aliases) are gone,
sshd's PAM session stack has no pam_systemd, and `/usr/local/bin/ssh`
shares one connection per node (ControlMaster), started from `/` because
a master keeps its working directory and would hold a Lustre mount busy.
It leaves interactive use and callers with their own `Control*` options
alone.  After boot `_seed_kdump_boot` also keeps journald's info
messages off the serial console with a drop-in under /run, so the next
boot still shows its progress; `ltvm-power on` puts it back after a
power cycle, and `ltvm-power off` closes the node's shared connection.
On a two-node replay-single slice the four cut host CPU from 184 to 62
CPU-s and wall time from 264 to 150 s.
