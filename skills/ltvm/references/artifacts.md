# Kernels, images and releases: fetch, build, publish, prune

`ltvm target fetch` is the fast path, and a fetched image already has
Lustre baked in -- `ltvm create` then `ltvm llmount` gives a mounted
filesystem with no build at all, and `ltvm cluster create ...
--image-lustre --mount` a mounted cluster (clusters.md). Build locally
only when a target has no release, or when the kernel or image genuinely
needs to change: `ltvm build all rocky9 --lustre-tree <tree>` rebuilds
only what is stale, `--force` rebuilds everything, and `ltvm build
status` shows what is (`--why` names the input that moved).

When a local container, kernel or image turns stale after `ltvm update`
or a pull, check for a newer release before rebuilding: an update that
moves an input often comes with republished artifacts, and `ltvm target
fetch <target>` takes them in a minute or two where a kernel build takes
from 20 minutes to over an hour. Rebuild locally when no release has
caught up (`ltvm target fetch <target> --dry-run` says what it would
take). A release rebuilt for the same kernel version (new config or
image) makes fetch stop and ask for `--replace`.

A VM's root disk needs the image the VM was created from. So
`target fetch --replace`, `target clean` and `target delete` refuse
while a VM uses what they would remove, and name the VMs. Destroy the
ones nobody needs, then run the command again. Overriding it
(`--force`, or `--break-vms` for fetch) leaves the stopped VMs
unusable, so do that only for your own VMs; nothing overrides a running
VM. `target clean` and `target delete` also refuse while a fetch of that
target runs.

## Which kernel an image and a VM go with

Images are per-kernel. A target with two kernels has an image for each,
so `--kernel <name>` on `build image` and on `create` picks which one,
and creating against a kernel with no matching image fails rather than
booting the wrong modules. A Lustre build lands in the tree's
`.ltvm-staging/<target>/<arch>/<kernel>/`.

A VM keeps booting the kernel it was created with after a rebuild or
refetch of that kernel. One whose kernel file is gone or was replaced
in place (built by an older ltvm) is refused at `start`, and listed by
`ltvm doctor`: recreate it, or `ltvm vm set <vm> --current-kernel`,
start it, and copy the kernel dir's `modules/lib/modules/<kver>` into
the guest's `/lib/modules/` (then `depmod -a` and redeploy Lustre).

## Disk space

Destroy the VMs a task made when it is done: a stopped VM keeps its
disks, a few GB each. A build warns when the disk is nearly full;
`ltvm clean` then previews what can go (superseded kernels and images,
dead ltvm podman images, your suite queue templates unused for a week)
and lists VMs idle for two weeks, and `ltvm clean --apply` removes all
but the VMs. `--template-days 0` takes every template no VM uses; the
next queue builds what it needs again. It leaves podman images alone
while another ltvm builds, loads or removes some, and the kernels and
images of a target that a build, a deploy, a create or a fetch is using.
It says so and exits with 1: run it again after.

## Sharing what was built

```bash
ltvm target publish rocky9                # bundle + upload a GitHub release
ltvm target publish rocky9 --no-upload    # build the tarballs only
ltvm target promote rocky9                # a merged branch's drafts go public
```

`ltvm build release --lustre-tree <tree>` rebuilds every published
target for the host's arch, in parallel, with a preflight and a check
of each result (`--dry-run` shows the plan); docs/RELEASING.md has the
procedure.

`ltvm target fetch` finds the published release built from this
checkout's inputs and downloads it.  Without one it takes the newest
published release, saying it was built from other inputs (`build
status` may show it stale), and asks for an ltvm update when that
release came from a newer ltvm.  Re-running when the local tree is
current finishes in under a second.
A publish from a branch makes draft releases, which `ltvm target
promote` makes public on the default branch after the merge;
docs/RELEASING.md explains.

## Hot and cold storage

A shared host may split the artifacts in two, in `/etc/ltvm.conf`:

```ini
[storage]
hot = /var/cache/ltvm      # SSD: active targets -- images, kernel build trees, ccache
cold = /mnt/data/ltvm      # HDD: inactive targets, old releases
```

`hot` is the artifacts directory (`LTVM_ARTIFACTS_DIR` overrides it);
`ltvm doctor` shows both. Move a target you are done with, and bring it
back before using it heavily:

```bash
ltvm target archive rocky8 [--arch x86_64]   # leaves a symlink; paths keep working
ltvm target restore rocky8
```

Both refuse while a build, a deploy, a create or a fetch uses the target,
and while a VM does, and name them. A running VM
always blocks: stop it, or leave the target where it is. `--force`
moves under stopped VMs, which keep working (a restore repoints any that
named the cold path); ask before using it on VMs that are not yours.
`build status` and `target list` mark archived targets as cold (with
`storage`/`cold_path` in `--json`), and `target fetch` refuses one until
it is restored.
