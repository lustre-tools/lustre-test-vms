# ZFS

Read this before changing `zfs_build.py`, `zfs-build-inner.sh`,
`dkms_build.py`, `dkms-build-inner.sh`, the ZFS parts of `deploy.py`
(MMP, the ARC cap), or `--zfs`, `--zfs-version`, `--zfs-source`,
`--dkms` and `--zfs-arc-max` anywhere.

ZFS is a per-build option, not a property of a target.  It
is entirely out-of-tree, so it sits between the kernel and
Lustre: it *reads* the kernel build-tree and changes
nothing about it, and it is installed into a VM at deploy
time rather than baked into the image.  Nothing about a
target's container, kernel or image artifacts depends on
it -- which is what lets it be a flag.

```bash
ltvm build zfs rocky9                                  # standalone
ltvm build lustre rocky9 --lustre-tree ~/lustre-release --zfs
ltvm deploy-lustre co1-zfs --lustre-tree ~/lustre-release --zfs --mount
ltvm cluster deploy co2 --build ~/lustre-release --zfs --mount
```

`--zfs` on a **build** means "build the ZFS OSD".  The
result has *both* backends: `--enable-server --with-zfs`
produces osd-ldiskfs and osd-zfs from one build, and
`FSTYPE` picks between them at test time.

