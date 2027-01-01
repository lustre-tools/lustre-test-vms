# Artifacts: input hashes, image and kernel files, the fetch lock

Read this before changing how staleness is decided or stored
(`target_config.py`, `meta_schema.py`, `ltvm build status`), how image
or kernel files are written, named or replaced (`image_store.py`,
`kernel_store.py`), what `ltvm target fetch` installs (`cli/fetch.py`),
or the lock it shares with builds (`artifact_lock.py`).  Pruning and hot
and cold storage are in
[storage-and-pruning.md](storage-and-pruning.md).

Four cacheable artifacts per (target, arch, variant):
**build container**, **kernel**, **VM base image**, and
**Lustre staging** (userland + modules per kernel,
written into the Lustre tree's `.ltvm-staging/`).  The
first three each track an `input_hash` in their
`meta.json`; `ltvm build status` reports staleness, and
`--why` names the input that moved.
Images are keyed per-kernel (so multiple kernel minors
can coexist).

## input_hash is load-bearing -- do not perturb it

`input_hash` *is* the staleness decision, so producing a
different value for unchanged inputs invalidates every
artifact on every machine at once, costing a kernel rebuild
per target.  Nothing warns you; builds just start running.

`TargetConfig._hash_parts` feeds the bytes through
`_HashParts`, which records them under labels while
concatenating them unchanged -- so `input_hash()` (the
digest) and `input_components()` (the per-input digests
`--why` diffs, also stored in `meta.json`) come from one
code path.  Keep it that way: an explanation that disagrees
with the rebuild decision is worse than none.

[tests/test_input_hash_stability.py](../../tests/test_input_hash_stability.py)
pins the digest for every target and artifact.  If it fails,
assume you changed the hash by accident.  When the change is
deliberate, update the goldens in the same commit -- that
test failing is the one signal anybody gets before the
rebuilds start.

An artifact's hash has only what its build reads of the target's
`kernels` block: a kernel's has that kernel's own entry and the config
settings, a container's and an image's have nothing of it (an image
follows its kernel through the kernel's recorded hash).  So declaring a
kernel makes nothing stale, and a new `srpm_version` only that kernel
and then its images.

When it is the composition that changes, not an input, nothing has to
be rebuilt: add a scheme (`HASH_SCHEME` in `target_config.py`) and keep
the old one in `_hash_parts`.  meta.json records the scheme that made
its hash (`hash_scheme`, 1 when absent), and staleness, `--why` and
publish check it by that one.  Release keys follow the newest scheme
only, so each moves once.  Scheme 1, from before the `kernels` block was
left out, can go with the next change that makes everything stale
anyway.  An ltvm from before scheme 2 that shares the artifacts dir
reads what this one built as stale.

Three cases `--why` answers honestly rather than
plausibly, all worth preserving: an artifact built before
the per-input digests existed reports the cause as unknown
(not "nothing changed"); the kernel's `lustre-tree-inputs`
component is never blamed, because `build status` has no
Lustre tree to recompute it from (a kernel is "stale" there when
another of its inputs moved, and unknown otherwise); and a hash that
moved with no component accounting for it says exactly that.

## Build commands

```bash
ltvm build container rocky9
ltvm build kernel rocky9 --lustre-tree ~/lustre-release
ltvm build image rocky9                          # default kernel
ltvm build image rocky9 --kernel 5.14-rhel9.5    # specific kernel
ltvm build all rocky9 --lustre-tree ~/lustre-release  # stale only
ltvm build all rocky9 --lustre-tree ~/lustre-release --force  # everything
ltvm build mofed-kmods rocky9 --variant mofed-24 # MOFED kmods per variant
```

## Whether a module fits its kernel

A kernel that is rebuilt keeps its directory and its release string, so
a module built against it earlier is checked by what its build recorded
of the kernel.  `kernel_fit.mismatch` is the only check.  ZFS, MOFED
kmods, kfabric and shmrdma.ko go through it, when they are built and, for
ZFS, when it is deployed.  So does Lustre, by
`kernel_fit.staging_mismatch`: in `deploy-lustre`, `build image
--with-lustre`, the snapshot for a release, `build release` and publish.  A new kind of module calls it too, with
`**kernel_fit.marks(kdir)` in its meta.json.  Do not compare these
fields anywhere else (`tests/test_kernel_fit.py` fails on it).
ltvm_timewarp.ko needs no check: its directory in the user's cache is
named after the same record, so two builds of a kernel have one each.

An artifact from an ltvm that recorded less stays in use unless what it
does record, or its age, shows that it does not fit:

- a Lustre staging without `kernel_config_sha256` or
  `kernel_vmlinux_id` is judged by its Module.symvers digest.  Only a
  deploy asks for all three (`strict`), since it builds a staging again
  at once;
- shmrdma.ko recorded no mark of the kernel at all.  One without it is
  rebuilt only when it is older than the kernel's `built_at`;
- ltvm_timewarp.ko had no record, and its name does not tell two builds
  of a kernel apart.  Nothing shows that an old one fits, so it is
  compiled once more, which takes seconds;
- ZFS and MOFED kmods without the kernel's build generation fit only a
  kernel that has none either, as before.

## Modules built for a kernel

ZFS, MOFED's kmods, kfabric and shmrdma.ko are built for one build of one
kernel and kept beside it, or in the cache of a user who may not build
there:

    artifacts/<target>/<arch>/kernels/<kver>/<kind>/...
    $XDG_CACHE_HOME/ltvm/<kind>/<target>/<arch>/<kver>/...

Each has a `module_dir.ModuleDir`, which finds an up to date build or
makes one.  `module_build.run` is the container of each
([lustre-build.md](lustre-build.md)).  A new kind goes through both
(`tests/test_module_dir.py` fails on one that does not), and into
`module_dir.KINDS`, which `ltvm clean --user-zfs` goes through.

- Only the kernel artifact's owner (or root) builds into it, and only
  over a directory it owns.  Ownership decides, not access(): a default
  ACL can make the directory group-writable, and a group member who built
  there would own what every other user loads.  Root builds into its own
  cache when the directory of the kind is a link or some third user's.
- A shared build is used only when it is complete, fits the kernel,
  belongs to the kernel directory's owner, and is writable to nobody that
  the kernel directory is not.  Otherwise it is ignored with a warning
  and the user's own is built.  MOFED's kmods are not checked for owner
  and modes, because an older ltvm gave those that root built to the user
  who ran sudo.
- After a build, a failed one included, `make_trusted` drops the
  group/other write bits that the kernel directory lacks, and gives what
  root made to the kernel directory's owner, the lock and the directories
  above included.  It does this under the build's lock and for that build
  only, since another version may be building beside it.  A file of any
  other owner, or with a second hard link, is left as it is, so a build
  with one in it is replaced.  A build that an older ltvm left to root is
  handed over the same way, without compiling it again.
- Builds into one directory wait for each other on `.<name>.lock` beside
  it.  `meta.json` is written last, and a build removes the old one
  (`unfinish`) before it changes the files.

## Image files are never replaced

A VM's root disk is a qcow2 overlay backed by an image file
*by path*, holding only the blocks the VM wrote.  Renaming a
rebuilt image over that path left running VMs fine (QEMU
holds the old inode) and every stopped one booting its blocks
over a different filesystem: "No working init found".  So
([ltvm_pkg/image_store.py](../../ltvm_pkg/image_store.py)):

- Each build, and each fetch, lands as
  `base-<UTC stamp>-<hex>.ext4`; `current.ext4`, a relative
  symlink beside it, names the one new VMs get, and is
  swapped atomically.  `current_image(dir)` is the only way
  to find "the image" -- status, export, publish, doctor and
  create all go through it.
- `create` hands qemu-img the **resolved** versioned file
  (and resolves a symlinked `--image`), so no later build can
  move an overlay's base.
- `base.ext4` is the legacy name, the plain file pre-scheme
  overlays name.  Nothing writes it again: it is current only
  in a directory with no `current.ext4`.  Do not turn it into
  a symlink or a pointer -- old overlays would follow it.
- Publish still ships the current image as `base.ext4`
  (tar `-h` through a tree of symlinks), so the release
  format is unchanged; fetch extracts the image asset into a
  staging dir and installs it versioned.
- `create` records the image's `size:mtime_ns` as `IMAGE_ID`
  in the `.info`; `launch_qemu` reads the backing file from
  the overlay's qcow2 header and refuses to boot when it is
  gone or its identity moved.  A VM without `IMAGE_ID` is
  warned about when the image's mtime/ctime is after its
  `CREATED`, and otherwise adopts the record.
- `ltvm clean` removes image files that are neither current
  nor any overlay's backing file (qcow2 headers in
  `overlays/`, plus every `.info`'s `IMAGE`), and keeps an
  orphan image dir that one still uses -- `--force`
  included.  One overlay whose backing file it cannot read
  keeps every image.

## Kernel files are never overwritten

A kernel dir is keyed on kernel.release, so a rebuild whose
inputs moved without moving the release (the 2026-11-16
config overlay change) lands in the same dir, and the inner
script's `cp ... /output/vmlinuz` wrote through the old
inode.  Every VM created earlier then booted the new kernel
over the modules its image carries: "disagrees about version
of symbol module_layout", `modprobe lnet`: Exec format error.
31 VMs broke at once, and start and doctor said nothing
([ltvm_pkg/kernel_store.py](../../ltvm_pkg/kernel_store.py)):

- Each build's and each fetch's vmlinuz is also hard-linked
  as `vmlinuz-<UTC stamp>-<hex>` (a copy with the same
  size:mtime where links fail).  `vmlinuz` stays a real
  file naming the current one, so image builds, export,
  kdump seeding and an older ltvm read it unchanged.
- `kernel_store.replacing(kdir)` wraps every kernel build's
  podman run and the kernel asset's untar.  It takes the
  name `vmlinuz` off the inode first (a legacy `vmlinuz`
  with no versioned link is renamed to one), so the write
  makes a new file; afterwards it links the new one and
  prunes versioned files no VM uses, and a failed run puts
  the previous one back.  The inner scripts are untouched:
  their bytes are in every kernel's hash.
- `current_kernel(dir)` is how create finds "the kernel"
  (`resolve_os_artifacts`): the versioned file, so `KERNEL`
  names one no rebuild moves, with its `size:mtime_ns` as
  `KERNEL_ID`.
- `launch_qemu` refuses a VM whose kernel is gone or whose
  identity moved (`check_kernel`), naming the fixes:
  recreate, or `ltvm vm set <vm> --current-kernel` and copy
  the new modules in.  When a versioned file with the
  recorded identity is still there -- a VM that adopted the
  record on a legacy `vmlinuz` -- it is repointed there
  instead.  No `KERNEL_ID`: warned when the kernel changed
  after `CREATED`, otherwise adopted, with the versioned
  name.  `ltvm doctor` reports the same VMs
  (`kernel_problem`, read-only).
- Publish excludes `vmlinuz-*` from the kernel asset, which
  carries the current kernel as `vmlinuz` as it always has:
  no schema change.
- `ltvm clean` offers superseded versioned files in the
  kernel dirs it keeps (`kernel-file`), never one a VM's
  `KERNEL` names or whose identity a `KERNEL_ID` records;
  an `.info` this ltvm cannot load is read raw for those
  keys.  `fetch --replace` removes the whole dir, as it does
  the image dir, and is refused while a VM uses either
  ([storage-and-pruning.md](storage-and-pruning.md), "What uses
  an image or a kernel").

## The lock between fetch and everything that uses artifacts

What `ltvm target fetch` replaces has a lock of its own,
`artifacts/.use-<target>-<arch>.lock`
([ltvm_pkg/artifact_lock.py](../../ltvm_pkg/artifact_lock.py), which
also gives the order of all these locks).  Fetch downloads and unpacks
everything and loads the container first, then holds it exclusive while
it tags the container, renames aside what `--replace` replaces and
installs the files, so until then the old release is whole. What it
renamed aside it deletes after the lock; the next fetch removes what an
interrupted delete left.  (An archive saved by name moves the tag as it
loads, so that one loads under the lock, with a time limit.)  Whatever
reads or builds into `artifacts/<target>/<arch>` holds it shared: the
kernel, ZFS, MOFED, kfabric, Lustre, image and container builds (`build
all` from its first step to its last, `build release` per target and
kernel), `make install`, the timewarp module build, publish until it has
packed, export, a deploy that streams a bundled Lustre or a ZFS, and
`create` from choosing the kernel until the VM's record names it.  A new
command that does either must take it (`using`, or `@uses_artifacts`).
Shared holders do not hold each other off, so it is no protection
between two builds.  A fetch can wait an hour for a kernel build; it
names the holder and says so again every five minutes.

The commands that move or remove artifacts hold it exclusive too, and
hold off a fetch from its start, since that unpacks in the same
directory.  `target clean` and `target delete` wait for what uses them,
and refuse while a fetch runs.  `ltvm clean --apply`, `target archive`
and `target restore` wait for nothing and say what is in the way
(`unused`).

`create`, `vm reimage` and `image export` pick an image and a kernel
before any record names them, and `create --image` can pick one of
another target.  They hold `picking`, on every target and arch they name
a file of.  A build removes nothing that it supersedes meanwhile
(`prune_superseded`); the next build or `ltvm clean` does.
