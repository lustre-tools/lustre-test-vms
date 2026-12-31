# Suite queues on a shared host: watcher, evictions, fair share, status

Read this before changing `mem_watch.py`, the memory half of
`queue_watch.py`, `queue_share.py`, evictions in `queue_collect.py`, the
queue registry, or what `ltvm suite queue --status` (`queue_control.py`)
and `ltvm host capacity` (`host_capacity.py`) print.  How pooled packing
counts guests is in [memory-admission.md](memory-admission.md); the disk
watcher is in [queue-runner.md](queue-runner.md).

## The memory watcher

The watcher (`QueueWatch`, a thread `Queue._run` starts when the mode is
pooled) reads `mem_watch.read_host` every POLL_S (2 s) and `Watch.step`
returns actions: pause (QMP `stop` on every node of the machine;
`cgroup.freeze` for a build), resume (`cont`, `thaw`) and kill (SIGKILL
each node's QEMU; `cgroup.kill`).  Candidates are only the queue's own
running jobs' machines and the build containers its own deploys started:
`build_budget.container_command` passes a `suite-queue:` `LTVM_OWNER_ID`
into the container's environment, and `mem_pool.build_owner` reads it
back from `/proc/<pid>/environ`.  Other builds count at their limit and
are never frozen or killed.  When the host is hard or kill and there is
no candidate, `QueueWatch.tick` logs it once per spell and records a
`hold` event; `admitting()` stays false, so creates wait, and nothing
else is touched.

Lines: soft (`packing_soft`, default `host_memory.watch_reserve()`, the
reserved count's reserve with its 8 GiB cap, not pooled admission's 4
GiB, so Sookie keeps 8, 4 and 2 GiB), hard (half), kill (a quarter),
resume halfway between hard and soft.  Under soft, or swap-out over
`packing_swap_soft` MB/s or memory PSI some over `packing_psi`,
`admitting()` is false and `Machines.gate` holds every create; creates are
also spaced `packing_stagger` (5 s) apart, but not forks, which do not
boot, deploy or format.  Under hard (or PSI full over
`packing_psi_hard`) it pauses a build, else the queue job with the least
work; a further pause needs another FALL_MB fall.

Under kill it kills the paused candidate with the least work, or the
running one with the least when none is paused.  It also kills a
candidate paused `packing_pause` (60 s) while still hard, or
`STUCK_PAUSES` (3) times that while the host stays under the resume
line.  Jobs at `no_evict`, ending (collecting) or with a verdict are not
candidates.  QMP stop pauses the guest clock too, so a resumed suite
sees no lost time; the follow loop adds paused time to the deadline and
does not count a paused guest as unreachable.

## Evictions

An eviction is the `evicted` verdict: `evict_attempt` requeues the
attempt's whole subtest list (nothing is collected from the killed
machine), `job["evictions"]` counts it, `tries()` leaves it out of
MAX_ATTEMPTS, and at `packing_evictions` (2) the job is `no_evict`.
Attempt dirs are `jobs/<job>`, `.retry`, then `.<n>`.  A setup that
fails within a build kill the watcher made is not counted against the
worker.  `summary.json` gains `memory_watch` (evictions, pauses,
evicted work and its share of test time, actions by kind) and each
attempt `paused_s` and `lost_s`.  The worker's ssh to a killed guest
returns only when its keepalives give up (about 45 s), so the requeue
comes that long after the kill.

## Fair share between queues

Under pooled packing the running suite queues share the host by weighted
max-min fairness.  A queue's use is its dominant share: the larger of
its guests' pooled count (`mem_pool.Room.owners[owner].mem_mb`, from
`plan()`, which now keeps per-owner `Usage` and a `breakdown` of
evictable, fixed, build and foreign-QEMU holds) over the memory the
queues share, and their `CPU_PRIORS` sum over the CPU the queues share.

What they share (`queue_share.capacity`) is pooled admission's room now
plus what the queues' own guests count at, and `packing_cpu_target` of
the CPUs less the host's busy CPUs beyond the queues' expected burn, so
ordinary VMs, builds and other QEMUs (admitted as before) leave the
queues less.  A queue's create waits (`yield_to`) while another queue
that is waiting for room has less use per unit of weight and the room
left after this create would not take that queue's next machine; a
machine that could never fit in the shared capacity is not waited for,
and equal use never waits, so two queues cannot hold each other.

The check runs twice: `Machines.share_hold` (from `gate`, polling
`Ops.share_yield` every POLL_S), so a held queue does not spend create's
`--wait`, and `admission._share_shortfall` under the launch lock, so the
room a stopping VM frees goes to the queue furthest below its share
whichever launch looks first.

A queue reuses its machines, so it would never create again; when a job
ends and jobs of the shape remain, `Machines.machine_yields` asks
`Ops.share_release` (`queue_share.release_to`: `yield_to` with this
queue's use taken without the machine, so two queues at their shares do
not hand one back and forth) and destroys the machine instead of taking
the next job.  A node of a cluster whose other nodes already run is
never held (`_cluster_started`: the queue sets `LTVM_QUEUE_MACHINE` on
its children, and the node's siblings are running VMs of the same owner
named `<machine>-*`).

