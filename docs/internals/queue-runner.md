# The suite queue: how it runs

Read this before changing `suite_queue.py`, `queue_state.py`,
`queue_job.py`, `queue_scheduler.py`, `queue_machines.py`, `queue_attempts.py`,
`queue_collect.py`, `queue_ops.py`, `queue_command.py`, `queue_base.py`,
`queue_control.py`, `queue_watch.py`, `queue_summary.py`, `queue_hosts.py` or `suite_schedule.py`.  The other
parts of `ltvm suite queue`:

- [queue-planning.md](queue-planning.md): which subtests go in which job,
  and on what kind of machine.
- [queue-dial.md](queue-dial.md): `--dial`, mandatory subtests, the plan's
  cost.
- [queue-shapes.md](queue-shapes.md): machine sizes and `--shape`.
- [queue-forks.md](queue-forks.md): workers forked from templates.
- [queue-mounts.md](queue-mounts.md): mounts kept between jobs, and
  `--snapshots`.
- [queue-host-sharing.md](queue-host-sharing.md): the memory watcher,
  evictions, the share between queues, `--status`.
- [interop-and-upgrade.md](interop-and-upgrade.md): two Lustre trees.

## Overview

`ltvm suite queue` runs many suites over short-lived VMs and clusters.
`suite_plan` plans them and `suite_queue` runs the jobs; its siblings
are `queue_ops` (every ltvm command it runs and all it asks of a
machine), `queue_command` (options, start, resume), `queue_plan`,
`queue_watch` (memory and disk), `queue_control` (`--status`, `--set`,
`--stop`), `queue_summary`, `suite_dial`, `suite_timings` and
`queue_base`, which they share.  Use it rather than a VM per suite: a
static split kept every VM up until the slowest suite ended (47% busy in
December), and the burndown queue packed by CI estimates that are 0.2x
to 0.9x off locally.

```bash
ltvm suite queue sanity sanity-pfl sanity-sec:SHARED_KEY=true \
    --lustre-tree ~/lustre-release --max-vms 6 --prefix sk2q \
    --chunk-minutes 40 [--zfs] [--dry-run]
ltvm suite queue sanity --subtests sanity=0a..48e ...   # a range of run order
ltvm suite queue --subtests-key single ...  # bundled cluster-subsets.json
ltvm suite queue --subtests-key split --max-vms 6 --max-clusters 2 ...
ltvm suite queue --review --subtests-key split --timewarp --dry-run ...
ltvm suite queue --resume ./ltvm-suite/queue-<date>-<time>
```

Queue `--timewarp` applies to jobs on single VMs of the targets
`--timewarp` supports. Clusters and unsupported single VMs, including
NVMe PI shapes, use ordinary time. The dry run labels each job with its clock
mode. Resume keeps the plan, and ordinary jobs still train the
timing store. The option defaults to off.

### The runner's classes

- `QueueState` (`queue_state.py`) is queue.json in memory with the lock
  that guards it, the log, the machine records, and what the
  configuration says of a shape.
- `Queue` (`suite_queue.py`) is that state and the threads that work on
  it: the dispatcher (`run`), a `worker` per machine and the template
  builders.
- `Scheduler` (`queue_scheduler.py`) decides which pending job goes on
  which machine, from the room of the host (`refresh_resources`, every 5
  s), the machines that hold some of it (`allocations`) and the limits,
  `--set`'s included.  `suite_schedule.py` has the arithmetic.
- `Machines` (`queue_machines.py`) makes a machine, or a fork of a
  template, or a template, once the gates let it through, and destroys
  it.  Its methods wait in the thread of the machine they are about.
