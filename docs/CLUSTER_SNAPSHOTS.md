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
`--wait SECONDS` (as `start` does, for the host's memory budget).  Only
a node that was not running needs it: a restore keeps the room of the
running ones while it stops and starts them, so no other start takes it
and a host that has since filled up does not refuse them.  Without room
for the nodes that are down, the restore ends before it stops any node.

## Measured

| Host | What | Snapshot (guests paused) | Restore |
|---|---|---|---|
| Sookie, QEMU 8.2.2 | 2 nodes x 2.5 GB, Lustre mounted | 4.5 s (2.2 s) | 5.9 to 8.6 s |
| WSL host, QEMU 9.2.2 | 1 VM x 2.5 GB | 1.8 s (1.4 s) | 0.9 s |
| Apple M5, QEMU 11.2.0 | 3 nodes x 1.5 GB, Lustre mounted | 2.7 s (2.4 s) | 1.1 s |
| Apple M5, QEMU 11.2.0 | 1 VM x 1.5 GB | 0.5 s (0.3 s) | 0.6 s |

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

Snapshots live under `snapshots/<scope>/<tag>/` (`cluster-<name>` or
`vm-<name>`). The default base is the Linux overlay directory for a
native VM and the Windows store for WHPX. With no override, ltvm also
looks in the other default store for earlier snapshots.
`LTVM_SNAPSHOT_DIR` selects another location. If a WHPX snapshot is
stored on WSL, ltvm stages its RAM files under the Windows store.
See [WHPX memory snapshots](WHPX.md#memory-snapshots).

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
makes the copies free on XFS or btrfs, and `cp -c` does on a Mac's APFS.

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
into a node while it is saved or put back.  `ltvm start`, `stop`,
`set` and `vm reimage` (and `cluster start` and `stop`) take the same
lock, as do snapshots of the root disk alone, so one run by hand on a node while it is saved or restored is
refused, naming what holds it, rather than racing it.  `cluster deploy`
holds its nodes' locks from their deploys until the cluster record is
written, so a snapshot never saves the new Lustre under the previous
deploy's cluster fields.  None of these waits for the lock, so no order
of them can deadlock.

A snapshot needs every node `running`: one paused (by the suite queue,
or by hand) is refused rather than resumed.  A failed or interrupted
snapshot (Ctrl-C included) deletes what it wrote and resumes every
node it tried to pause, including one whose `stop` reply was lost.  A
failed or interrupted restore stops every node and says so, naming any
that would not stop: their old state is gone, and their disks may be
part restored.  Restore again to fix it; a plain `ltvm start` would
boot whatever mix is on disk.

### Clocks

QMP `stop` saves the guest's clock, and the migration stream carries it,
so a restored guest's monotonic and wall clocks continue from the
instant of the snapshot, on every node alike (checked: a guest's uptime
goes on from its value at the snapshot, and the nodes agree).  The
nodes' clocks differ from each other only by the spread of the `stop`
and `cont` calls, so in a restored cluster Lustre's timers (pings, lock
callbacks, obd timeouts, the server's ping evictor) see no time pass.  A
restored cluster kept its mounts and showed no eviction, reconnection or
recovery, through two restores, a sanity subset and several idle
minutes.

The cost is that a guest's wall clock lags the host by the snapshot's
age.  ltvm does not step it.  Lustre compares wall clock times for
export deadlines and the ping evictor, so a large forward step on a
server can expire requests and evict clients.  The rocky9 images run no
NTP daemon, so nothing steps it behind ltvm's back.  Tests that compare
a guest's time with the host's will see the lag.  This holds for x86_64
KVM guests on the TSC, the default when the host's own clock is the TSC,
and on kvm-clock, the default otherwise (`[host] clock` in
/etc/ltvm.conf overrides it): a guest restored on either came back
behind the host (docs/VM_EXIT_OVERHEAD.md).  That measurement was of a
single VM, not of a cluster.

The cluster that goes on running after a snapshot is different.  On
`cont` QEMU sets kvm-clock back to its value at the `stop`, so guests
on it do not see the pause.  It does not set the TSC back, so the
clocks of a guest on the TSC jump forward by the length of the pause,
and Lustre's timers see that time pass.  This is from the QEMU 11.2.0
source and was not tried on a guest.

WHPX suspends partition time and saves the guest TSC and Hyper-V
reference time, so a restored guest continues from the snapshot in the
same way.  The WHPX checks used the Hyper-V reference TSC page.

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

**On macOS a paused guest would stop every VM's network.**  socket_vmnet
passes each frame to every QEMU on the host and waits for each to take
it.  A QEMU whose guest is stopped keeps the next frame for the guest
and reads no more, so once its socket is full socket_vmnet waits on it,
and no VM on the Mac gets a frame until that guest runs again.  Setting
the link down after the stop does not help, and before it the guest
sees its cable pulled.  So whatever pauses a guest there first puts a
`filter-buffer` on each of its socket_vmnet netdevs
([ltvm_pkg/net_hold.py](../ltvm_pkg/net_hold.py)): QEMU then goes on
reading, and keeps the guest's frames (up to 10000; the rest are
dropped, as on a busy link).  The guest gets them when it resumes, and
the filter goes.  A QEMU waiting for its state to load
starts with the same filter.  The queue's memory watcher, the flake
farm's freeze, the crash dump and `vm power off` pause guests too, and
take the same hold.  Measured with about 20 MB/s between two other VMs,
as answered pings of about 20 a second: 16 with nothing paused, none
with a guest stopped without the hold, 16.6 with it.

### shmrdma and shmnet

A device of `--shmrdma`, `--nic shmrdma` or `--nic shmnet` lives in
shmrdmad, not in QEMU, so QEMU asks the daemon for its state while it
saves the node, and gives it back on the restore.  The state is what is
not in guest memory: the QPs and their connections, the CQs, the MRs
and the daemon's positions in each ring.  A shmnet NIC has only its ring
positions, which QEMU holds.  RDMA connections between the nodes of one
snapshot go on where they were, with no reconnect.

A loaded device waits, stopped, until its VM resumes.  Peers that resume
first hold their sends to it, as they do for a VM that is paused.  A
restore refuses a snapshot whose daemon wrote another state format.
Live migration to another host stays refused by the daemon: it does not
log the pages it writes.  All of this is for native guests; a WHPX guest
with such a device is refused (below).

### Refused, and verified

Refused, each naming the node and the feature:

- shmrdma and shmnet devices on a shmrdmad that an older ltvm started,
  which cannot save them, and any link with a fault on it (`ltvm vm
  link`): the fault is the daemon's and would not be rewound.
- All shmrdma and shmnet devices of a WHPX guest: the Windows QEMU
  marks them as not migratable, and its daemon has no command to save
  or load their state.
- `--p2pmem` (ivshmem on shared memory) and passthrough NICs (vfio).
  WHPX can snapshot `--p2pmem` backed by private RAM with the
  `ivshmem-plain` QEMU feature.
- `--ost-pi`: QEMU saves an NVMe disk only when it has no separate
  namespace device, which protection information needs.
- Local NVMe disks (`--nvme`) on QEMU before 11.1, the first that can
  save its NVMe device.
- On macOS, a VM made with `--nesting`: such a guest hung after its
  state was loaded in 5 of 9 tries.  Also a VM whose QEMU an older ltvm
  started, until it is stopped and started: saving the interrupt
  controller's state would abort that QEMU (`qemu_run.can_save_gic`).
- Hosts that run VMs as root (the classic layout
  without `sudo ltvm install`, or ltvm run under sudo).  There QEMU
  writes its RAM file 0600 as root and the overlays directory is
  root's, so the user's ltvm can neither finish nor restore the
  snapshot.
- A stopped or paused node, a failover partner whose primary is not in the
  snapshot, and `vm snapshot --memory` of a cluster node (restored alone
  it would rewind under its peers).

Run end to end on this host (QEMU 9.2.2 for x86, 8.2.2 for aarch64,
2026-12-18), each with Lustre mounted at the snapshot, a file written
after it and gone after the restore, the file from before it read back,
and a new file written and read:

- A failover pair (`--failover`, MDT and OST on the primary): both
  QEMUs are stopped before their one shared disk is replaced, and both
  reopen the copy.  After a restore, `cluster failover --how kill`
  moved both targets to the partner and recovery completed with the
  client FULL; a restore taken from that failed over state brought the
  targets back on the primary with the partner holding none.
- An extra TCP NIC carrying LNet (`--nic tcp:net=tcp0`) and a SoftRoCE
  NIC carrying o2ib (`--nic softroce:net=o2ib0`): the client's imports
  were FULL over the data NIC after the restore.
- `--disk-prealloc` disks, on a single VM and on the failover pair: the
  restored disks are fully allocated again.
- An aarch64 guest under TCG (rocky9 aarch64, Lustre formatted and
  mounted by hand, since its image has no test suite).  Its
  arch_sys_counter clock continued from the snapshot as kvm-clock does.

Run on a Mac (Apple M5, QEMU 11.2.0, rocky9 aarch64, 2027-01-01) with
the same checks:

- a server and two clients over TCP, 16 restores, with two other VMs
  exchanging data throughout;
- a failover pair, 3 restores, then one after `cluster failover --how
  kill` had moved its targets, which put them back;
- a cluster on `--shmrdma` with a shmnet and a TCP NIC, 4 restores.  A
  client panicked after one was dumped by the watcher in 3 s, and
  another restore brought the cluster back.

A single VM without Lustre, with an NVMe disk, a SoftRoCE NIC, two NUMA
nodes and `--disk-prealloc`, came back twice with its RAM, disks and
clock as saved.

A failover pair whose LNet runs on a data NIC does not fail over, with
or without a snapshot, unless the Lustre tree has LU-21336 (Gerrit
71489): without it the test framework formats the targets with the
partner's NIDs from `hostname -I`, and the client tries the partner's
eth0 address, which LNet cannot reach.

### Repeated restores

A restore reads the snapshot and writes only the VM's own files: the RAM
file is read, the internal snapshot is applied (not deleted), and the
data disk copies are copied out, not moved.  Any number of restores
start from the same state.

### Configuration changes

The manifest records each node's configuration: every `.info` field but
the ones a start or deploy changes (PID, last boot, deploy, pinned CPUs,
L3 binding, shmrdmad sockets, owner).  A restore refuses before anything is stopped
when any of them differs, naming the field: vCPUs, memory, NUMA, NICs,
MAC and IP, disk counts and sizes, disk cache and prealloc, kernel and
image identity, creation time (a VM destroyed and made again), and the
rest.  It also refuses when the cluster's node list changed, the
nodes' data disk paths changed, the QEMU build changed in a way that
may not load the state (below), a RAM
file's or disk copy's size is not what was written, a disk copy is
missing, QEMU binds the RAM to a host node (`--host-node`) on only one
of the two builds, an overlay lacks its internal snapshot, or the base image or
kernel fails the check a start makes.  Three host settings that change
the QEMU command line without being in `.info` are recorded and
compared as well: the machine type, the free page reporting
balloon (a migration stream with the balloon does not load into a
QEMU without it) and `[crash] kdump`, which decides whether a crash is
dumped by the guest or from the host.  A VM started under another
`kdump` setting than the present one is not saved.

`ltvm create` records the newest machine type of the installed QEMU in
the VM's `.info` (`MACHINE=pc-q35-11.2`), and every later start uses it.
QEMU keeps the devices of a versioned type the same in later releases,
so a snapshot of such a VM restores on the QEMU that took it or any
newer one; an older one is refused.  Its virtio NICs have no boot ROM
(`romfile=`), because the ROM's size differs between QEMU builds and
QEMU refuses to load a state whose ROM size differs.  A VM made before
ltvm recorded the type keeps its old command line, and its snapshots
restore only on the QEMU build that took them; one still running an
older QEMU than the installed one cannot be snapshotted until it is
stopped and started.  Recreate it to get the versioned type.  If the
installed QEMU does not have a VM's type (an older QEMU, or one that
has dropped it), the next start moves the VM to that QEMU's newest type
and says that its snapshots no longer restore.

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
  allocated blocks, counting what every other machine and snapshot on
  the host has reserved and not yet written (`disk_reserve`).  Its own
  reservation lasts while the command runs.
