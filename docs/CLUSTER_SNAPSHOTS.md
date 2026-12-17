# Memory snapshots of clusters and VMs

`ltvm cluster snapshot` saves a running cluster whole: every node's RAM
and device state, and its disks, taken while every node is paused.
`ltvm cluster restore` puts all of it back and resumes the nodes
together.  A cluster with Lustre deployed, formatted and mounted comes
back mounted, without the cleanup and setup a test run otherwise pays
(about 150 s in a VM).  `ltvm vm snapshot --memory` and `ltvm vm
restore --memory` do the same for one VM.

```bash
ltvm cluster snapshot co40 mounted        # pause all, save, resume all
ltvm cluster restore co40 mounted         # as often as you like
ltvm cluster snapshot co40 --list         # tags, sizes, age
ltvm cluster snapshot co40 --delete mounted
ltvm vm snapshot co40-single mounted --memory
ltvm vm restore co40-single mounted --memory
```

## Design

### What a snapshot holds

| Part | How it is saved | How it is restored |
|---|---|---|
| RAM and device state | QMP `migrate` to `file:<dir>/<node>.ram` | QEMU started with `-S -incoming defer`, then `migrate-incoming` from the same file |
| Root disk (qcow2 overlay) | QMP `blockdev-snapshot-internal-sync`, an internal snapshot named `ltvm-mem.<tag>` in the overlay | `qemu-img snapshot -a` with QEMU stopped |
| MDT/OST data disks (raw) | sparse copy into the snapshot directory | sparse copy back over a temporary name, renamed over the disk |
| ltvm's own records | the `.info` and `.cluster` fields, in `manifest.json` | deploy fields written back; config fields compared |

Snapshots live in `OVERLAYS/snapshots/<scope>/<tag>/` (`cluster-<name>`
or `vm-<name>`), on the same filesystem as the overlays, so the copies
are as fast as the disks they came from.  `LTVM_SNAPSHOT_DIR` moves it.

**Why not `savevm`.**  `savevm` (and QMP `snapshot-save`) keeps RAM
inside a qcow2 image and needs every writable disk to be qcow2.  The
data disks are raw, and a failover pair shares them between two QEMUs.
`snapshot-save` can name the devices it snapshots, but its vmstate is
read back single threaded from the qcow2, and every snapshot then grows
the root overlay by the guest's RAM.  A migration file is a plain file:
easy to list, size and delete, and readable from the page cache.

**Why an internal snapshot for the root disk and copies for the data
disks.**  The root overlay holds the installed Lustre and is the
largest disk a node writes (hundreds of MB to GB); an internal snapshot
costs only metadata to take and to apply, and the backing image is
never touched, so "image files are never replaced" holds.  The data
disks are raw and small (500 MiB apparent by default, mostly holes), so
a sparse copy costs little, and raw files cannot hold an internal
snapshot.  The host filesystems in use (ext4 here and on Sookie) have
no reflink; `cp --reflink=auto` would make the copies free on XFS or
btrfs, and is used.

An external overlay per data disk (restore by making a fresh empty
overlay on the frozen copy) would restore in constant time, but would
change every node's disk paths and formats, which destroy, clean,
doctor and the failover pairs all depend on.  Not worth it at these
sizes.

### Consistency across nodes

1. QMP `stop` on every node, in parallel.  No node runs while another is
   frozen for longer than the spread of these calls (milliseconds).
2. With all paused (QEMU flushes its disk caches on stop): the root
   disk's internal snapshot, the data disk copies, and the RAM save of
   every node, the nodes in parallel.  The internal snapshot comes
   before the RAM save, because a completed migration inactivates the
   source's disks.
3. QMP `cont` on every node, in parallel (QEMU reactivates the disks on
   `cont` after a migration).

Restore:

1. Check everything first (below), so a refusal changes nothing.
2. Kill every node's QEMU.  Their state is being thrown away, so there
   is no guest sync.
