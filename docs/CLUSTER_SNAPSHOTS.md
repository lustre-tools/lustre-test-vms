# Memory snapshots of clusters and VMs

`ltvm cluster snapshot` saves a running cluster whole: every node's RAM
and device state, and its disks, taken while every node is paused.
`ltvm cluster restore` puts all of it back and resumes the nodes
together.  A cluster with Lustre deployed, formatted and mounted comes
back mounted in a few seconds, instead of paying for a cleanup and setup
(about 70 s on a two node cluster with one MDT and one OST, and 150 s
in a larger one).  One snapshot can be restored any number of times.
`ltvm vm snapshot --memory` and `ltvm vm restore --memory` do the same
for one VM that is not a cluster node.

```bash
ltvm cluster snapshot co40 mounted        # pause all, save, resume all
ltvm cluster restore co40 mounted         # as often as you like
ltvm cluster snapshot co40 --list         # tags, age, size, nodes
ltvm cluster restore co40                 # also lists
ltvm cluster snapshot co40 --delete mounted
ltvm vm snapshot co41-single base --memory
ltvm vm restore co41-single base --memory
```

All of them take `--json`.  Snapshot takes `--disk-floor SIZE`, restore
`--wait SECONDS` (as `start` does, for the host's memory budget).

## Measured

| Host | What | Snapshot (guests paused) | Restore |
|---|---|---|---|
| Sookie, QEMU 8.2.2 | 2 nodes x 2.5 GB, Lustre mounted | 4.5 s (2.2 s) | 5.9 to 8.6 s |
| WSL host, QEMU 9.2.2 | 1 VM x 2.5 GB | 1.8 s (1.4 s) | 0.9 s |

On the same Sookie cluster, `cluster llumount` took 21 to 23 s and
`cluster llmount` 44 to 47 s, so a restore replaces about 70 s.  Loading
the RAM is nearly all of a restore.  QEMU 9.0 and later save it in the
mapped-ram format and load it with four threads, which is the 0.2 s RAM
load in the second row; QEMU 8.2 reads one stream on one thread, which
on Sookie's 2 GHz cores is 4 to 7 s for two nodes.  The rest of a
restore is under 2 s: killing the old QEMUs, applying the root disk
snapshot, copying the data disks back (0.05 s for the default 500 MiB
disks of a fresh Lustre), and starting the QEMUs.

A snapshot of that cluster holds 2.1 GB: each guest's used RAM plus the
data disks' allocated blocks.

## Design

### What a snapshot holds

| Part | How it is saved | How it is restored |
|---|---|---|
| RAM and device state | QMP `migrate` to `file:<dir>/<node>.ram` | QEMU started with `-S -incoming defer`, then `migrate-incoming` from the same file |
| Root disk (qcow2 overlay) | QMP `blockdev-snapshot-internal-sync`, an internal snapshot `ltvm-mem.<tag>.<6 hex>` in the overlay | `qemu-img snapshot -a` with QEMU stopped |
| MDT/OST data disks (raw) | sparse copy into the snapshot directory | sparse copy to a temporary beside the disk, renamed over it |
| ltvm's own records | `.info` and `.cluster` fields, in `manifest.json` | deploy fields written back; configuration compared |

Snapshots live in `OVERLAYS/snapshots/<scope>/<tag>/` (`cluster-<name>`
or `vm-<name>`), on the same filesystem as the overlays, so the copies
go as fast as the disks they came from.  `LTVM_SNAPSHOT_DIR` moves it.

The internal root snapshot's name carries a random suffix, so a VM's
own snapshot and its cluster's can share a tag.  The disk-only `ltvm vm
snapshot --delete` and `ltvm vm restore` refuse these names, since the
root disk alone would not match the data disks, and tab completion
hides them.

**Why not `savevm`.**  `savevm` (and QMP `snapshot-save`) keeps RAM
inside a qcow2 image and needs every writable disk to be qcow2.  The
data disks are raw, and a failover pair shares them between two QEMUs.
`snapshot-save` can name the devices it snapshots, but its vmstate is
read back single threaded from the qcow2, and every snapshot grows the
root overlay by the guest's RAM.  A migration file is a plain file that
is easy to list, size and delete, and on QEMU 9 it loads in parallel.

**Why an internal snapshot for the root disk and copies for the data
disks.**  The root overlay holds the installed Lustre and is the
largest disk a node writes (hundreds of MB to GB).  An internal
snapshot costs only metadata to take and to apply, and the backing image
is never touched, so "image files are never replaced" holds.  The data
disks are raw and small (500 MiB apparent by default, mostly holes), so
a sparse copy costs little, and raw files cannot hold an internal
snapshot.  Both hosts in use have ext4 (no reflink); `cp --reflink=auto`
makes the copies free on XFS or btrfs.

An external overlay per data disk (restore by making a fresh empty
overlay on the frozen copy) would restore in constant time, but would
change every node's disk paths and formats, which destroy, clean,
doctor and the failover pairs all depend on.  At these sizes the copies
cost 0.05 s, so it is not worth it.

### Consistency across nodes

Snapshot:

1. QMP `stop` on every node, in parallel, waiting for every reply.  QEMU
   drains and flushes the disks before it answers.  No node runs while
   another is frozen for longer than the spread of these calls.
2. With all paused: the root disk's internal snapshot, the data disk
   copies, and the RAM save of every node, the nodes in parallel.  The
   internal snapshot comes before the RAM save, because a completed
   migration inactivates the source's disks.  The save sets
   `max-bandwidth` high: QEMU's default of 128 MiB/s would stretch the
   pause many times over.
3. QMP `cont` on every node (QEMU reactivates the disks).  Then the
   files are fsynced and the directory renamed into place, so a crash
   never leaves a snapshot that lists but is incomplete.

Restore:

1. Check everything first, so a refusal changes nothing (see
   "Configuration changes").
2. Kill every node's QEMU (SIGTERM, which lets QEMU flush its qcow2).
   Their state is being thrown away, so there is no guest sync.
3. Apply each root disk's internal snapshot and copy each data disk
   back.
4. Start each node's QEMU, one after another, with its normal command
   line plus `-S -incoming defer`.  Then `migrate-incoming` from each
   RAM file, all nodes in parallel, and wait until each is `paused`.
5. QMP `cont` on every node together.

Each node's deploy lock is held throughout, and the restored deploy
records are written before it is released, so a deploy cannot write
into a node while it is saved or put back.  Two gaps remain.  `ltvm
start`, `stop` and `set` do not take that lock, so one run by hand on a
node while it is being restored races the restore.  And `cluster
deploy` writes its cluster record after the per-node locks are
released, so a snapshot taken in that moment can record the previous
deploy's cluster fields.

A snapshot needs every node `running`: one paused (by the suite queue,
or by hand) is refused rather than resumed.  A failed or interrupted
snapshot (Ctrl-C included) deletes what it wrote and resumes every
node it tried to pause, including one whose `stop` reply was lost.  A
failed or interrupted restore stops every node and says so, naming any
that would not stop: their old state is gone, and their disks may be
part restored.  Restore again to fix it; a plain `ltvm start` would
boot whatever mix is on disk.

### Clocks

QMP `stop` freezes the guest's kvmclock, and the migration stream
carries it, so a restored guest's monotonic and wall clocks continue
from the instant of the snapshot, on every node alike (checked: a
guest's uptime goes on from its value at the snapshot, and the nodes
agree).  The nodes' clocks differ from each other only by the spread of
the `stop` and `cont` calls, so Lustre's timers (pings, lock callbacks,
obd timeouts, the server's ping evictor) see no time pass.  A restored
cluster kept its mounts and showed no eviction, reconnection or
recovery, through two restores, a sanity subset and several idle
minutes.

The cost is that a guest's wall clock lags the host by the snapshot's
age.  ltvm does not step it.  Lustre compares wall clock times for
export deadlines and the ping evictor, so a large forward step on a
server can expire requests and evict clients.  The rocky9 images run no
NTP daemon, so nothing steps it behind ltvm's back.  Tests that compare
a guest's time with the host's will see the lag.  This holds for x86
guests on kvm-clock, the default; another clocksource (for example
`clocksource=tsc` in `--kernel-args`) sees the pause, and is not
qualified.

### Network

The cut between nodes is a lossy link: all nodes are paused within
milliseconds of each other, and a frame in a tap queue when its guest
pauses is lost.  TCP between nodes retransmits it after the resume,
since both ends hold the same session state.  The MAC and IP of every
NIC come from the `.info`, which a restore requires to be unchanged.
The tap is made new by each launch, as on every start; QEMU announces
the guest's MAC when the load completes, so the bridge learns the new
port.  vhost-net migrates like the plain backend and is allowed (the
measurements above used it).  Connections to anything outside the
snapshot, such as an ssh session from the host, do not survive a
restore.

### Refused, and not yet verified

Refused, each naming the node and the feature:

- shmrdma devices and shmnet or shmrdma NICs: vhost-user devices whose
  state is in shmrdmad, outside QEMU, with RAM shared with the daemon.
- `--p2pmem` (ivshmem on shared memory), passthrough NICs (vfio) and
  local NVMe disks (QEMU's NVMe device cannot migrate).
- macOS hosts, and hosts that run VMs as root (the classic layout
  without `sudo ltvm install`, or ltvm run under sudo).  There QEMU
  writes its RAM file 0600 as root and the overlays directory is
  root's, so the user's ltvm can neither finish nor restore the
  snapshot.
- A stopped or paused node, a failover partner whose primary is not in the
  snapshot, and `vm snapshot --memory` of a cluster node (restored alone
  it would rewind under its peers).

Allowed but not yet run end to end: failover pairs (both QEMUs are
stopped before their one shared disk is replaced, and both reopen the
copy; a test cluster for this was refused for host memory and not
run), SoftRoCE and extra TCP NICs, aarch64 guests, and
`--disk-prealloc` disks (copied without holes).

### Repeated restores

A restore reads the snapshot and writes only the VM's own files: the RAM
file is read, the internal snapshot is applied (not deleted), and the
data disk copies are copied out, not moved.  Any number of restores
start from the same state.

### Configuration changes

The manifest records each node's configuration: every `.info` field but
the ones a start or deploy changes (PID, last boot, deploy, pinned CPUs,
shmrdmad sockets, owner).  A restore refuses before anything is stopped
when any of them differs, naming the field: vCPUs, memory, NUMA, NICs,
MAC and IP, disk counts and sizes, disk cache and prealloc, kernel and
image identity, creation time (a VM destroyed and made again), and the
rest.  It also refuses when the cluster's node list changed, the
nodes' data disk paths changed, the QEMU build changed (ltvm's machine
type is unversioned, so another QEMU may not load the state), a RAM
file's or disk copy's size is not what was written, a disk copy is
missing, an overlay lacks its internal snapshot, or the base image or
kernel fails the check a start makes.  Two host settings that change
the QEMU command line without being in `.info` are recorded and
compared as well: the machine type and the free page reporting
balloon (a migration stream with the balloon does not load into a
QEMU without it).  A snapshot is refused when a node's running QEMU
is older than the installed one, which is the one a restore would
start.

These checks are not a full fingerprint of the virtual hardware.  A
change to how ltvm builds the QEMU command line, between the ltvm that
took a snapshot and the one restoring it, can still pass them; QEMU
then refuses the stream, the restore fails after the disks were put
back, and the nodes are left stopped.  Sizes are checked, not
checksums, so a disk copy damaged in place is not caught.  The deploy
record (`LAST_DEPLOY`, `BUILD_PATH`, `KVER`, and the cluster's deploy
fields) is written back, since the disks now hold that deploy.

### Lifecycle

- `--list` shows each tag with its age, size on disk and nodes.  `vm
  restore NAME` with no tag lists the disk snapshots and then the
  memory ones.
- `--delete TAG` removes the directory and each node's internal root
  snapshot (through QMP when the node runs, `qemu-img` when not).
- `ltvm destroy` removes the VM's own snapshots, `cluster destroy` the
  cluster's.
- A snapshot is refused when the snapshot directory's filesystem would
  keep less than the disk floor (`--disk-floor`, `[storage]
  vm_free_floor`, 15G) after taking the guests' RAM and the data disks'
  allocated blocks.
- The internal root snapshot pins the overlay's blocks as they were, so
  a node's overlay grows by what it rewrites afterwards until the
  snapshot is deleted.

### Code

`ltvm_pkg/mem_snapshot.py` (manifest, refusals, disks, the sequence),
`ltvm_pkg/mem_snapshot_qmp.py` (pause, resume, RAM save and load, the
root disk snapshot), `ltvm_pkg/cli/snapshot.py`, and
`launch_qemu(incoming=True)` in `ltvm_pkg/qemu_run.py`.  Tests:
`tests/test_mem_snapshot.py`, `tests/test_mem_snapshot_qmp.py`.