- A WHPX snapshot on WSL storage also reserves space for the staging
  files on the Windows drive. Create checks the space before pausing.
  Restore checks it before replacing any disk. The Windows reservation
  is released after the staging files are removed.
- The internal root snapshot pins the overlay's blocks as they were, so
  a node's overlay grows by what it rewrites afterwards until the
  snapshot is deleted.

## In the suite queue

`ltvm suite queue --snapshots` starts every job of a machine from one
snapshot of its first mount, instead of cleaning up and formatting
whenever the machine's last job failed, ran another suite or left a
setting changed.  It is opt in. New queues otherwise try to fork eligible
jobs from cached mounted templates. An eligible job waits for its
template when the cache is cold. A queue gives one fallback note
when QEMU or the jobs cannot fork. Compare with ordinary boots using
`ltvm suite queue --no-fork`.

On a machine's first job the queue:

1. formats and mounts Lustre with that job's environment, through the
   queue's own auster copy (`suite_run.RunOptions(mount_only=True)`):
   llmountcleanup, auster's `setup_if_needed` (format, setupall), the
   settings sample `mount_state` compares against, and then auster
   exits before any suite.  So the mount is what a fresh job's setup
   leaves, from the same code.  The run is collected to
   `mounts/<machine>/<run>/`;
2. saves the machine as snapshot `queue-mounted` (`ltvm vm snapshot
   --memory` or `ltvm cluster snapshot`, `--json`);