3. Apply each root disk's internal snapshot and copy each data disk
   back.
4. Start each node's QEMU with its normal command line plus `-S
   -incoming defer`, then `migrate-incoming` from its RAM file, all
   nodes in parallel, and wait until each is `paused`.
5. QMP `cont` on every node together.

A failed snapshot deletes what it wrote and resumes every node it
paused.  A failed restore leaves the nodes stopped and says so: their
previous state is already gone, and a second restore is the fix.

### Clocks

QMP `stop` stops the guest's kvmclock, and the migration stream carries
it, so a restored guest's monotonic and wall clocks continue from the
instant of the snapshot, on every node alike.  The nodes' clocks differ
from each other only by the spread of the `stop` and `cont` calls, so
none of Lustre's timers (pings, lock callbacks, obd timeouts, the
server's ping evictor, all of which compare times taken on the same
node, some of them wall clock) see time pass.

The cost is that a guest's wall clock lags the host by the snapshot's
age.  ltvm does not step it: stepping wall time forward on a server
would make every client's last request look as old as the snapshot, and
the ping evictor would evict them all.  The images run no NTP daemon
(checked on rocky9), so nothing steps it behind ltvm's back.  Tests
that compare a guest's time with the host's will see the lag.

### Network

All nodes are paused within milliseconds of each other, so few frames
are in flight; one in a tap queue when its guest pauses is lost, and
TCP retransmits it after the resume.  TCP sessions between nodes
survive because both ends are frozen and both resume with the same
state.  The MAC and IP of every NIC come from the `.info`, which a
restore requires to be unchanged.  The tap is made new by each launch,
as on every start; the guest does not see it.  virtio-net announces the
guest after an incoming migration, so the bridge learns the new port at
once.  vhost-net migrates like the plain backend and is allowed.

### Refused for now

- shmrdma and shmnet NICs (`--shmrdma`, `--nic shmnet|shmrdma`): they
  are vhost-user devices whose state is in shmrdmad, outside QEMU, and
  their RAM is shared with the daemon.
- `--p2pmem` (ivshmem on shared memory), passthrough NICs (vfio) and
  local NVMe disks (QEMU's NVMe device cannot migrate).
- macOS hosts: untested there.
- A cluster with a stopped node, or a node in a failover pair whose
  partner is outside the snapshot (a single VM with `--share-disks` or
  `--disks-from`; a cluster snapshot covers both halves).

Each refusal names the node and the feature.

### Repeated restores

A restore reads the snapshot and writes only the VM's own files: the
RAM file is read, the internal snapshot is applied (not deleted), and
the data disk copies are copied out, not moved.  Any number of restores
from one snapshot start from the same state.

### Configuration changes

The manifest records each node's configuration: every `.info` field
that shapes the QEMU command line or the guest (vCPUs, memory, NUMA,
NICs, MAC and IP, disk counts and sizes, disk cache and prealloc,
kernel and image, share and disks-from, and the rest).  A restore
refuses when any of them differs, naming the field, or when a node is
missing or the cluster's node list changed.  The deploy record
(`LAST_DEPLOY`, `BUILD_PATH`, `KVER`, and the cluster's deploy fields)
is written back, since the disks now hold that deploy.

### Lifecycle

- `--list` shows each tag with its age, size on disk and nodes.  `vm
  restore NAME` with no tag lists both disk and memory snapshots.
- `--delete TAG` removes the directory and each node's internal
  snapshot (through QMP when the node is running, `qemu-img` when not).
- `ltvm destroy` removes the VM's own snapshots; `cluster destroy` the
  cluster's.
- A snapshot is refused when its filesystem would keep less than the
  disk floor (`--disk-floor`, `[storage] vm_free_floor`, 15G) after
  writing the guests' RAM and the data disks' allocated blocks.

### Measured

See "Measurements" below (filled in from the end-to-end test).
