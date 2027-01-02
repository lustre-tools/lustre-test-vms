# Pruning, and hot and cold storage

Read this before changing `ltvm clean` (`cli/clean.py`), the podman
image clean-up (`podman_gc.py`, `podman_store.py`; every `podman build`
goes through `podman_store.build`), where artifacts live (`storage.py`,
`ARTIFACTS_DIR`), or `ltvm target archive`, `restore`, `clean` and
`delete`.

## Pruning stale artifacts

`ltvm clean` walks `artifacts/` and previews superseded
kernel builds, off-list kernel groups (no longer in
`kernels.available`), and orphan images (no matching
kernel).  Default is dry-run; pass `--apply` to delete.

```bash
ltvm clean                      # dry-run, all targets/arches
ltvm clean rocky9               # one target
ltvm clean --older-than 30 --apply
ltvm clean --keep 2 --apply     # keep 2 most recent per group
```

Always preserved (unless `--force`): the target's default
kernel and any variant-pinned kernel.  Preserved even with
`--force`: any kernel a VM on this host boots (its `.info`
`KERNEL`), any image file an overlay is backed by, and any
kernel whose `meta.json` says `"prebuilt": true`
(`target_config.is_prebuilt_kernel`: laid out by hand from
RPMs, see README).  No short name resolves to one either.
Distinct from `ltvm target clean`, which wipes a single
target's whole arch dir in one shot.

It also offers what a killed `target fetch` had unpacked
(`.ltvm-fetch-*`, several GB), but only while it can hold
that target's fetch lock (`artifacts/.fetch-<target>-<arch>.lock`),
so a running fetch keeps its own; it lists those it leaves and why.
An image an older ltvm was unpacking (`artifacts/.ltvm-fetch-image-*`)
has no lock: a full scan offers it a day after its last write.

A scan of every target also offers the dead ltvm podman images
(`podman_gc.dead_tags`): an image build's `-final` stage, tags no
target, arch or variant in targets.yaml builds, and replaced images a
build left for later (below), shown by id.  While a `podman build` of
ltvm's runs in the same store it removes none of them and says so.  It
lists VMs stopped and untouched for `--idle-days` (14) with the `ltvm
destroy` / `ltvm cluster destroy` lines that would remove them, and
never removes one itself.  A tag another ltvm checkout's targets.yaml
still builds looks dead here; removing it costs that checkout a rebuild,
nothing more.

The same scan offers this user's suite queue templates
(`overlays/.fork-cache-<uid>/`, `fork_cache.Cache.unused`)
that no queue has used for `--template-days` (7), and what
a killed template build left.  That is for what a reboot or
`LTVM_FORK_CACHE_IDLE=never` leaves: the last queue's own go
15 minutes after their last use
([queue-forks.md](queue-forks.md), "What removes a template").
Each use touches the template's directory, and
removing one takes its lock and looks again.  One a VM on
this host was forked from always stays.

It offers the saved boots of `ltvm create` the same way
(`overlays/.saved-boots-<uid>/`, `saved_boot.Store`), also by
`--template-days`.  Creates remove them too (`Store.tidy`), but only a
create that saves one looks.  VMs do not keep them: a QEMU has the RAM file
open and a root overlay of its own ([saved-boots.md](saved-boots.md)).

What a build makes dead it removes itself, so none of this
piles up between cleans:

- **Superseded podman images.**  A rebuild moves the tag;
  `podman_gc.Superseded` notes each tag's image before the
  `podman build` and `podman rmi`s the old one (no `-f`)
  once the build succeeds, variant before base.
- **The `-final` image.**  An image build's kernel-module
  stage is tagged `-final-<hex>`, one per build -- the other
  tags are per target, so two builds of one target for
  different kernels share them -- and is removed after the
  export and package manifest have read it.

  Neither is removed while another ltvm runs `podman build` or
  `podman load` in the same store
  ([ltvm_pkg/podman_store.py](../../ltvm_pkg/podman_store.py)): podman
  lists the images and then reads each one's top layer to find
  cached ones, and an image removed in between fails that build
  with "getting top layer info: layer not known", as parallel
  slots of `build release` did.  Builds and loads hold a flock
  shared, removals exclusive and without waiting; the file is
  `~/.local/state/ltvm/podman/<hash of the graph root>.lock`,
  so runs with storage of their own do not meet.  Processes
  with different `HOME` or `XDG_STATE_HOME` do not share the
  lock, even in one store.  When `podman info` fails, the graph
  root it last gave in the same environment counts (`.root`
  beside the lock); without one that process removes no images,
  and says so.  The lock is taken per image, so a waiting build
  gets in between two.  What could not be removed goes on the
  `.pending` list beside it, which the next build to finish
  works off; `ltvm uninstall` removes what is on it, or keeps
  the list when the images stay.  Every `podman build` goes
  through `podman_store.build`, which also runs it once more
  when it fails with exactly that error, since other podman
  commands take no lock.
- **Superseded image files.**  After a build makes a new
  `base-*.ext4` current, the dir's other image files that no
  VM uses go (`image_store.prune_superseded`), and after a kernel
  build or fetch its superseded `vmlinuz-*`
  (`kernel_store.prune_superseded`).

Kernels are left to `ltvm clean`: an older minor is a choice.
Every build warns when the artifacts or podman filesystem has
under 30 GiB free (`cli.build._warn_low_disk`), since a build
that runs out fails late with nothing naming the cause.