3. runs the job on that mount, through `REUSE_CHECK` as a kept mount is
   run.

Before each later job it restores the snapshot (`ltvm vm restore
--memory` or `ltvm cluster restore`) and runs the job the same way,
unless the last job left a mount the queue keeps for this one (it
passed, ran the same suite and left no setting changed): a kept mount
starts a job in about 8 s where a restore takes 12 s to 19 s, so the
job uses it as without the flag.
Jobs of every suite share it, as long as their environment (`env`) is
the snapshot's; a job with another environment cleans up and formats,
as without the flag.  The guest comes back as it was before any job
ran, so a job SUBTEST_NEEDS wants on a VM no other job ran on (`fresh`)
may run on a restored machine, and a machine a job left crashed, hung
or lost is kept and restored before the next job instead of being
destroyed and made again.  An evicted machine is still destroyed: the
memory watcher killed it to free host memory.

The restore and the snapshot run while the job is still `assigned`,
not `running`, so the memory watcher never pauses or kills a machine
in the middle of one.  The attempt's time includes them, so a job's
wall time compares with a job that formats.

**Shapes.**  Shapes the snapshot cannot save run as without the flag,
and the plan says which: failover pairs (a target may be on either
node of a pair, and these never keep a mount), `--no-keep-mounted`,
and passthrough NICs, `--p2pmem` and `--ost-pi` given through `--create-opt` or `--cluster-create-opt`.
On WHPX, shmrdma and shmnet are refused as well, and `--p2pmem` only
together with them.  Each
machine also asks `mem_snapshot.unsupported` of its nodes once made,
and a machine refused there formats, with the reason in the log and
the summary.

