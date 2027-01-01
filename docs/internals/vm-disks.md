# VM disks: the free space floor, sizes, cache modes

Read this before changing `disk_floor.py`, `disk_reserve.py`,
`disk_usage.py`, `disk_io.py`, `sizes.py`, or `--disk-size`,
`--root-size`, `--disk-dir`, `--disk-cache`, `--disk-prealloc` and
`--disk-floor`.  How a suite queue uses the floor is in
[queue-runner.md](queue-runner.md), and what a base image file must not
do in [artifacts.md](artifacts.md).

## The disk floor

A new VM (`create`, or a whole `cluster create`) is refused, or under
`--wait` waited on, while the filesystem for its overlay or its data
disks (`--disk-dir`) would keep less than the floor free once it has
grown: 3 GiB of root overlay and half its data disks, or all of them
with `--disk-prealloc` (`disk_floor.wait_for_room`, in line: host_wait;
a failover partner counts no data disks).  The floor is `--disk-floor
SIZE` (0 turns the check off), else `[storage] vm_free_floor` in
/etc/ltvm.conf, else 15G.  It runs after the dry run and before anything
is written, and the time it waits comes off the memory `--wait`.
Converging an existing VM is not checked.  On 2026-12-17 a full overlays
filesystem paused every guest on Sookie in QEMU's io-error state.
`tests/conftest.py` gives `disk_floor._statvfs` a petabyte free.

Admission is host wide
([ltvm_pkg/disk_reserve.py](../../ltvm_pkg/disk_reserve.py)): under one
flock (`disk-admit.lock` in the queue registry) each admitter subtracts
every live reservation on the filesystems its own disks go on, each
queue's and each create's, then writes its own (a `d-*.json` it holds
locked while it lives).  `cluster create` reserves the whole cluster
before any node, so each node's create finds its VM reserved and adds
nothing.  A reservation outlives its owner while one of its VMs runs,
and is removed once none of its VMs exist.  What a VM's files hold is
subtracted from its reservation, and a file or VM listed twice counts
once.

## Sizes

**[ltvm_pkg/sizes.py](../../ltvm_pkg/sizes.py) reads every size a user
writes**, for options and /etc/ltvm.conf alike: `16G`, `16GB`, `16 GiB`
and `1.5g`, all in powers of 1024.  A new option calls it and adds no
pattern of its own (`test_no_module_reads_sizes_by_itself` in
`tests/test_sizes.py`).  What differs is passed in or checked by the
caller:

| Setting | A number without a unit | Limits |
|---|---|---|
| `--disk-size`, `--nvme`, a shape's `disk=` | refused | 64M to 100G (`sizes.disk`) |
| `--root-size`, the queue's too | refused | 1G to 100G |
| `--disk-floor`, `[storage] vm_free_floor`, `LTVM_FORK_CACHE_LIMIT` | GiB | none, 0 is off |
| `--p2pmem` | MiB | a power of two, 2M to 64G |
| `[memory] reserve`, `packing_soft`, `packing_hard`, `packing_kill`, `[build] reserve` | MiB | also `N%` of the host (`sizes.mib`) |
| `--zfs-arc-max` | MiB | 64M to the guest's memory, also `N%` of it |

These units cannot change: a site file written years ago has to keep its
meaning.

`--disk-size` sizes the MDT/OST scratch disks; `--root-size` sizes the
VM's own OS disk (default 8G, floor 1G, and never smaller than the base
image it overlays).  The guest's rc.local grows the root filesystem into
whatever the overlay is, so the flag is the whole mechanism.  Both are
fixed at create time: `ltvm create` against an existing VM warns that
a differing value was ignored, as for every option of the VM's, and
names `ltvm destroy` here, and `ltvm vm set` or `ltvm vm reimage` where
one of those changes it.  `cluster create` takes `--root-size` too
and applies it to every node.

## Where the data disks live and how QEMU opens them

Three create options, for measuring I/O on a real host device.  `cluster
create` passes all three to every node but a failover partner, which has
no disks of its own.

