# ltvm backlog

Ideas worth doing, roughly in priority order within each section.
Bugs go in GitHub issues; this file is for features.  When something
here starts, say so in its entry; when it lands, delete the entry.

Sources: the two brainstorms of December 2026 (round 1 in
`~/brainstorm/TRIAGE.md`, round 2 in `~/brainstorm2/TRIAGE.md`) and
`lustre_design_docs/plans/ltvm-test-time/ANGLES.md`.

## In progress

- **LNet routers and multi-fabric clusters** (PR #129, on hold).  A
  router role in `cluster create`, nodes on different LNet networks
  (tcp, o2ib over shmrdma) with routes between them, and multi-rail
  nodes.  Needs a rebase onto master before it can land.

## Next priorities

### A. Portable descriptions of VMs, clusters and test runs

Thin descriptions are in PR #203. Offline archives are in progress
on `portable-archives`.
Keep the workload separate from the cluster description.

Someone else should be able to recreate a developer's setup from one
file.  Use one versioned, human-readable manifest for both exports.
Allow a VM or cluster to be described before any test has run.

Record the effective settings, including defaults.  Cover the ltvm and
QEMU versions, machine type, architecture, kernel and image per node,
CPU and memory, disks, network topology, roles, target placement, Lustre
build options, module parameters, format and mount options.  For a test
run, reuse `inputs.json` for the test versions, order, environment and
random choices.  Say which inputs could not be recovered.

- **Thin.**  Include the exact Lustre source used for each build.  For
  public code a repository URL and tag or branch will do if pinned to
  the resolved commit.  Include local changes and new source files, or
  the source tree itself when there is no public base.  Capture build
  inputs when building and any later test edits when deploying.  Refer
  to large artifacts by digest and say where to fetch or how to build them.
- **Thick.**  Bundle the manifest, source, kernels, images, built Lustre
  and any initial disk contents the run needs.  Load from a file or URL
  on a compatible ltvm host without a checkout, rebuild or further
  download.

Let the recipient inspect the manifest and check host requirements
before creating anything.  Verify the artifacts, report substitutions
and keep credentials out of the export.  Show the sender what source
and disk contents would be shared.

To test both formats, export a mixed-version cluster with local client edits.
Move the public branch and edit the local tree again.  Recreate the
cluster on a second host from each export, with networking to artifact
servers disabled for the thick one.  Compare the source, configuration
and test inputs with the original.

### B. Memory use in large clusters

Scale up full nodes forked by `cluster create` toward 1,000 independent
clients on Sookie.  Track incremental memory and CPU through deployment,
mount, sustained I/O and recovery.  Check server memory, host file
descriptors, addresses and bridge ports at each step.

Defer the minimal client.  With four forks of each kind on Sookie, a
full Rocky client averaged 82 MiB of QEMU PSS in the last minute of
a five-minute write test.  A diskless client averaged 49 MiB.  Both
used stripped modules and repeatedly overwrote a 1 MiB file.  Saving
33 MiB per client on that workload does not justify maintaining a
second guest image and control protocol.

## Performance

Most of round 2 is here.  Already done from it: guests boot tickless,
each VM is bound to one L3 cache group, disks use `cache=unsafe`, and
the six-way measurement settled the tick, binding, mitigations and
memory savers (`docs/VM_EXIT_OVERHEAD.md`).

### Timewarp on one VM

`docs/TIMEWARP.md`; its open limits are under "Known limits" there.

- **Report queue status without ssh.**  Each status probe the queue
  makes over ssh counts as network traffic and stops the clock.  A
  one-way completion signal from the guest (virtio-serial or vsock)
  avoids it.  The same channel is what timewarp for clusters needs to
  take ltvm's control traffic off the cluster network.
- **Any command under timewarp, not only suites.**  `ltvm vm exec` runs
  on ordinary time, and an ssh connection open for the length of the
  command would hold the clock anyway.  `timewarp/guest.py` already takes
  any command, so an option could start it detached and poll: short polls
  3 s apart did not slow a run (recovery-small 138, 22 s with and
  without), an open one did (52 s).
- **Plan timewarp jobs by their timewarp time.**  Chunks are cut by
  ordinary durations, so under timewarp recovery chunks finish in
  minutes while sanity chunks set the tail.  Keep a second timing
  store of wall seconds under timewarp, per subtest, and order jobs by
  it.  Work-bound jobs belong on fast cores, wait-bound ones on wide
  hosts (Sookie's cores are about 3 times slower per thread than this
  desktop's).
- **Count CPU in admission under timewarp.**  Wall time drops and CPU
  per wall second rises by the same factor, so a timewarp queue is
  bound by CPU, not memory.
- **Make each jump cheaper or rarer.**  recovery-small is 94% idle, a
  ceiling of about 16 times, but gets 4.9.  Most suites make 40 to 80
  jumps per skipped second, so an idle Lustre node has a timer every
  10 to 25 ms.  Measure the cost per jump.  If it dominates, wake only
  the CPU whose timer is due.  If the timers are the limit, an option
  to let a jump land a few ms past the next deadline when the
  following timers are that close.
- **Look at the long jumps.**  In round 1, conf-sanity skipped 25 days
  of guest time and lustre-rsync-test 34 hours.  Most likely wait
  loops spinning on a condition that never came (the zombie bug fixed
  since).  A runaway guard is in; what is left is to check that current
  runs no longer do it.
- **Run the flake farm under timewarp too.**  Timer-driven events
  happen much sooner relative to I/O and CPU work, so timewarp is a
  cheap second schedule for races.  Read a failure that only happens
  under timewarp as a possible Lustre bug first.

### Timewarp for clusters

Start once the single VM version is solid in real use.  Every node
moves together, since Lustre compares times across nodes for leases
and recovery.  A jump needs every node idle and nothing on the wire.
Expect shmrdma-sized effort.  Three designs, cheapest to try first:

- **Nest the cluster in one outer VM.**  The nodes run as KVM guests
  inside one VM that runs the single VM timewarp.  The outer kernel
  already knows what the cluster design would have to build: every
  node idle (halted vCPU threads), the earliest timer of any node, and
  packets and disk I/O in flight.  It needs the module to ignore the
  inner bridge and to request a clock update on every inner VM after a
  jump.  It also gives a cluster that is one file to copy, start many
  times, pause and snapshot as a unit.  Measured on Sookie (2026-12-20,
  `~/astra-runs/nested-cost/results.md` on the measuring host):
  replay-single on a 2-node cluster took 1.11 times as long nested
  (threshold 2.5), with the same 181 passes, but 1.75 times the host
  CPU, 1.54 with `-machine hpet=off` on the inner QEMUs.  Inner QEMU
  9.2's 1 kHz HPET wakes the outer VM every millisecond, which would
  cap every jump at about 1 ms, so the design must turn it off.  Busy
  work runs 2 to 6 times slower nested (each inner exit is about five
  outer exits; Sookie has no AVIC), so busier suites and timewarped
  runs will lose more than replay-single did; not measured.
- **Shared page and coordinator** (the "Clusters" section of
  `docs/TIMEWARP.md`).  The offset, each node's idle state and next
  deadline in a page shared by all nodes (ivshmem), one coordinator on
  the host deciding each jump, and a doorbell to wake the others.
  Nothing on the wire: compare each virtqueue's used and available
  indexes in the guest, and make the coordinator the network switch
  (QEMU `-netdev stream`), so "nothing on the wire" means "nothing in
  its buffers".  That exact test also closes single VM gaps.  Move
  ltvm's control traffic off the cluster network (above), and have the
  host hold jumps while it has a command in flight.
- Any design: timewarp holds jumps while a guest has an established
  TCP connection to another address (`guest.external_tcp`), so the
  persistent node-to-node ssh connections the image now keeps
  (ControlMaster) would block every jump.  Exempt them or close them
  between commands.
- **Host-side timewarp through KVM, no guest module.**  Works for every
  guest kernel and for clusters without nesting.  A QEMU patch and a
  coordinator; weeks.  Wanted for a single VM too, to be rid of the
  module, if it is about as fast.  Only the jump has been tried; the rest
  is from reading Linux 6.8 and QEMU 11.2:
  - A vCPU blocked in KVM has nothing pending, so the module's tracking
    of IPIs, timers and runnable tasks goes away.  QEMU knows its disk
    requests in flight and the frames on `user` and `stream` netdevs, but
    not vhost-net's, so start with forks, which have no vhost-net.  The
    fork network's hub sees every frame between nodes and is the place
    for a cluster's coordinator.
  - The guest keeps its own clock source and its vDSO: about 60 ns for
    four time reads, against 332 to 373 on the module's.
  - KVM does not tell QEMU that a vCPU halted.  QEMU would poll the
    per-vCPU `blocking` stat, then take every vCPU out of KVM_RUN to read
    its TSC deadline, move `KVM_VCPU_TSC_OFFSET` and write the deadline
    again so that KVM rearms the timer.  Under HVF and TCG QEMU handles
    the halt itself.
  - It is fast enough.  A small program on /dev/kvm (2026-12-31, 4 vCPUs,
    no QEMU and no Linux guest) took 85 us from one jump to the next on an
    Intel host nested under Hyper-V and 104 us on an EPYC 7551; 16 vCPUs
    took about 220 us.  Past runs made about 70 jumps per skipped second,
    so jumps would cost under 1% of the time they skip.  Most of a jump
    is getting the vCPUs out of KVM_RUN.  Polling every 50 us rather than
    all the time adds about 55 us, and KVM's halt polling adds 90 to 140,
    so turn it off for the VM (`KVM_CAP_HALT_POLL`).
  - Next: the same in QEMU with a Linux guest on a fork's network, one VM.
  - A guest supervisor stays, for the time services and the runaway guard.

### Host and guest cost

- **Guest profile and wake count.**  One guest profile with hardware
  cycles on Sookie (sanity, conf-sanity, recovery-small, sanity-sec),
  and a host count of what wakes halted vCPUs (timer, IPI, virtio).
  Says where the next saving is.
- **A tick only while busy.**  Tickless is now the default; whole
  suites showed no loss, but the November subset was 22% faster with
  a periodic tick.  A tick kept for the first halt after work and
  stopped after that would take both, if the subset gain is real.
  Measure on the subset before building anything.
- **Huge pages under guests.**  78% of guest memory is on 4 KB host
  pages.  Unknown gain; measure.
- **Strip module DWARF for queue guests**, keeping the originals on
  the host for crash analysis.  About 313 MiB less unpacked per deploy.
- **Shared deployed layer per build** (low value).  Deploy once per
  staging hash into a template overlay that later VMs boot on: per
  extra VM 15 s, about 2 host CPU-s once deploys are uncompressed, 289
  MB of disk writes.  Minutes per review queue; bisect and the flake
  farm gain most.  Overlaps memory snapshots.  Design work is template
  invalidation.
- **Decode debug logs only when someone reads them.**  The failure
  collector runs `lctl dk` to text on every node; keep the raw file and
  decode on demand.

### Queue scheduling

- **Start uncommon VM shapes earlier.**  About 10 minutes of a 2 hour
  ZFS queue.
- **Lend free slots to clusters.**  About 18 minutes per cluster
  worker.
- **Keep bisect's snapshot across rounds.**  Each round's queue
  destroys its machines, so every round pays one create, deploy and
  mount per machine.  Matters most for `bisect subtests`, where every
  round runs the same commit.
- **Memory snapshots of shmrdma and p2pmem nodes** (the daemon's RDMA
  state would have to be saved too), failover pairs and PI disks, for
  the queue's `--snapshots`.  Plain cluster shapes work.  It stays
  opt-in: it changes how a
  test's setup happens, and saves only about 30 s a job beside mount
  reuse.

### Test time

- **Cut the shared waits the wait census finds** (A25).  The census
  (`suite run --wait-census`, `suite waits`) is in; what is left is
  running it across the suites and shortening the waits it ranks.
- **Recovery and eviction timeouts tuned for local VMs** (A19):
  TIMEOUT, at_min/at_max, recovery windows.  `suite run
  --short-timeouts` is in; what is left is measuring and tuning it.
  Timewarp keeps the
  timeouts as written, so this matters most for runs without it.
- **Per-job fixed cost** (A8): reformat, teardown, `llmountcleanup`
  when nothing is mounted; fewer, longer chunks.
- **Retest only the failed subtests** (A27).

### Lustre changes that cut test cost

These go to Gerrit as Lustre changes, not into ltvm.

- **Cache the debug log's per-call-site work.**  `libcfs_debug_msg`
  runs strlen, strchr and strrchr on file and function names for every
  message, and a strstr over the format with raw pointers.  8.7% of a
  sanity guest's CPU, and 38% of busy metadata cycles at the ordinary
  mask (77% at full debug).  Production systems with debug on gain too.
- **Smaller LDLM hash heads outside hash debug builds.**  16 MiB of
  kernel memory per MDT.
- **Fewer processes in the framework's local queries.**
- **large-scale 3a's empty first cleanup and statahead's cleanup
  process launches**, about a minute each.

## Coverage and correctness

- **Debug and coverage builds.**  Kernels and Lustre builds that find
  more bugs and say what ran.
  - Debug kernel variants beside rocky10-kasan: lockdep, KFENCE
    and KCSAN (KCSAN builds as a target entry; never run on Lustre
    yet).  kmemleak is already built in, off until `kmemleak=on`.
  - Coverage builds: Lustre with gcov, per node first (KCOV follows a
    task and misses server threads), recording which code each subtest
    reaches.  Feeds test selection: which subtests cover a patch's
    lines, and which add nothing the others do not.
  - Until those exist, a cheap check that a test reached the functions
    it names, through tracefs.
- **Fix-proving runs.**  Run a fix's new test on the parent and on the
  candidate: it should fail on one and pass on the other.  Builds on
  bisect's machinery.
- **Skipped and unexercised test audit.**  Which subtests skip in
  ltvm runs and in autotest, and why, and which run but never reach
  the code they are named for.
- **Pairwise configuration matrix.**  Cluster settings (ldiskfs or
  ZFS, MDT count, network type, distro, nodemap, ...) are too many to
  test in every combination, but most bugs from mixing settings need
  only two of them to interact.  A small set of cluster plans in which
  every pair of values appears at least once (nine plans covered every
  pair).  Needs more reflection first: which settings, which values,
  and what a run of the set should check.
- **Distro coverage** (A24): Autotest runs its groups across many
  client and server distro pairings.  One run can mix two targets
  (`suite queue --server-target`, `cluster create --node-target`); what
  is left is running the set of pairings.
- Smaller ideas include an md RAID geometry fixture, syzkaller, ASan
  for the userspace tools, Pacemaker-managed clusters and a sparse
  possible-CPU mask.

## Application workloads

- **Reproduce a site's I/O workload.**  Turn a sanitized Darshan log
  into a smaller synthetic job.  Preserve shared files, rank placement,
  request sizes, alignment and the read/write mix.  Use DXT traces for
  offsets and timing when available.  Compare the generated job's I/O
  statistics with the original and list what had to be approximated.
- **Distributed checkpoint and restart.**  Have MPI ranks write separate
  shards and publish a generation only after all shards are synced.
  Lose a writer or fail over an OSS during the write and around
  publication.  Restart on different clients and verify every shard of
  the latest complete generation.  Measure the wait for the slowest
  writer and the time to resume work.
- **Workload interference experiment.**  Measure small random reads on
  one client alone, then while another resyncs a mirrored file on the
  same OST.  Repeat with the resync on separate OSTs as a control.
  Compare p99 read latency, longest stall and resync completion time
  under each NRS policy.  Does protecting readers starve the repair?

## Storage emulation

- **Crash-consistent power loss for target disks.**  A host-side block
  layer logs writes and flushes, cuts power at a chosen or random flush
  point, and brings the target back from exactly that state, including
  losing writes the disk acknowledged but had not flushed.  Tests
  ldiskfs and ZFS recovery, `last_rcvd`, llogs and replay against real
  crash states.  The same layer can give misbehaving disks: torn,
  misdirected or dropped writes, and EIO on chosen sectors.  Host side
  because the guest must not be able to tell.  With it, check that
  every write a client saw acknowledged survives recovery.  The trigger
  is there: `vm_power.off` stops the guest between two instructions, for
  `ltvm vm power` and `FAILURE_MODE=HARD` alike.  What it lacks is this
  layer: QEMU ends the requests it has taken, and the host keeps every
  write the disk acknowledged, flushed or not.
- **The host power service, what is left** (`power_api.py`).
  - A real run of a suite queue's fork.  Its way to the service is
    QEMU's `guestfwd`, tested with a hand-made guest on the same network;
    forks need KVM, which the machine it was written on lacked.
  - macOS and WHPX hosts: written for both, run on neither.
  - A client on another host (`cluster create --node-host`) has another
    bridge, so its `POWER_DOWN` still crashes the node over ssh.  Serve
    the cluster on every host that has a node, or forward to the one that
    made it.
  - `/v1/vms/NODE/nics/NIC/down` and `up`, as mob has them, so that a
    test inside the guest can cut a cable.  `ltvm vm link` has the faults
    for NICs on shmrdmad; bridge NICs have `set_link`.
- **Disk performance profiles.**  Latency and bandwidth models for
  targets (seeking disk, stalling SSD, one slow OST), so NRS,
  readahead, grant and stragglers behave as on real systems.  Needs a
  careful plan first: which profiles, how they are checked against
  real hardware.
- **NVMe features.**  Multipath with ANA for dual-ported failover,
  zoned namespaces, NVMe-oF targets.  Mostly QEMU configuration.

## Hardware emulation

- **GPUDirect Storage without a GPU.**  A guest module standing in for
  nvidia-fs, backed by `--p2pmem`, so Lustre's GDS hooks run in CI.
- **P2PDMA GPU memory.**  The same for GPU memory used through the
  kernel's P2PDMA, if Lustre's path for it differs from an NVMe CMB's:
  a device that presents its P2P memory the way a GPU driver does.
- **RISC-V clients.**  A riscv64 client target.  Same byte order as
  x86, so this is about architecture coverage (memory ordering, atomics,
  a third arch's build), not byte swapping.
- **One-way fabric degradation.**  Slow, drop or corrupt traffic in
  one direction only between chosen nodes, for asymmetric failures
  such as LU-21058 and LU-20626.
- **Node freeze and stall.**  `vm freeze NODE --for SECONDS` (QMP stop
  and cont), as cloud live migration does; also widens race windows
  for the flake farm.
- **Timing injection.**  A family of modes that change how fast parts
  of the system run, to change which side of a race usually wins:
  everything uniformly slow (guest time faster than real time), one
  node's clock skewed, jumped or fast, disks only, network only.
  Builds on the timewarp module.  A related mode: a clock that does not
  count time the host denied the VM, so test timeouts stop depending
  on host load and a host can be loaded past its core count without
  timing flakes.  Look for prior art first.  Lower priority for now;
  Patrick has more thoughts on it.

### RDMA and fabric experiments

These are independent projects for networking developers. The first
tests need only the existing RoCEv2 verbs interface. Keep the normal
shared-memory path cheap when experiments are off.

1. **Adapter resources.** Start with a configurable failure of QP
   creation above a chosen size, returning `ENOMEM` even though the
   request fits the advertised limits. Compare this with lowering
   `max_qp_wr` on the same NIC. Trace the requested depth, each retry
   and the depth o2iblnd remembers on reconnect. Then account for QP
   and CQ memory, registrations and pinned bytes across connections
   per device. Test concurrent allocation, rollback and reclamation by
   disconnecting clients and connecting replacements. Collect real
   adapter attributes before giving a set of limits a hardware name.
2. **Operation control.** Add one-shot rules to the daemon control
   socket. Match a device, peer, QP, opcode, occurrence and phase.
   Return a rule ID and emit a timestamped event with the actual QP,
   work request and phase. Let a test wait for the event and release,
   disconnect or leave the operation pending until a bounded timeout.
   Use the same wait and release interface for storage and recovery
   tests. Cancel rules on teardown and distinguish reused QP numbers.
   Hold the QP without blocking a worker or copying the bytes again.
   o2iblnd normally chains unsignalled WRITEs to a signalled SEND.
   Test after the last copy before SEND, after remote delivery before
   local completion, and after CQ publication before notification.
   Verify remote data, ordering, polling versus interrupts, exactly
   one retirement and progress on a separate connection.
3. **Receiver stalls and reset.** Withhold receive buffers for SEND
   and WRITE with immediate data. Plain RDMA WRITE needs no posted
   receive. Test retry, release and exhaustion. Reset one adapter
   with work outstanding. Check the guest events, flushed work,
   reconnect, data integrity and continued I/O over another rail.
4. **Shared uplinks.** Put a bounded queue and a rate in each direction
   between groups of shmnet and shmrdma ports. Charge bulk data to
   the direction it moves, including READ responses. Compare clients
   writing to one OSS and several OSSes at the same offered load.
   Compare two rails on separate uplinks and a shared uplink, then
   degrade one rail. Record bytes by rail, queue occupancy, wait time
   and small RPC latency alongside bulk throughput.
5. **Topology.** Generalize uplinks to a graph of ports and switches
   with fixed routes, propagation delay, bandwidth, buffer size and
   scheduling per output. Start with two leaves and a spine. Verify
   that only paths sharing a bottleneck interfere. Fail one uplink,
   then a rack, and compare carrier loss with a silent internal fault.
   Split large transfers into scheduling units before drawing conclusions
   about competition between bulk traffic and short RPCs.
6. **Transport models and validation.** For RoCE, model ECN marking,
   congestion feedback and PFC separately. Native IB needs per-virtual-lane
   credits and arbitration. A native IB guest also needs IB addressing,
   partition membership, IPoIB and path resolution. Start with static
   paths if a test needs that guest behavior. Add subnet management
   only for tests that need discovery or route changes. Compare each
   model with a documented hardware configuration under isolated load,
   incast and mixed traffic. Publish discrepancies and repeatability
   before using simulated timings to predict hardware performance.

## Debugging and observability

- **Live memory dump without killing the VM.**  QEMU's
  `dump-guest-memory` writes a vmcore of a hung node for lustre-crash,
  and the node keeps running.  A panic is already dumped this way
  (`host_dump.py`), but a hung node still has to be panicked with
  `vm nmi`, which reboots it.  What is left is a `vm dump` command
  that calls `host_dump.write_dump` on a running guest and lets it go
  on (QEMU pauses it for the seconds the dump takes).
- **`ltvm vm gdb`.**  Attach to QEMU's gdb stub with vmlinux, the
  Lustre modules' symbols and the kernel's gdb scripts loaded.  drgn
  covers reading state (live inside the guest through /proc/kcore, or
  a vmcore from the dump above); it cannot stop, step or set
  breakpoints, which is what the gdb stub adds.
- **Packet capture across a cluster.**  Capture on the host taps and
  decode with Wireshark's Lustre dissector; shmrdma traffic needs a
  hook in the daemon.
- **Merged debug logs.**  `lctl dk` from every node merged into one
  timeline.
- **Performance gate on counts.**  Compare RPCs per MiB and kernel
  instruction counts between builds instead of wall time: instruction
  counts varied 1.3% between runs where wall time varied 24%.

## Lifecycle

- **Aged filesystem images.**  Keep reusable MDT and OST disk sets from
  real older releases.  Build each release once with a compatible
  kernel and cache the artifacts.  Start with one old release, fill and
  delete files repeatedly, vary layouts, approach capacity and upgrade
  in place with `suite upgrade`.  Save the disks at each stage with the
  recipe, versions and expected contents.  Give each test a writable
  copy so it can check upgrade, migration, resync or LFSCK without
  rebuilding the old release or repeating the aging workload.
- **Rolling upgrades.**  Upgrade servers and clients one node at a
  time while a workload runs.  Interop queues cover mixed releases,
  not the move between them.
- **Clusters spanning more than one host** (issue #32): for example
  x86_64 servers with aarch64 clients on another machine.  PR #122
  (`--node-host`) is open for this.  Do it together with spreading one
  suite queue or flake farm over several hosts (both run only on the
  host they start from today), so the two use the same notion of a
  remote host.
- **Vanilla kernels** (issue #3): the `mainline` target builds
  kernel.org releases; what is left is the user's own kernel tree or git
  ref.
- **Configure probe audit** in `ltvm build check`: find configure
  probes that give the wrong answer for the kernel being built.  Its
  first run found the ldiskfs dir_rec_len probe bug (in the garage).
- **Mainline release candidate canary.**  `--kernel latest` on the
  `mainline` target takes the newest rc; what is left is running it on
  each rc as it comes out, so kernel API breaks show up before
  the release.