**Fallbacks.**  A mount that fails leaves the machine to clean up and
format, its later jobs too.  A snapshot that fails does the same,
except that the job runs on the mount just made.  A restore refused
before it stops anything (a node's configuration changed, a file is
missing) leaves the machine running as it was: that job and the
machine's later ones clean up and format.  A restore that fails after
stopping the nodes leaves them stopped: the job goes back to pending,
not counted as an attempt, and the machine is destroyed and made
again.  After two of those (or two snapshots that leave a machine
stopped) the queue stops using snapshots for that shape.

**Disk.**  A machine of a shape that takes snapshots is admitted with
its snapshot in the host-wide disk reservation (`disk_reserve`): each
node's RAM plus its data disks' expected fill, in the machine's own
snapshot directory, less what is already written there.  The snapshot
command itself is given `--disk-floor 0`, since the queue reserved the
room.  A snapshot taken by hand reserves its own room through the same
reservation for as long as the command runs.

**Records.**  Each attempt's `start` in queue.json, summary.json and
the run's inputs.json says how it began: `snapshot` (the first job, on
the mount just saved), `restore` (with `restore_s` and the restore's
own timings), `mounted` (a kept mount, as without the flag), or
`format`, with `mount_failed`, `snapshot_failed` or `restore_failed`
when a fallback put it there.  `run_record.diff` reports a later
attempt that started another way.  The summary's `snapshots` counts the starts, the
snapshots taken and their mount and save times, the restores and their
mean time, and the machines that ran without one.