## What uses an image or a kernel

[ltvm_pkg/artifact_users.py](../../ltvm_pkg/artifact_users.py) is the
only code that looks for the users of an artifact, and every command
that removes, replaces or moves one asks it: `ltvm clean`, `target
clean`, `delete`, `fetch --replace`, `archive` and `restore`, and the
pruning a build does.  Each once had its own check or none, and `target
clean` took the image from under stopped VMs, whose disks were then
lost.  A new command that removes artifacts calls
`removal_refusal`, or `scan().keeps(path)` to pass over what is in use;
add it to `REMOVE` in tests/test_artifact_users.py.

What counts is in the module's docstring: the records of everyone's VMs,
VMs being started, overlays without a record, and suite queue templates.
Three answers:

- **Running**: never, whatever the options.  A template counts as
  running while a queue holds it, and so does a VM whose process, pidfile
  or launch lock this user may not look at.
- **Stopped**: only when told to, since the VM cannot be started again:
  `--force` for `target clean` and `delete`.  `target fetch` has
  `--break-vms` for it, because its `--force` means "fetch the same
  release again" and its own error messages tell people to pass that.
  `ltvm clean` passes over them, `--force` or not, and so does a build.
- **Cannot tell**, because a record, an overlay or the directory of
  either cannot be read: never, as its VM may be running.  `ltvm clean` then keeps every image and
  kernel.

A `create` holds the artifacts' lock until its VM is recorded, so
`target clean`, `delete` and `fetch` look once before they start and
again when they hold that lock exclusive.  `--all-arches` takes each
arch under its own lock, and the target's directory only when it is then
empty.

A link in the artifacts is removed and never followed, whoever made it,
apart from the one that `target archive` makes (below).  VMs that name
the place it leads to do not hold it.

## Hot and cold storage

`target_config.ARTIFACTS_DIR` is `LTVM_ARTIFACTS_DIR`, else `[storage]
hot` in `/etc/ltvm.conf`, else `<repo>/artifacts`, resolved once at
import.  In a linked git worktree `<repo>` is the main checkout
(`target_config.main_checkout`), so a new worktree shares what is
already built; images are never replaced in place, so a branch that
rebuilds one cannot move another checkout's VMs' base
([ltvm_pkg/storage.py](../../ltvm_pkg/storage.py), parsed the way
`[memory]` and `[build]` are: configparser, a bad value warns once and
is ignored).  `[storage] cold` is read at call time and used only by
`ltvm target archive`/`restore`; `storage.cold_root()` refuses one that
does not exist rather than create it, since an unmounted disk's mount
point is the usual reason.

Archiving keeps every path computation unchanged: `<hot>/<target>/<arch>`
moves to the same place under cold and becomes a symlink to it.  The
unit is always an arch dir, never `<hot>/<target>`, so a target with one
arch archived needs no special case.  Code that walks the tree follows
the link (`is_dir()`, `glob`), so `ltvm clean`, status, target list and
doctor see archived targets; what does not follow it was fixed where it mattered:
`target clean`/`delete` remove the cold tree and the link
(`storage.archived_links`: only a link from an arch dir to the same place
under cold), and `target fetch`
refuses an archived target because tar replaces a symlink to a
directory with a real one.  `build status` and `target list` report it
as `storage: cold` plus `cold_path` -- per target in status, on every row
of the arch in target list -- from one helper, `storage.storage_fields`,
so they cannot disagree; the human output lists it under "Cold" in
status and tags the block `[cold]` in target list.

`storage.relocate` is the move: same filesystem, rename and link;
across filesystems, copy to `.<arch>.ltvm-<pid>-copy` beside the
destination (sparse via SEEK_DATA/SEEK_HOLE, modes and ns mtimes kept,
since `IMAGE_ID` is `size:mtime_ns`), `_verify_copy`, then rename and
link, and remove the source last.  A failure before the switch removes
the partial copy.  `move_target` checks everything before moving
anything: what uses the tree (`artifact_users`, above), deletability of
the source (`survey`: writable dirs, no foreign entries in sticky dirs),
free space plus 1 GiB.  Running VMs always refuse; stopped ones refuse
without `--force`.  `create` records the image via
`current_image`, which keeps the hot spelling, so references normally go
through the symlink and survive both directions; only a cold spelling
(`create --image` resolves symlinks) needs repointing on restore, which
`--force` does with `_update_fields` and `qemu-img rebase -u -F raw`.

Group sharing: a storage dir is "shared" when setgid, or group-writable
for a group that is not the user's own (`storage.sharing`).  Then the
artifact-writing commands (`_ARTIFACT_WRITERS` in `ltvm`) clear the
umask's group bits (`share_new_files`), `run_podman_with_cleanup` adds
`--umask 0002 -e CCACHE_UMASK=002` to a `podman run` with a read-write
bind mount under a shared root (`podman_share_args`), and archive's copy
gives the group the owner's bits and keeps setgid on directories.  VM
commands are left alone on purpose: a group-writable overlay would let
any member write another's VM disk.  The ZFS ownership rules
([zfs.md](zfs.md)) are relative to the kernel dir, so they hold on a
group-writable tree. Tests: tests/test_storage.py (`_same_fs` patched to
False exercises the copy path on one filesystem).
