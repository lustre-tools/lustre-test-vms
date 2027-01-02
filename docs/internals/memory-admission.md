# Host memory: which guests may start

Read this before changing whether a VM or cluster may start:
`mem_packing.py`, `mem_pool.py`, `mac_host.py`, `refusal_log.py`,
`resource_estimate.py`, `meminfo.py` (the one reader of `/proc/meminfo`),
`host_memory.py` (what a cgroup's limit leaves, the budget and the
reserve) and `admission.py` (whether a VM fits, and the wait for
room); or the `[memory]` keys of `/etc/ltvm.conf`.  How a guest comes to hold less
memory is in [guest-memory.md](guest-memory.md), the suite queue's
watcher, the share between queues and `ltvm host capacity` in
[queue-host-sharing.md](queue-host-sharing.md), and how starts wait
their turn in [vm-launch.md](vm-launch.md).

## The three modes, and the reserved count

The default is pooled packing (below; `mem_packing.DEFAULT_MODE`);
`[memory] packing = reserved` or `measured` (Linux) chooses another.  On
macOS pooled packing covers the suite queues' guests only (Pooled
packing on macOS, below). Under the reserved count, `create` and `start`
admit a VM only when the running VMs' `-m` plus its own fit MemTotal
less a reserve (`admission._memory_shortfall`): 25%, at least 1 GiB and
at most 8 GiB (`_memory_reserve`).  It was 1 GiB or 10%, which let a 24
GiB Mac admit 22 GiB of guests beside its podman machine and desktop
apps and swap until the podman machine could not start.

`[memory] reserve` in `/etc/ltvm.conf` (`site_config.path()`;
`LTVM_SITE_CONFIG` moves it, and the tests point it at a file that does
not exist) replaces the default: MiB, `NM`/`NG`, or `N%`, read raw since
configparser would take `%` for interpolation.  It is host-wide, not
per-user, because the budget counts every user's guests.

`[memory] overcommit` there multiplies the budget for the sum, never for
one VM: of several that start together, the largest is held to the
budget and the sum to the limit.  It is 1.0 unless set, for hosts running
KSM; a value below 1.0 or not a number warns once per process and counts
as 1.0.  In a container MemTotal is the host's, so the budget is the cgroup's
`memory.max` when that is smaller (`host_memory.memory_budget`).

`ltvm list` reports the same budget (`mem_available_mb`, `mem_free_mb`
in `--json`).  `cluster create` asks for all its nodes at once before it
makes any (`admission.room_for`), by the same checks as one VM, and holds
their room until the last one runs.  Nodes that need more than the host
would have free with nothing running are refused at once, whatever
`--wait` says.  Under pooled and
measured packing `mem_available_mb` is the `-m` ceiling (the budget
times `packing_cap`, or times `overcommit` when that is larger) and
`mem_free_mb` is what the running VMs leave of it.  Neither is the room
for new guests; under pooled, `ltvm host capacity` reports that.

### The podman machine, and the live check

On macOS the budget also counts the invoking user's applehv podman
machines at their configured `Resources.Memory`, running or not
(`host_memory.podman_machine_memory`, read from the machine's JSON file
under `$XDG_CONFIG_HOME` or `~/.config`, not `podman machine inspect`,
since `--wait` polls it and sudo would ask root's podman; inspect is the
fallback when no file is found and ltvm is not root).

On 2026-12-01 a 48 GiB Mac admitted 24 GiB of guests, then a 16 GiB
podman machine build and the desktop took the rest, and WindowServer
stalled.  `list` shows the podman machine's memory as `mem_podman_mb`.

When the count passes, `_live_shortfall` checks the host's live numbers
(`live_memory`: MemAvailable, or `kern.memorystatus_level` and
`kern.memorystatus_vm_pressure_level` on macOS): pressure must be below
critical (warning lasts hours on a busy Mac), and available less what
the running guests may still fault in (`-m` less resident,
`resident_mb`: footprint(1)'s figure on macOS, which counts compressed
pages that RSS leaves out; divided by `[memory] overcommit`; a guest
whose size cannot be read counts whole) less 1 GiB must hold the new
`-m` (`live_headroom`).  The reserve is not taken off again there: what
is in use is already out of the available figure.

In a container the count uses the cgroup's `memory.max` but the live
check the host's MemAvailable.  A cluster's nodes are checked as a sum
there too. Linux PSI is not read.  Nothing acts after a launch: a
guest admitted with room can still be squeezed later.
`tests/conftest.py` stubs both host readers.

## Measured packing