**Logs and crashes.**  A job's results, inputs.json, crash dump and
consoles are collected before anything is restored, and the restore
starts a new console log, so what a later crash collects is that
job's.  A restored guest dumps from the host as a booted one
does: the restore's launch starts a new crash dump watcher on the new
QEMU's `.watch.qmp` socket, and the vmcoreinfo device's state, with the
guest's VMCOREINFO address, comes back in the migration stream.  A
guest panicked after a restore (QEMU 9.2) was dumped by the watcher in
7 s, `vm crash-collect` collected it, and drgn read the kdump file.  A
`--kdump` guest's crash kernel is in the saved RAM, but no dump from
one after a restore has been taken.

**Clocks.**  A restored guest's clock continues from the snapshot, so
its wall clock lags the host by the snapshot's age (see "Clocks"
above), growing through the queue.  The queue never compares guest
and host time.  With `--timewarp` the mount run is still an ordinary
run without the timewarp module (docs/TIMEWARP.md), so the snapshot
holds none of its state; a job that loads it does so after the
restore, as on a fresh mount.

### Measured

Starting from a snapshot saves about 30 s on each job that would
otherwise clean up and format, so a queue's total time falls only by
that saving over the jobs that format, which is a few percent for the
single node suites.  It is not a large speedup, because a job's own
subtests are most of its time and the queue already keeps a mount
between jobs of one suite.

Three pairs of runs on upstream master (bf782e1fb7, rocky9 servers,
single node 2 GB machines), each pair on the same build and machine
count, one without `--snapshots` and one with:

| Runs | Jobs | Total without | Total with |
|---|---|---|---|
| this host, 13 suites, 1 machine each | 14 | 2h07m | 2h15m |
| Sookie, 17 suites, 4 machines each | 20 | 58m18s | 56m47s |
| Sookie, the same 17 suites in 8 minute chunks | 40 | 1h00m31s | 1h00m18s |

The local pair lost 14 minutes in one subtest, lustre-rsync-test
2a, which ran dbench and replicated it in 1072 s without and 1986 s
with; on Sookie the same subtest took 704 s and 909 s, there on a
machine that had not been restored.  Leaving that subtest out, the
local pair with snapshots was 3% faster.

Time outside a job's subtests (wall time less the sum of subtest
durations: cleanup, format and mount, or the restore, plus auster's
own overhead), median per job:

| Runs | Format (without) | Restore (with) | Restore time |
|---|---|---|---|
| this host (QEMU 10) | 41 s | 10 s | 3 s |
| Sookie, whole suites (QEMU 8.2) | 48 s | 19 s | 7 s |
| Sookie, 8 minute chunks | 46 s | 14 s | 7 s |

A machine's first job pays the mount run and the save, about 25 s,
and took 5 s to 10 s longer than the same job formatting without the
flag.  In the chunked pair a kept mount took 8 s against 12 s for a
restore in its place; the queue now uses the kept mount (above), which
those runs predate.  Snapshots were 650 MB to 760 MB per machine.

Results matched subtest for subtest apart from four failures, each
seen once:

- sanityn 77r ("request leak in tbf policies") failed in two runs
  without snapshots and none with.