`--zfs` on a **deploy** additionally means "run this VM on
ZFS", so it implies `--fstype zfs`.  Pass `--fstype
ldiskfs` alongside it to stage ZFS on a VM you want to
keep running ldiskfs.  `--fstype` writes the setting into
the VM's `cfg/local.sh`, which is what `llmount.sh`,
`auster` and a bare `sanity.sh` all read, as
`FSTYPE=${_ltvm_env_FSTYPE:-zfs}`: FSTYPE in the
environment still picks the backend, as it does for the
counts.

For ZFS the test framework takes `MDSDEV*`/`OSTDEV*` as
the **vdevs** to build pools on and derives the dataset
names itself (`$FSNAME-mdt1/mdt1`), so the `/dev/vd*`
mapping deploy already writes is what ZFS wants too --
nothing else in cfg/local.sh changes.

## MMP on a deployed VM

A ZFS deploy also writes `/etc/modprobe.d/ltvm-zfs-mmp.conf`
(`zfs_multihost_fail_intervals=0`) and sets the loaded module's
parameter to match (`deploy.configure_zfs_mmp`).  mkfs.lustre turns
multihost on for every pool, and a guest stalled ten MMP intervals by
host load had its pool suspended and, with failmode=panic, panicked.
The setting keeps the MMP writes and import check and drops only the
suspend.

## The ARC cap

A ZFS deploy also caps the ARC (`deploy.configure_zfs_arc`), in
`/etc/modprobe.d/ltvm-zfs-arc.conf` and on the loaded module.  ZFS's own
`zfs_arc_max` on Linux is 5/8 of memory or all but 1 GiB, whichever is
more, and a VM running the client and every server on ZFS ran out of
memory under it.  `auto`, the default, is a quarter of the guest's
MemTotal with a 640 MiB floor, and no cap where that would not be under
ZFS's own (`zfs_arc_max_bytes`).  MemTotal rather than `-m`, because the
kernel's own memory and, under `--kdump`, the crash kernel's reserve
(512 MiB from 2 GiB up) come out of it: a 2048 MiB VM has 1958 MiB, 1448
with kdump.  Either way its cap is the 640 MiB floor. The floor is there
because a transaction whose memory reservation is larger than the ARC
target is never assigned: the MDT thread retries forever.  Unlinking a
2000-stripe file (sanity 27Cd) reserves 504 MiB and hung a 2048 MiB VM
capped at 362 MiB; a value under the floor warns. `--zfs-arc-max` on
`deploy-lustre` and `cluster deploy`, else `LTVM_ZFS_ARC_MAX`, takes
`auto`, `off` (removes ltvm's file; the loaded module keeps its cap
until it is reloaded), a size (`768M`, `1G`; a bare number is MiB) or a
share (`30%`).  A value ZFS would ignore (under 64 MiB, or not under
MemTotal) fails the deploy.  `suite queue` takes it as
`--deploy-opt=--zfs-arc-max=N` and `--cluster-deploy-opt=...`, or from
the environment, which its deploys inherit.

## Version

`--zfs-version VER` (implies `--zfs`) overrides the
target's `zfs.version` in targets.yaml, which in turn
overrides `DEFAULT_ZFS_VERSION` in
[ltvm_pkg/zfs_build.py](../../ltvm_pkg/zfs_build.py).  Release
tarballs come from openzfs/zfs and cache globally under
`artifacts/cache/zfs/`.  That cache is group-writable on a
shared host, so every tarball is checked against a sha256
before use -- on download, on a cache hit, and again from the
same open file as it is unpacked.  The sums are pinned in
`_PINNED_SHA256` (from the release assets' published digests);
**add one there when a target moves to a new ZFS version**.  An
unpinned version takes its sum from the release's
`zfs-<ver>.sha256.asc` and keeps it in the user's own cache.

rocky8 pins 2.3.4 rather than 2.4.4: 2.4 dropped support
for the 4.18 EL8 kernel.

`--zfs-source DIR` (on `build zfs`, `build lustre`, `build
all`, `deploy-lustre`, `cluster deploy`; implies `--zfs`)
builds an OpenZFS tree of the user's instead of a release, for
a fix no release has yet.  Its version is
`zfs_build.source_label()`: the tree's META version and a
digest of its files (in a git checkout, what git would commit,
so build output left in the tree does not count), e.g.
`2.4.99-src-1a2b3c4d5e6f`.  The files are copied into the
artifact's `src/`, `./autogen.sh` runs first when there is no
`configure` (outside zfs-build-inner.sh, whose bytes are in
every ZFS artifact's input hash), and meta.json records
`zfs_source`.  Everything after that -- the Lustre build's
`zfs_dir`, deploy's `find_zfs_staging` -- is the release path
unchanged.

## DKMS

`--dkms` (on `build lustre`, `deploy-lustre`, `cluster
deploy`; implies `--zfs` for a server build) ships modules
that dkms built from the packages Autotest's full-zfs-dkms
installs: zfs-dkms and lustre-all-dkms, or lustre-client-dkms
for a client-only build.  It is a second step after the
ordinary Lustre build
([ltvm_pkg/dkms_build.py](../../ltvm_pkg/dkms_build.py),
dkms-build-inner.sh): the packages are made from the same
sources, dkms builds them for the target's kernel in the
build container, and the modules replace the staged ones by
name.  Userspace and the test modules stay the ordinary
build's.  ZFS's DKMS modules go into the Lustre staging,
which a deploy streams after the ZFS artifact, so that
artifact is not changed.  The staging meta records the
packages under `dkms`, and a deploy prints them.

The staged build decides what a deploy ships, as with ZFS: a
suite queue on a tree built with `ltvm build lustre --dkms`
runs the DKMS modules.  A deploy that has to rebuild (an
edited source) goes back to the ordinary modules unless it
has `--dkms` itself.  Every DKMS module is shipped; on
Autotest's nodes the ones kmod-lustre already installed stay.
A rocky8 build took 15 minutes at 12 jobs, against 2 to 5
without `--dkms`.  Not covered: installing the packages on
a node (their dependencies and scriptlets, and dkms's
autoinstall at boot), and Debian's DKMS packages.

## Artifact

`kernels/<kver>/zfs/<version>/` holds `src/` (configured
and built in place, for Lustre's `--with-zfs`) and
`staging/` (a `make install DESTDIR=` tree, for
deploy-lustre to stream into a VM).  It is keyed on the
kernel's release string **and** the kernel artifact's
`input_hash`, because zfs.ko links against Module.symvers
-- which moves when a kernel patch changes without
kernel.release changing.  A kernel rebuilt by another build generation
keeps its `input_hash`; `kernel_fit.mismatch` sees that
([artifacts.md](artifacts.md), "Whether a module fits its kernel").
Deploy refuses a ZFS that it rejects, such as one left behind by a fetch
of another build of the kernel.

The ZFS a VM receives is never chosen by the command line:
`build lustre` records the version and the artifact directory
(`zfs_dir`) in the staging meta and deploy ships exactly that
one, since osd_zfs.ko is linked against one specific ZFS build.
A fetched Lustre snapshot records the directory on the host that
published it, which `read_staging_meta` leaves out, so deploy takes the
ZFS that the release put beside the kernel.

### Shared artifacts on a multi-user host

Where a ZFS is built, and when a shared one is used, is `ModuleDir`'s to
decide ([artifacts.md](artifacts.md), "Modules built for a kernel").  The
kernel artifact's owner builds into `zfs/<version>/` there.  Anyone else
builds into `~/.cache/ltvm/zfs/<target>/<arch>/<kver>/<version>/`, and
downloads the tarball to `~/.cache/ltvm/cache/zfs/` when the shared cache
is not writable.  So the owner saves every user the build (1-5 minutes)
and its ~900 MB (700 MB `src/`, 180 MB `staging/`) by building it once as
the account that owns the artifacts: `ltvm build zfs <target> --kernel
<k>`.

A shared ZFS that others could write is used by its owner again once its
modes are closed.  The other kinds are built anew then.

Deploy ships the ZFS dir the Lustre staging recorded, and fails
naming it when that dir has no complete build (no `meta.json`,
another version, no zfs.ko) rather than substitute another.

Per-user builds, ZFS and the other kinds, are never pruned with
their kernel: `ltvm clean --user-zfs` previews those whose kernel
is gone from artifacts (~900 MB for a ZFS) and `--apply` removes
them.  It only touches the user's own cache.

Both rhel and debian build containers work; the inner
script picks dnf or apt for its extra build deps and takes
the library directory from `rpm --eval %{_libdir}` or the
Debian multiarch triplet, which is where the VM's ldconfig
will look for libzfs.  Any other os_family is refused up
front rather than inside the container.

`ltvm build zfs` works on a **client** target too -- ZFS is
a filesystem, not a server component.  What a client target
cannot do is `--with-zfs`, which needs `--enable-server` to
have an OSD to build; nothing in ltvm consumes a ZFS
artifact built for a client target, so it is only useful if
you are going to install it yourself.

Built per (target, arch, kernel, version):

| target | kernel | ZFS |
|---|---|---|
| rocky8 | 4.18 | 2.3.4 |
| rocky9 | 5.14 | 2.4.4, 2.3.4 |
| rocky10 | 6.12 | 2.4.4 |
| ubuntu2404 | 6.8 | 2.4.4 |

## Publishing

`ltvm target publish` emits a `zfs` asset only when the
Lustre being published was itself built with ZFS.  It
carries `staging/` and not `src/`: staging is what a
fetcher installs into a VM (~48 MB compressed), while
`src/` is only needed to *build* Lustre `--with-zfs`, adds
~180 MB, and `ltvm build zfs` reproduces it in well under
two minutes.  A fetched ZFS therefore reads as stale to
`ltvm build zfs`, which is correct -- it has no source to
configure against.

The kernel asset excludes `zfs/` for the same reason it
excludes `mofed-kmods/`: a fetcher who never passes
`--zfs` should not pay for it.