`[memory] packing = measured` in `/etc/ltvm.conf` (`mem_packing.py`;
`reserved` is the count above) is for hosts that only run guests.
`settings()` returns None (reserved count, with a note) unless host KSM
is running, because the hold below is what KSM leaves. `memory_budget()`
then takes the larger of `packing_cap` (3) and `overcommit` as the
overcommit, so the `-m` sum is a hard cap, and `live_headroom` becomes
`_measured_headroom`: MemAvailable less the reserve (not the 1 GiB
floor) less what each running guest may still grow into, `packing_hold`
(0.5) of its `-m` less its PSS from `/proc/<pid>/smaps_rollup` (PSS, not
RSS, because KSM's shared pages are divided among the guests that map
them; another user's QEMU, whose smaps_rollup is unreadable, falls back
to its RSS from `statm`).  The new guest needs room for its expected
hold (`admitted_mb`).

`live_admits()` decides for `create` and `cluster create` alike, and
also admits whatever `_reserved_room` (the reserved count's live check)
would, so measured never packs tighter than reserved; on Sookie, with
KSM off and other users' guests, it once admitted 3 of 40.  An unmerged
guest (`unmerged_ram`) is expected to hold all of its `-m`.

Memory PSI `some avg10` above `packing_psi` (5) makes the pressure
critical, which refuses every launch until it falls.  CPU too, in
`_cpu_shortfall`, called after the memory check in the launch loop:
running vCPUs plus the new guest's at most `packing_vcpu_ratio` (1)
times the CPUs in this process's affinity, and CPU PSI `some avg10` at
most `packing_cpu_psi` (5).  The reserved mode checks no CPU.  Linux
only.

The defaults come from the design docs'
`plans/ltvm-test-time/research/free-page-reporting.md`: rocky9 guests
running sanity, sanityn and recovery-small with KSM, where tests slowed
past about one vCPU per host thread.

## Pooled packing

`[memory] packing = pooled`, the default (`mem_pool.py` for admission,
`mem_watch.py` for the watcher's state machine and the evictability
file, `queue_watch.QueueWatch` for its actions).

### Guests a queue may evict

Guests are counted by whether a queue may evict them
(`mem_watch.evictable(owner, name)`): the owner is `suite-queue:<qdir>`
and `<qdir>/memory-watch.json` (WATCH_FILE, written by
`QueueWatch.heartbeat` at start and every tick, removed by `stop`) names
a live pid whose start time matches, is under FRESH_S (30 s) old, and
does not list the VM among `protected` (the machines and nodes of
`no_evict` jobs).  Anything else, an unreadable file included, is not
evictable.

`live_admits(..., owner=)` takes the new guests' owner
(`_live_shortfall` passes `vm.owner_id`; a cluster's nodes carry the
cluster's).

### What each guest counts at

`admission.pooled_room` builds `mem_pool.Guest`s from `_running_vms`
(`evictable` as above, `node` when the VM is in a cluster record) and
`Tenant`s (`foreign_qemus`: QEMUs not in ltvm's VM dir, at their RSS;
`builds`: `libpod-*.scope` cgroups whose processes include make, cc1, ld
or rpmbuild, at `BUILD_MB` (2 GiB) or their anon, kernel and shmem
memory plus a quarter, whichever is more, within `memory.max`), then
`plan()`, whose new guests are `mem_pool.New`: each
evictable guest counts at the larger of what it holds now (`held_mb`:
RSS less its KSM-merged pages times the share of merged pages that are
copies, within about 10% of PSS and without the 17 ms smaps_rollup read)
and its kind's share of `-m`, and adds its variance to the margin.

Every other guest counts the same way once it has settled (SETTLED_S,
300 s), except on macOS.  Before that, and as a new guest
(`Room.fixed`), it counts at the larger of its hold and `fixed_share()`
of its `-m`: the worst case (`PEAKS`, 0.86 single and 0.79 node, with
KSM merging; 1.0 without) divided by `[memory] overcommit`, but not
below its kind's share; or for a running one `packing_others` of it when
set.

One that starts from a saved state, new or running (`New.resumed`,
`Guest.resumed`, from `-incoming` in its QEMU's command line), has settled
at once, since the worst case of a young guest is its boot.  Creates mark
those (`VMInfo.resumes`): all but the first of a kind that has no
[saved boot](saved-boots.md).  New ones that start together share one swing,
as a cluster's nodes do, so a big create gains little by this, and many
creates one after another a lot: 26 VMs of 2 GiB in place of 10 on a 24 GB
host with 20 GB available.

An unmerged guest needs all of its `-m` to start; settled, it counts at
the share a guest holds without KSM (`PRIORS[(False, kind)]`, its
measured share kept apart as "single no-ksm"), with all of its `-m` as
its worst case whatever `overcommit` and `packing_others` say.  A
queue's unmerged guest, and a queue's fork (`Guest.forked`), whose size is
its measured budget, always count whole.

### Swap, swing, and why

The share is of the memory a guest uses, swapped out or not, so a
settled guest is expected to grow to it less its `VmSwap`: it left those
pages alone, and they are in its swing instead. A queue's guests get no
such credit, since a queue that filled the host until it swapped would
then admit more.

What a settled guest may still take to its worst case is its `swing`,
added up per cluster; a foreign QEMU's (once it has run SETTLED_S;
before that it is growth) is `packing_foreign` (0.25) of the `-m` it has
not touched, added up over all of them, since ltvm cannot tell which are
one cluster (one of Sookie's three took 8.6 GB in 15 minutes); and a
build's what is left to `packing_build_mb`.  Only the biggest of these
sums counts (`Room.swing`), in the margin: any of them may go to its
worst case, not all at once.  A queue's guests have none, since the
watcher evicts them.

Until 2026-12-26 every guest a queue may not evict counted at its worst
case for as long as it ran, and every foreign QEMU and build at all it
might take: on Sookie 33 such guests, 3 libvirt VMs and 9 queue guests
that held 32 GB were counted at 72, and nothing could start with 48 GB
available.  Until 2026-12-29 swapped out memory counted as growth to
come and settled `--no-ksm` guests at their whole `-m`: 25 guests there,
most of them idle for days, and 8 `--no-ksm` ones that held 11 GB were
counted at 32, and nothing could start with 34 GB available.

### Shares

The share (`expected_shares`) is the `PRIORS` mean, moved by what the
settled guests use now, `VmSwap` included, where at least three have
settled: their own mean when that is higher, and when it is lower the
mean of both, the prior weighing as LEARN (10) guests, no lower than one
standard deviation under it (macOS keeps the prior as the floor). Guests
whose KSM merges cannot be read (another user's) are left out
(`swapped_mb` gives None).  All are shares of `basis(-m)`, which is `-m`
but no less than `PRIOR_MEM` (2048): the priors were measured on 2 GiB
guests, and a smaller one holds about what they did, so a 1536 MiB guest
is expected to hold its share of 2048 MiB, up to all of its own
(`expected_share`).

A guest booted with guest reclaim's arguments (`Guest.reclaim`, from
`guest_reclaim.booted_with()` reading its QEMU's `-append`; a new
guest's from `guest_reclaim.expected()`, passed as `plan(..., reclaim)`)
takes `RECLAIM_PRIORS` (0.27 single, 0.22 node) while KSM merges, and
its measured share is kept apart ("single reclaim"); its worst case
stays `PEAKS`.

`ksm_merging()` decides which priors and worst case apply: `run` is 1
and either `pages_sharing + ksm_zero_pages` is at least KSM_SAVES (15%)
of the QEMUs' RSS (`host_ksm.guest_pages`), or `host_ksm.scan_estimate`
of that memory (of `host_pages()` with no guests) is within
`host_ksm.SLOW_SCAN_S`, the doctor's line.

### The margin and the reserve

The margin is the root of the sum of two squares, `packing_k` (3)
standard deviations of the pooled guests' summed hold and the biggest
swing, plus `RISE_MB_S` times `packing_react` (4 s) times the square
root of the pooled guests' count, and never more than the evictable
guests' own margin and everyone else's worst cases.

On 100 GB of room, 78 evictable 2.5 GB guests fit with KSM merging (135
with guest reclaim, 52 without KSM); 77, 133 and 51 settled ones that
nobody evicts; 46 of those started at once (40 without KSM, the reserved
count's figure). The design docs'
`plans/ltvm-test-time/scripts/pool_backtest.py` replays the rule against
recorded runs; run it after changing the arithmetic.

Pooled admission's default reserve is 25% capped at 4 GiB
(`_memory_reserve(total, pooled=True)`, `_POOLED_RESERVE_CAP_MB`; an
explicit `[memory] reserve` wins), held back from MemAvailable where the
reserved count's live check held 1 GiB, so a desktop whose other
programs hold memory admits up to 3 GiB fewer; the tests that pin the
reserved count use the `reserved_packing` fixture in conftest.

The priors are in mem_pool's docstring with their data (the design docs'
`plans/ltvm-test-time/scripts/ksm_compare.py` and `pack_priors.py`).
`cap` defaults to 4, KSM is not required, and there is no reserved-count
fallback, which would admit under the watcher's lines.

### CPU

CPU under pooled is `_pooled_cpu_shortfall`, not measured's vCPU count.
For an evictable guest the launch loop reads `mem_packing.cpu_busy()`
(the busy share of `/proc/stat` over CPU_WINDOW_S, 2 s, taken before the
launch lock, plus what the guests let through since it began are
expected to burn), and busy times the CPUs plus `mem_pool.CPU_PRIORS`
for the new guest (0.72 single, 0.62 cluster node: mean host CPUs burned
by a 4 vCPU guest's QEMU while testing on Sookie) must stay within
`packing_cpu_target` (0.85) of `host_cpus()`.  CPU PSI some avg10 must
be under `packing_cpu_psi`, 20 by default in pooled (Sookie sat at 7 to
13 at 70 to 100% busy), and the vCPU sum under `packing_vcpu_ratio`, 8
by default in pooled, a ceiling only (256 guests of 4 vCPUs on 128
threads, past the CPU target).  An unreadable `/proc/stat` leaves the
PSI and ceiling checks.  Any other guest skips the busy sample and the
PSI check, as the reserved count checks no CPU, and is held only to the
ceiling. `tests/conftest.py` stubs `cpu_busy` to None.

## Pooled packing on macOS

`mac_host.py` has the readers, through ctypes: Mach host statistics,
libproc, and `footprint --vmObjectDirty` for what a QEMU holds (0.15 s
for five, one call for all of them, kept HELD_AGE_S).  `phys_footprint`,
which `top` and Activity Monitor show, is wrong for a guest: it counts
guest RAM once for QEMU and once for the guest, and not what
`hvf_release_ram` gave back (1664 MiB for a fork whose exit gave the
host 963; vmObjectDirty said 989).  Available memory is
`mac_host.available_mb`, what is unused without compressing anything;
`kern.memorystatus_level` counts all that could be compressed, 57% of a
24 GiB Mac with 6 GiB unused, and stays in `LiveMemory.compressible_mb`
for the reserved rule.  What differs from Linux:

- **Guests nobody may evict** (`admission.macos_fixed`) keep the reserved
  count: `fixed_count` sums the `-m` of the running guests like them and
  the podman machine at its configured size, against MemTotal less the
  reserved count's reserve, and `_reserved_room` is their live check.
  Nothing can make room for the podman machine once they are in, and no
  KSM shrinks them.  Queue guests are left out of the sum, since their
  watcher evicts them.
- **Shares**: `mem_pool.MAC_PRIORS`, for a guest whose QEMU gives memory
  back (`mem_pool.reclaims`; the reporting order alone is guest reclaim
  there), and `disk_usage.queue_memory`.  With another QEMU the no-KSM
  priors apply.
- **Reserve**: 6.25%, 1 to 4 GiB, for admission and for the watcher's
  lines (`watch_reserve`).  macOS compresses idle memory to keep several
  GiB of file cache: with nine guests on a 24 GiB Mac available memory
  stayed above 4.5 GiB and nothing was swapped (2026-12-23).
- **Ceiling** (`admission.pooled_ceiling`): what is available recovers as
  the host compresses and swaps, so it cannot stop admission alone.  What
  the guests, the podman machine and other QEMUs are counted at, which is
  uncompressed, must also fit MemTotal less the reserved count's reserve.
- **Watcher**: no PSI; macOS's critical pressure level counts as hard,
  and `packing_swap_soft` reads its swapouts.  Build containers are
  inside the podman machine, so it freezes none; `podman_tenants` counts
  a running machine as a foreign QEMU.
- **Forks**: pages a fork still shares with its template are file cache
  and count in nobody's hold, so a new fork holds almost nothing.  Its
  budget comes from the priors (`vm_fork._budget`), and no worker is
  measured.

Merging guests' memory in QEMU, as KSM does, is not worth building:
between two forks running sanity and recovery-small, equal 16 KiB pages
beyond what forking shares were 4% of what they held, nearly all of it
inside one guest (18% at 4 KiB).

## Refusals are logged

`refusals.jsonl` in the VM directory (`refusal_log.py`) has a JSON line
for every VM or cluster this host refused for want of memory or CPU, and
for every one that waited a minute or more: the message the user saw,
how long it waited, whether it started, and what each running guest
held, had swapped out and had burned in CPU, which tells the idle ones.
A suite queue's guests are left out. It is there to show whether idle
VMs keep others out before anything is built to reclaim them.