- `Attempts` (`queue_attempts.py`) starts a job's run in the guest
  (`launch`) and waits for it to end (`follow`, whose steps are
  `FollowedRun`'s).
- `Collector` (`queue_collect.py`) has what comes then
  (`finish_attempt`): the results are copied back (`collect_ordinary`,
  `collect_timewarp`) and judged (`judge`), the consoles and dumps are
  kept with them (`save_console`, `save_diagnostics`), and the job is
  settled, queued again for the subtests its run had not started
  (`remainder`), or whole after an eviction (`evict_attempt`).
- `Mounts` (`queue_mounts.py`) says when a job may run on the mount its
  machine has, and takes and restores the snapshots of `--snapshots`.
- `Forks` (`queue_forks.py`) has the fork templates: which the pending
  jobs need, which are leased from the cache or being built, and how one
  is built.  The build runs in a process of its own (`fork_builder`),
  which has a `QueueState` but no `Queue`.
- `Ops` (`queue_ops.py`) is every ltvm command the queue runs and all it
  asks of a machine or a guest.  It knows nothing of the queue's state,
  and the tests replace it whole.

`QueueState.lock` is one reentrant lock for the state dict and whatever
the dispatcher and the workers share.  Whoever changes the state saves
before acting on the change, and after `stopping` is set nothing is
saved: queue.json as the runner left it is what `--resume` reads.

A job is a `Job` (`queue_job.py`) everywhere but in JSON: `read_state`
and `dumps` turn queue.json's text into jobs and back.  Two versions of
ltvm may take turns on one queue directory (a bisect writes queue.json
here and another host's ltvm runs it), so `vars(job)` is the entry
itself, in its order.  A key that is missing reads as the class's
default and is not written until something sets it, and one this ltvm
does not know is written back.  Attempts and machine records are dicts,
as are the rows of summary.json.

## The dispatcher and the workers

The dispatcher reserves the longest job that fits the host resource
target and gives a blocked head cluster an estimated reservation. It
starts single VMs and clusters up to 85% of the memory and CPU room
remaining after host admission, adjustable with `--resource-target`.
`--max-vms` and `--max-clusters` add optional caps. There is no default
count.

Workers make machines with this checkout's `ltvm create` and
`deploy-lustre`, or `cluster create` and `cluster deploy`. The create
waits still use host admission. Each worker starts its assigned job with
`suite_run.start`, waits with `wait_for`, collects and reuses the
machine when its next job fits. `--resume` gives a saved queue without a
`resource_target` (from an ltvm before the resource scheduler, or an
older bisect's round) the default one and logs it; what ran stands, and
its `max_vms` and `max_clusters` stay as caps.

### Crashes, hangs and lost machines

How a run ended is `suite_watch.Watch`'s to say
([suite-run.md](suite-run.md#hangs-and-crashes-under---wait)); the
queue adds the job's own limit.

A crash (a new boot_id, or a panic on the console), a VM that does not answer for 10
minutes, a run that dies, or one past its limit (`--job-timeout`,
default 4x the estimate and at least an hour over it and over the
DURATION in its environment) or with a subtest past its own
(`--hang-minutes`, [suite-run.md](suite-run.md#hangs-and-crashes-under---wait))
saves the crash dmesg and the VM's dumps (the host's and the guest's
/var/crash), and remakes the VM.

**The queue retries no subtest.**  The one the run stopped in has failed
(`interrupted` in the attempt, a `CRASH`, `TIMEOUT` or `ABORT` in
results.json), and the job goes on with those after it, which had not
started.

Two questions follow a run that broke off, and each has its own answer:

- *What was the run doing?*  `run_end.look`, which bisect and the results
  document ask too, reads
  the run's own results, its consoles, suite logs and the kernel log of
  the crash, and the looks at it: a guest that crashes loses the end of
  what it wrote, and the host has its console.  All of these logs have
  the client's time on each line, so the log with the latest is the one
  that goes furthest, and the last step in it is the last thing that the
  run did.  The run stopped in that subtest unless it ended or the
  suite went on to its cleanup.  Only lines of the job's suite count,
  and of a kernel log, which goes back to the boot, only what follows
  the run's own `ltvm: suite run <id>`.  A subtest that passed fewer
  times than ONLY_REPEAT asks is the one the run stopped in, when the run
  selected its subtests and no ONLY_MINUTES could end the rounds.
- *What is left to run?*  `left_to_run`: the planned subtests after the
  furthest that `look` saw begin.

- A job goes on after one crash or hang; the second fails it
  (`MAX_ATTEMPTS`), and what it had not started is `not run`.  Runs that
  died or were lost do not count, as long as each gets further.
- A run that got to no subtest fails its job: a setup that failed, a
  suite that did not start, a guest lost before the first one.  So does
  one whose results could not be copied, since its subtests ran.
- A job with such an attempt fails (`broke_off`), even when every other
  subtest passed.  A crash in no known subtest, between two say, is a
  failure of its own (`in_no_subtest`).
- An attempt the queue cut off itself runs again whole: an eviction, or
  a full host disk (ENOSPC).  So does one whose machine is gone when
  `--resume` comes to it with no verdict recorded.  An error in the
  worker's own code fails the job (`worker-error`).

Making a machine is tried again (four times a shape), as no test has run
by then.

A suite that skips itself (lnet-selftest without `lst`) counts as done.

Each queue makes its VMs as its own owner (`suite-queue:<dir>`, whatever
`LTVM_OWNER_ID` says), and deploys to and destroys only VMs of that
owner: `ltvm create` on a name that exists converges on that VM. A VM it
cannot destroy stays in the state, its worker stops, and it keeps its
room and its place under the caps (`Scheduler.left_over`), though nothing
waits for it to end.  Four worker errors in a row on a shape give the
shape up (`count_error`), as four failed setups do (`block_shape`).

Ctrl-C leaves the guests' runs and the ltvm children going (they run in
their own sessions) and stops the workers changing the state.

### The queue directory

The queue dir holds `queue.json` (rewritten on every change; `--resume`
follows runs still going on its VMs that are up, or that do not answer
(they may be rebooting from a crash), and destroys its other VMs the
dead runner left), `queue.log`, job results in `suite collect`'s layout
under `jobs/<job>/`, `jobs/<job>.retry/` or
`jobs/.attempts/<job>/<attempt>/`, and at the end `summary.json` with per
suite pass/fail/skip, unfinished and planned subtests with no result
(`not run`, which fail the queue), per job wall time, and VM-hours, vCPU-hours
and GB-hours from each VM's QEMU start (`last_boot`; create's wait for
host memory is reported apart) to its destroy, with the busy share.

The runner ends with the state, then `summary.json`, then `results.json`
(`queue_command.publish`), and holds its lock until they are there.
Another host's `bisect` or queue takes `summary.json` for the end, and
copies the directory when it is there.  With no room for the state or the
summary the command fails, and `--resume` writes them.

Every attempt, whatever became of it, also has each node's serial
console from its launch to its end, `console.<node>.log`, and
`results.json` describes the whole queue: [ci-results.md](ci-results.md).

Under `[memory] packing = pooled` (the default) the queue also runs the
memory watcher ([queue-host-sharing.md](queue-host-sharing.md)): it
holds creates while the host is short and may pause or evict the queue's
own machines, never anything else.  An evicted job reruns whole. It also shares the host with the other queues
running there by `--weight` (Fair share between queues, in the same
file), and `--status` reports its progress.

## Machines: names, clusters, children

Single VMs are named `PREFIX<n>`. Cluster names use `PREFIX-cl<n>`, with
nodes such as `PREFIX-cl<n>-mds1`. The resource dispatcher counts a
whole cluster before starting it and can run multiple cluster shapes
alongside single VMs. A VM or cluster can run later jobs of its shape on
the same machine until its capacity is needed elsewhere.

A cluster is made with `cluster create --wait` (the host memory check
covers every node) and `cluster deploy`, run from its local node like
`suite run`, and on a crash, timeout or loss every node's crash dump
goes to `jobs/<job>/<node>/`.

The run lives on client 1, so a server that crashes leaves it going: the
queue asks for every node's boot_id on each look
(`query(report_done=True)`, which also checks a run that has just ended)
and a node that rebooted while the run went is a crash (saved, machine
remade, the job goes on); one found as the run ended keeps the results but
the machine is still remade, and its times stay out of the store.

Cluster creates run one at a time (`Machines.cluster_create`): two that
each got part of their nodes would wait on each other for memory. The
queue passes `--require-new` when creating a single VM or a single VM
template. If another VM has taken the name since the queue checked it,
create leaves that VM alone.

The owner check covers every node. A cluster is the queue's only when
its record's owner and every VM of its names, the record's or the
shape's (a failed create can leave some), are the queue's; destroy is
`cluster destroy` and then `destroy` of any node of its names left that
is the queue's.

Each ltvm child runs in its own session (a Ctrl-C does not kill a create
midway); its process group is kept in the machine's record (`child`,
with its start time against pid reuse) while it runs, a create or deploy
past its limit is killed with its whole group (a cluster create's
per-node creates included; a failover shape gets two create waits), and
`--resume` stops a dead runner's children before it tears anything down,
so an old create's rollback cannot destroy nodes a new one holds.

Cost is per shape and in all: `vm_hours` counts each node, vCPU-h and
GB-h sum the nodes, busy share is of the machine's own time.

## Limits while it runs: `--set DIR`

`ltvm suite queue --set DIR --resource-target PERCENT` or a cap or disk
floor option writes `control.json` in the queue dir (`CONTROL`); the
runner's main loop (`Queue.run`, which looks once a second) renames it
aside, checks it (`control_values`), applies it to the config, saves and
logs `--set: max_vms 36 -> 20`.  Worker slots are tracked per kind in
`Scheduler.slots`: a raised cap or target lets the dispatcher start more
machines as room allows. After a decrease, running jobs finish before
excess machines return their room. A worker waiting to create can retire
when above its machine cap. With no runner, `--set` writes queue.json
itself under the runner lock, for `--resume`, which still takes
`--max-vms` too.  `--status` shows `limits` and `pending_set` (asked,
not yet taken), and `short`: what the scheduler lacks for the next
machine and since when.  A lack of disk also goes to the log once it has
lasted a minute.

## Stopping the runner: `--stop DIR`

`_lock` writes the runner's pid, start time (`proc_start`) and host into
`.runner.lock`; `--stop` checks all three and that the lock is held,
sends SIGTERM, and waits up to a minute for the lock to go.  `_run`
turns SIGTERM into the Ctrl-C path (`_Stopped`, a KeyboardInterrupt):
the state is saved, runs in the guests and ltvm children go on, and
`--resume DIR` follows them.  A SIGHUP, when the terminal goes, does the
same, unless it is ignored (nohup).  It replaces `pkill -f`, whose pattern
matched the caller's own ssh command line and killed it.

No option given with `--set` or `--resume` is dropped in silence.
`queue_control.LIMITS` are those that both may change, and `RESUMED` what
`--resume` takes besides; `refuse_new_plan` and `change_resumed` refuse
some.  All the others are named, a new option too, unless `--resume` finds
that the queue has that value.  `options_given` finds what the command line has,
for which an option's default must be a value that no one can give.

## Free disk: the floor

`DiskWatch` keeps a queue from filling the disk (`ltvm create`'s own
check is in [vm-disks.md](vm-disks.md)).  On 2026-12-17 a queue at
`--max-vms 36` filled Sookie's 295G root filesystem, which held
`/opt/qemu-vms/overlays`, to 0 bytes: QEMU paused every guest on the
host, other users' included, in its io-error state, and the workers died
with ENOSPC tracebacks.

Every create now waits (`Machines.disk_hold`, ahead of the memory gate,
whatever the packing mode) until each filesystem its disks go on -- the
one holding `vm_state.OVERLAYS`, and a `--disk-dir` passed in
`--create-opt`/`--cluster-create-opt` -- keeps the floor free after the
new machine and the queue's running ones have grown to what they are
expected to hold, less what their files hold now (`st_blocks`).

The queue uses disk history when available and pooled forecasts for
standard sparse ldiskfs layouts without history. For other layouts
without history, the queue uses the same allowance as `create` for
sparse disks, including local NVMe drives. It counts disk size and count
overrides in `--create-opt` and `--cluster-create-opt`. With
`--disk-prealloc`, the queue always reserves the full data disk capacity
because QEMU needs that space before the test starts. The disk watcher
reclaims idle fork templates before evicting a running job near the
floor.

A machine that outgrows its forecast owes a quarter more than it holds
(at least 128 MiB, `disk_floor.outgrown`), not its whole virtual disk:
of 193 machines in one night's queues 32 outgrew it, the largest holding
6 GiB of 57. One with no forecast still owes its whole disk.

A machine let through is marked `disk_admitted` and counts from then, so
two creates never take the same room.  The dispatcher binds a job to
each machine before it is made, and starts one only when its disks fit,
so none is made without work.

The room is the host's: `admit` holds the host lock (`disk_reserve`),
counts every other queue's and create's reservation on the filesystems
the new machine uses, and publishes the queue's counted machines as its
own; the tick refreshes it.  The floor is `--disk-floor`, else
`[storage] vm_free_floor` in /etc/ltvm.conf, else 15G; nothing assumes
where the VM dir is.

The watcher's thread looks every 10 s (`DISK_POLL_S`): it logs once when
a filesystem falls below the floor and once when it is back, and asks
each of the queue's running guests for QEMU's run state
(`vm_commands.run_state`).  A guest paused on a write error (`io-error`)
is logged, kept in `state["disk"]` for `--status`, counted as paused by
the job's follow loop (no lost-node or timeout clock), and sent QMP cont
once the filesystem is above the floor; one the memory watcher paused is
left to it.  Only the queue's own guests: other users' VMs are never
asked or resumed.  The queue passes its `--disk-floor` on to `create`
and `cluster create`.

A full filesystem no longer kills a worker: `queue_base.RunnerFiles`, which
writes the log and the state for the queue, one over several hosts, the
bisect and the flake farm, keeps the
state in memory for the next save and drops the log's line, each with one
notice, and goes on when its output is on that filesystem too (a bisect's
runner.out).  What a later runner could not do without is not started: a
new queue, farm or bisect without its first state, and a host's queue
that the bisect or the follower has no record of.  An ltvm child whose log cannot be opened runs
without it (a destroy is what frees the space), and ENOSPC in a worker
puts its job back to pending without the attempt (not counted, as after
an eviction) and destroys the machine, which is made again when the
disk gate lets it.

## A queue over several hosts: `--host`

The plan is made once, here, and each host runs its suites as an
ordinary queue, started as a bisect starts one
([bisect_hosts.py](../../ltvm_pkg/bisect_hosts.py)), so nothing in the runner
knows of other hosts.  The follower only copies trees out and results
back.  At the end `Spread.merged()` puts the hosts' job records into one
state, with `dest` under `hosts/NAME/`, and `summarize()` reports it
like any queue's: a new per-attempt path must be rewritten there too.
What a host needs is checked by `report()`, which runs on it
(`--probe-host`, hidden).