- `--disk-dir DIR` (`DISK_DIR`) puts the MDT/OST disks in DIR, which must
  be absolute, exist (ltvm never makes it: an unmounted mount point is
  the usual reason it does not) and hold no comma (QEMU's `-drive`
  parser splits on them).  The root overlay stays in `overlays/`.
  `VMInfo.disk_path` is the one place the path is made; destroy finds
  the disks through the `.info` (`_disk_dir_files`, an exact
  `<vm>-disk<N>.img` match, since the directory is the user's), `ltvm
  clean` counts them, and doctor reports a VM whose disks or directory
  are missing and orphans in the directories VMs use, which `--fix`
  leaves alone.  Written as the user when the user can, else through
  sudo and chowned back, as `overlays/` is.  A disk snapshot covers only
  the overlay, so nothing there changes; a memory snapshot copies these
  disks, and its restore replaces them.
- `--disk-cache MODE` (`DISK_CACHE`: none, writeback, writethrough,
  directsync, unsafe) sets `cache=MODE` on the root overlay's, each data
  disk's and each NVMe disk's `-drive`.  Unset (an empty `DISK_CACHE`,
  which is also what an older `.info` loads as) is ltvm's default,
  `VMInfo.cache_mode`, read at every start: `[storage] disk_cache` in
  /etc/ltvm.conf, else `unsafe`.  QEMU turns each guest flush into a
  host fdatasync under every other mode; unsafe keeps the flushes'
  ordering inside the guest and drops only their durability across a
  host crash, which a test VM does not need, and a sanity VM spent 7%
  of its time in those flushes.  QEMU still writes everything to the
  host page cache, so host reads (snapshot copies, `qemu-img` on a
  stopped VM) see it.  Nothing that must outlive a VM is opened through
  this path: base images are the overlays' read-only backing files, and
  image builds run no QEMU.  `ltvm vm set --disk-cache MODE|default`
  changes it on a stopped VM.  A shared disk (`--share-disks`,
  `--disks-from`) is always `cache=none` (`SHARED_DISK_CACHE`,
  `VMInfo.data_cache_mode`) whatever the default, and any other
  explicit mode is refused there; such a VM's root overlay and NVMe
  disks still take the default.  `create`, `create --dry-run`,
  `cluster create --dry-run` and `list --json` (`disk_cache: {root,
  data}`) report the mode, and run records carry it.  none and
  directsync open the file `O_DIRECT`, which the filesystem must support (tmpfs did not
  before 6.6); `discard=unmap,detect-zeroes=unmap` work under any mode.
- `--disk-prealloc` (`DISK_PREALLOC`) makes the disks with `qemu-img
  create -f raw -o preallocation=falloc` instead of `truncate`, falling
  back to `full` (and recording that) when falloc fails for any reason
  but ENOSPC; `--disk-prealloc=full` asks for full, which writes the
  zeros so the host has no unwritten extents to convert on the first
  write.  A preallocated disk is attached `discard=ignore,
  detect-zeroes=off`: mkfs discards the whole device, and with `unmap`
  that punched the allocation back out.  Mind the optional argument:
  `--disk-prealloc rocky9` reads the target as the mode and is refused.

All three keys load as empty from an older `.info`, which is exactly
the old behaviour, except that an empty `DISK_CACHE` now starts the VM
with ltvm's default cache rather than QEMU's.  An older ltvm ignores
the keys: it looks for a `--disk-dir` VM's disks in `overlays/` and
refuses to start it, starts every VM with QEMU's default cache, and its
`vm set` (a full `.info` rewrite) drops all three.

## How QEMU does the I/O

[ltvm_pkg/disk_io.py](../../ltvm_pkg/disk_io.py), on Linux only: whpx
VMs and Macs use QEMU's defaults.

A VM's virtio-blk disks, root included, share one iothread (`-object
iothread,id=diskio`), so disk I/O does not run in QEMU's main loop.
`-object` takes no PCI slot, and a snapshot or a fork's template loads
whether either side had the iothread or not.  NVMe disks cannot use one.

- Through the page cache: `drop-cache=off` keeps the files, the base
  image and a fork's template among them, in the host's page cache when
  a guest resumes after a restore, a fork or a snapshot.
  `inline-max=65536`, an option of ltvm's own (`scripts/qemu/0003-*`),
  has the iothread do small cached requests itself rather than hand each
  to a worker thread.  Both go on every file of the backing chain
  (`backing.file.`), since a file does not take them from the overlay
  above it.
- `O_DIRECT` (none, directsync): `aio=native`, for an NVMe disk only
  when it is preallocated, since submitting can block on allocation.
  Each such VM takes 2048 of the host's `fs.aio-max-nr` (65536 by
  default).  When they run out QEMU warns and uses worker threads.

`inline-max` and libaio come with QEMU package 11.2.0-3 and later.
`vm_state.qemu_mentions()` looks for each in the QEMU binary, once per
binary, and a QEMU without one does not get its option.
`tests/conftest.py` (`_plain_disk_io`) hides the host's own QEMU; the
simulated host of the goldens has ltvm's, so they carry these options.