Nothing is evicted for fairness: a new queue reaches its share as the
others' jobs end. `queue_share.fair_shares` (water filling, a queue not
waiting asking only what it uses) is for reporting.

### The registry

Queues find each other in a registry beside the build slots:
`/var/tmp/ltvm-queues` (`[memory] queue_registry`,
`LTVM_QUEUE_REGISTRY`; a per-user directory when it cannot be used,
as for build slots).  `_run` registers the queue (`q-*.json`: owner,
queue dir, weight, pid, user, start, `target_minutes`) once its watcher
starts and holds an flock on it for the run; a create waiting for room
(at the gate, or in `launch_qemu` after its first refusal, for a queue
guest only) holds one on a `w-*.json` (owner, `want_mb`, `want_cpus`:
`admission.queue_want`, the KSM prior share of `basis(-m)` and
`CPU_PRIORS`).
The files are [ltvm_pkg/lockfiles.py](../../ltvm_pkg/lockfiles.py)'s, as
build slots, places in line and disk reservations are: `Held` makes one
that this process keeps locked while it lives, `scan` lists those whose
process does and removes the dead ones when this user may.  Older ltvm
processes read and write the same files, so neither names nor locks may
change.  A new file or lock of this kind uses it: `Held`, `lock_file`
for a lock in the VM directory, `flocked` for one opened elsewhere.  A
registry file that cannot be opened or parsed is skipped,
so that queue gets no share and its guests count as load outside the
queues.  `--weight` (0.01 to 1000, default 1) is kept in the config;
`--resume --weight` changes it.  `tests/conftest.py` points
`LTVM_QUEUE_REGISTRY` at the test's scratch directory.

## Outputs for a scheduler

`ltvm host capacity [--json] [--mem MB] [--vcpus N]`
(`host_capacity.py`, version 1): `memory` (total, available, reserve,
`growth_mb` (what everything running is expected to take yet), margin,
`swing_mb` (the most of the margin that one VM, cluster or build, or the
other QEMUs, may take) and `swing_of` (which), the four classes' count,
`held_mb` and `counted_mb`, `fixed`'s `settled` and `swapped_mb`,
`free_to_admit_mb` = pooled room with nothing new, `admittable_mb` =
that plus everything counted, pressure), `ksm`, `cpu` (busy share over 2
s, target, `free_cpus`, CPU PSI, vCPUs and ceiling), `admit_now` (how
many more guests of `--mem`/`--vcpus`, default 1792 and 4, by binary
search over `plan()`: `queue_single`, `queue_node` as evictable guests
also held to the CPU target, `single`, `node` as ordinary ones; all
under the vCPU ceiling), `queue_capacity` and `queues`
(`queue_share.describe`: weight, `share` = weight over the sum,
`fair_share` now, `use`, guests, memory, CPUs, `waiting`, queue dir,
pid, user, start, target).  Without pooled packing it prints only
`error`.

`ltvm suite queue --status [DIR] [--json]`
(`queue_control.queue_status`) reads `queue.json` without the runner's
lock: `running` (the runner holds `.runner.lock`), weight, target,
`jobs` (done, running = assigned or running, waiting, failed),
`subtests` from the last attempts' counts, `machines` up now (single,
cluster, VMs in all), `work_left` from the job estimates less a running
attempt's unpaused time (`vm_minutes` counts a cluster job once per
node), `eta_s`/`eta` (per kind, the larger of the longest job left and
the work over the machines of that kind; null with no machine of a kind
that has work, or the runner stopped) and, with a target,
`machines_for_target` per kind (null when the longest job does not fit
the time left).  With no DIR it lists every queue in the registry.

### Why a machine is not up yet: `held`

`held` lists the machines not yet booted and why (`reason`, `label`,
`since`, `held_s`): `disk`, `memory` (the watcher, or create's own
memory check), `cpu`, `share` (fair share), `stagger`, `cluster_lock`
(another ordinary cluster's create), or `create` (making the VM).  A
fork's `waits` also has `inputs` (whether its template still matches
the tree, image and host; forks that ask together share one check, which
begins after they ask) and `launch_lock` (another machine's check), and
its `fork_startup_s` leaves all of its waits out; `fork_stages` splits
that time.  The queue's
gates set `waiting` in the machine's record (`Machines.held`) and add the
time to its `waits`; inside `ltvm create`, `launch_qemu` appends each
change of reason to `vms/<name>.waits`, named by `LTVM_LAUNCH_WAITS`
([ltvm_pkg/launch_waits.py](../../ltvm_pkg/launch_waits.py)).  The "up after"
log line and the summary's `wait_hours_by_reason` split the wait the
same way; `memory_wait_hours` keeps its old meaning, all of the time
before boot, whatever held it.
