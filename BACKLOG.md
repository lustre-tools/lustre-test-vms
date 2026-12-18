# ltvm backlog

Ideas worth doing, roughly in priority order within each section.
Bugs go in GitHub issues; this file is for features.  When something
here starts, say so in its entry; when it lands, delete the entry.

## In progress

- **LNet routers and multi-fabric clusters.**  A router role in
  `cluster create`, nodes on different LNet networks (tcp, o2ib over
  shmrdma) with routes between them, and multi-rail nodes.

## Higher priority

- **Virtual clock for clusters.**  Start once the single VM version
  is solid in real use.  The single VM virtual clock
  (`docs/VIRTUAL_CLOCK.md`) skips guest time when every vCPU is idle.
  A cluster needs the offset, each node's idle state and next deadline
  in a page shared by all nodes (QEMU's ivshmem), one coordinator
  (probably the host) deciding each jump, and a doorbell to wake the
  other nodes after it.  Every node moves together, since Lustre
  compares times across nodes for leases and recovery.  A jump needs
  every node idle and nothing on the wire: each node counts packets
  sent and received on the cluster network, and the totals must match
  (shmnet makes this easier, since ltvm owns that transport).  Outside
  work must be visible: move ltvm's control traffic off the cluster
  network (vsock or virtio-serial) and have the host hold jumps in the
  shared page while it has a command in flight, so that only
  unexpected traffic blocks jumps.  Expect shmrdma-sized effort: a few
  days across several models, with Codex review.  The design note is
  the "Clusters" section of that doc.  The single VM version's open
  limits are listed under its "Known limits".
- **Cluster snapshots for `ltvm bisect`.**  Each bisect run, and each
  `bisect subtests` case on its fresh VM, pays create, deploy and mount;
  restoring a mounted snapshot would cut that.
- **Debug and coverage builds.**  One line of work: kernels and
  Lustre builds that find more bugs and say what ran.
  - Debug kernel variants beside rocky10-kasan: lockdep, kmemleak,
    KFENCE and KCSAN (KCSAN builds as a target entry; never run on
    Lustre yet).
  - Coverage builds: Lustre with gcov, per node first (KCOV follows a
    task and misses server threads), recording which code each subtest
    reaches.  Feeds test selection: which subtests cover a patch's
    lines, and which add nothing the others do not.
  - Until those exist, a cheap check that a test reached the functions
    it names, through tracefs.
- **shmrdma with per-device adapter limits.**  Let each shmrdma device
  advertise its own queue and work request limits, so o2ib's queue
  sizing and its fallbacks run against more than one adapter shape.
- **Flake farm follow-ups** (docs/FLAKE_FARM.md).  Spread one farm
  over two hosts (the suite queue cannot either); have lustre-crash
  open kdump-format dumps (it does not pass the arch to drgn; ELF works);
  stop an iteration cap exactly instead of up to one batch per worker
  over.

- **Memory snapshot follow-ups** (docs/CLUSTER_SNAPSHOTS.md).  Run
  failover pairs, SoftRoCE and extra NICs, aarch64 and preallocated
  disks, which are allowed but untested; support shmrdma and p2pmem
  nodes (the daemon's RDMA state would have to be saved too); take the
  deploy lock in start, stop and set, and write the cluster record
  before cluster deploy releases its node locks.  For the queue's
  `--snapshots`: run it on cluster shapes and the full single VM set,
  see a crash dump from a restored guest, and decide whether it becomes
  the default.

## Test time

From `lustre_design_docs/plans/ltvm-test-time/ANGLES.md`, the angles
not yet done or dropped.

- **Parallel-safe subtests at once on one mounted VM** (A17).  A trial
  ran 17 at a time, ~3,100 passes, no failures; large for subtests
  that mostly sleep.
- **Wait census** (A25): hours of a run spent in sleeps, polls and
  timeouts, by call site and framework helper, then cut the shared
  waits.
- **Recovery and eviction timeouts tuned for local VMs** (A19):
  TIMEOUT, at_min/at_max, recovery windows.
- **Per-job fixed cost** (A8): reformat, teardown, `llmountcleanup`
  when nothing is mounted; fewer, longer chunks.
- **Ready images for every VM after the first** of a shape, not only
  some (suite queue follow-up).
- **Density mode** (A26): pack VMs by measured host memory (KSM, free
  page reporting) instead of reserved size, opt-in on dedicated test
  hosts only.
- **Skipped and unexercised test audit.**  Which subtests skip in
  ltvm runs and in autotest, and why, and which run but never reach
  the code they are named for (sanity 77n passes with T10 checksums on
  the client while osd-ldiskfs's integrity path never runs, because no
  test disk carries protection information).
- **Random test order.**  Run a suite's subtests, or a given list,
  in a random order from a recorded seed, so a failing order can be
  replayed.  auster and the suite scripts run subtests in file order
  whatever ONLY lists, so this needs either test-framework support or
  one invocation per subtest; choose by measured cost.  A long-term
  goal: it will turn up many test-framework and Lustre order
  dependencies, and fixing those is separate work.  When building it,
  only implementation bugs matter; do not chase or report the
  failures it finds.  Start after the snapshot, virtual clock and
  bisect PRs land, since they touch the same code.
- **Pairwise configuration matrix.**  Cluster settings (ldiskfs or
  ZFS, MDT count, network type, distro, nodemap, ...) are too many to
  test in every combination, but most bugs from mixing settings need
  only two of them to interact.  Pick a small set of cluster plans in
  which every pair of values appears at least once (the brainstorm
  found nine plans covered every pair).  Good idea, needs more
  reflection first: which settings, which values, and what a run of
  the set should check.
- **Distro coverage** (A24): Autotest runs its groups across many
  client and server distro pairings; an ltvm run uses one target.

## Storage emulation

- **Crash-consistent power loss for target disks.**  A host-side block
  layer logs writes and flushes, cuts power at a chosen or random flush
  point, and brings the target back from exactly that state, including
  losing writes the disk acknowledged but had not flushed.  Tests
  ldiskfs and ZFS recovery, `last_rcvd`, llogs and replay against real
  crash states.  The same layer can give misbehaving disks: torn,
  misdirected or dropped writes, and EIO on chosen sectors.  Host side
  because the guest must not be able to tell.  With it, check that
  every write a client saw acknowledged survives recovery.
- **NVMe protection information on OSTs.**  QEMU NVMe namespaces with
  T10 PI metadata as ldiskfs OSTs, so osd-ldiskfs passes guard tags to
  the device; the default disk wrapping (dm-flakey) hides the
  capability.  Fable and Astra both got it working; mixed OSTs exposed
  the sanity 77k to 77n test bug now in the garage.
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
  Builds on the virtual clock module.  Look for prior art first.
  Lower priority for now; Patrick has more thoughts on it.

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

- **Rolling upgrades.**  Upgrade servers and clients one node at a
  time while a workload runs.  Interop queues cover mixed releases,
  not the move between them.
- **Clusters spanning more than one host** (issue #32): for example
  x86_64 servers with aarch64 clients on another machine.
- **Vanilla kernels** (issue #3): build Lustre against an unpatched
  upstream kernel, as Lustre supports for clients and some servers.
- **Configure probe audit** in `ltvm build check`: find configure
  probes that give the wrong answer for the kernel being built.  Its
  first run found the ldiskfs dir_rec_len probe bug (in the garage).
- **Mainline release candidate canary.**  Build Lustre against each
  mainline rc as it comes out, so kernel API breaks show up before
  the release.
- **Trim unused drivers from the kernel config** (issue #30): GPU,
  sound, media, wireless and staging, at the next deliberate kernel
  hash bump.