- sanity-lfsck 2h failed with snapshots on the local pair, in the
  machine's first job, before any restore (LU-21361, open change
  71731).
- sanity-lfsck 23c ("unexpected size") failed after a restore on
  Sookie.  The test races LFSCK against its own checks and has failed
  in CI before (EX-14305).
- sanity-sec 27c failed after a restore on Sookie because an OST mount
  returned ENOMEM in the 2 GB guest.  The same ENOMEM appears in runs
  without snapshots (sanity-hsm 40 and 50 on Sookie), and it also
  failed one snapshot mount run there, whose machine then formatted
  for its jobs.

One restore failed on Sookie with "Capabilities negotiation is already
complete": a QMP reply meant for an earlier request.  The machine was
remade and its job rerun, as the fallback says.  `qmp_execute` now
skips replies to other requests; the later Sookie pair ran with that
change, and its 23 restores all succeeded.  The cause is inferred from
the message, not reproduced.

## In ltvm bisect

`ltvm bisect` gives each fresh run (`--fresh-vm`, `--fail-rate`, and
every `bisect subtests` case) a clean start, which used to mean a new
VM: create, deploy, format and mount for a test that may take seconds.
Its queues now ask for `--snapshots`, so each commit's machine mounts
once, is saved, and is restored before each later run of that commit.
A fresh job never takes a kept mount, so every run after the first
starts from the same saved state.  It is the default; `--no-snapshots`
turns it off, and runs that may share a VM, a shape or host the queue
cannot snapshot, and a round with no more runs than the host's VMs
(each run has a machine of its own, and the snapshot would only cost
its first job) run as before.  [internals/bisect.md](internals/bisect.md)
has the details.

Restores of one snapshot do not hand the guest the same random
numbers: 16 bytes read from /dev/urandom after each of two restores of
one snapshot differed, on rocky9 (5.14) and rocky8 (4.18) guests.

### Measured

A synthetic `bisect subtests` search on this host: sanity 1 made to
fail when 0c had run before it, candidates 0a to 0e, `--fail-rate 0.9`
(2 runs a case), 2 VMs of 2 GB, rocky9.  Both found 0c in 4 rounds.
The queue's time in each round, from its first create to its last
destroy:

| Round | Runs | Without | With |
|---|---|---|---|
| 1, check | 4 | 1m54s | 1m48s |
| 2, reduce | 4 | 2m11s | 1m10s |
| 3, reduce | 4 | 1m40s | 1m10s |
| 4, confirm | 2 | 55s | 1m14s |

A restore took 3 s to 4 s, where a new VM took 12 s to 26 s to
create and deploy and its job about 20 s more to format and mount (the
mount runs before the snapshots took 19 s to 36 s).  Round 4 ran one job per
machine, so the snapshot only added the mount run and the save; such
rounds now run without snapshots.  The bisect's own round times, which
poll its queue every 30 s, were 8m12s in all without and 6m51s with.

A first try with snapshots ran while the host's disk was nearly full:
the second machine's admission, which reserves room for its snapshot,
waited 3 to 4 minutes for disk space, so one machine ran every job and
rounds took 5 minutes.

## Code

`ltvm_pkg/mem_snapshot.py` (manifest, refusals, disks, the sequence),
`ltvm_pkg/mem_snapshot_qmp.py` (pause, resume, RAM save and load, the
root disk snapshot), `ltvm_pkg/cli/snapshot.py`, and
`launch_qemu(incoming=True)` in `ltvm_pkg/vm_launch.py`, and
`ltvm_pkg/net_hold.py` (the network of a paused guest on macOS); the queue's
part is in `ltvm_pkg/queue_mounts.py` (`Mounts.snapshot_start` and what
it calls) and `ltvm_pkg/queue_watch.py` (`DiskWatch.snapshot_room`).  Tests:
`tests/test_mem_snapshot.py`, `tests/test_mem_snapshot_qmp.py`,
`tests/test_net_hold.py`, `tests/test_suite_queue_snapshots.py`.
