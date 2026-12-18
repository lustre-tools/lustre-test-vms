# ltvm backlog

Ideas worth doing, roughly in priority order within each section.
Bugs go in GitHub issues; this file is for features.  When something
here starts, say so in its entry; when it lands, delete the entry.

## In progress

- **Cluster-wide memory snapshots.**  Save every node of a mounted
  cluster (RAM, device state, disks) together and restore it in
  seconds, many times from one snapshot.  Removes the ~150 s cleanup
  and setup a test run pays, and makes reproduction retries and bisect
  steps cheap.  (Test-time angle A18.)
- **Flake farm.**  Run one subtest many times across many VMs until it
  fails, freeze the failing nodes, capture logs and a live memory dump,
  and report the failure rate.
- **Virtual clock (single VM first).**  When every vCPU is idle and no
  I/O is in flight, jump the guest clock to the next timer, so sleeps,
  recovery windows and timeouts cost no wall time while the guest sees
  them pass at full length.  Opt-in.  Fable's prototype ran
  replay-single 3.3 times and recovery-small about 7 times faster
  (`~/brainstorm/fable/notes/`).  Clusters need every node idle and
  nothing on the wire between them.

## Higher priority

- **Slow-world debugging mode.**  Run guest time uniformly faster than
  real time, so all work (CPU, disk, network) looks k times slower to
  Lustre and to the tests.  This does not save time; it shakes out
  code and tests that assume something "always finishes" within a
  timeout instead of waiting for it.  Later: slow one component at a
  time (one node's clock, disks only, network only) to change which
  side of a race usually wins.  Builds on the virtual clock module.
  Patrick has more thoughts on this one.
- **Coverage builds.**  Build Lustre with gcov (or kcov) and record
  which code each subtest touches.  Feeds the test-selection work
  directly: which subtests cover a patch's lines, and which subtests
  add nothing the others do not.
- **`ltvm bisect`.**  The N-way parallel bisect we now run by hand:
  several commits per round, each built and tested on its own VM,
  spread over this host and Sookie.  An 8 way split finds the culprit
  in 3,000 commits in about 4 rounds instead of 12.  Cluster snapshots
  make each step cheaper.
- **LNet routing follow-ups** (docs/LNET_ROUTING.md).  lnet-selftest
  on routed clusters (its groups match NIDs on the single NETTYPE, so
  they come out empty); `--failover` with @NET lists (the framework
  gives targets a failover NID on the management network); routed
  IPv6 (every net shares one /64); restoring routes after a test runs
  `lnetctl lnet unconfigure` in place.

## Test time

From `lustre_design_docs/plans/ltvm-test-time/ANGLES.md`, the angles
not yet done or dropped.

- **Retest only the failed subtests** of a run, not whole sessions
  (A27).  Autotest spends 8% of review hours in failed sessions.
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
  because the guest must not be able to tell.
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
- **Per-node clock control.**  Skew, jump or speed up one node's clock,
  for lock and request timeouts, recovery windows and cross-node time
  comparisons.  Needs a careful plan: which behaviour each case checks.

## Debugging and observability

- **Live memory dump without killing the VM.**  QEMU's
  `dump-guest-memory` writes a vmcore of a hung node for lustre-crash,
  and the node keeps running.  Today it is NMI and kdump, which kills
  the state being watched.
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
- **More debug kernel variants.**  lockdep, kmemleak and KFENCE,
  beside rocky10-kasan.

## Lifecycle

- **Rolling upgrades.**  Upgrade servers and clients one node at a
  time while a workload runs.  Interop queues cover mixed releases,
  not the move between them.
- **Clusters spanning more than one host** (issue #32): for example
  x86_64 servers with aarch64 clients on another machine.
- **Vanilla kernels** (issue #3): build Lustre against an unpatched
  upstream kernel, as Lustre supports for clients and some servers.
- **Trim unused drivers from the kernel config** (issue #30): GPU,
  sound, media, wireless and staging, at the next deliberate kernel
  hash bump.
