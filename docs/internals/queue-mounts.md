# The suite queue: kept mounts and snapshots

Read this before changing `mount_state.py`, `keep_mounted`, `reuse` and
`run_key` in `suite_queue.py` and `suite_run.py`, or `suite queue
--snapshots`.  Memory snapshots themselves are in
[docs/CLUSTER_SNAPSHOTS.md](../CLUSTER_SNAPSHOTS.md).

## Kept mounts

The next job of a suite runs on the Lustre its last one left mounted, as
Autotest runs a whole suite on one setup.  Cleanup, format and mount
were most of the time outside subtests on Sookie (about 35 s of a single
VM job's 53, 75 s of a cluster job's 105).  In a queue run
(`keep_mounted`) the run's copy of auster has a no-op last
`cleanup_if_needed`, so a suite that passes leaves Lustre mounted.

When a machine's last job was the same suite and environment and ended
with rc 0 and no failure (`run_key`, kept as the machine record's
`mounted`), the next job of it runs with `reuse`: run.sh skips
llmountcleanup.sh when `REUSE_CHECK` finds the client mounted and `lfs
check servers` clean, and sources the exports auster's setup would have
left (each ldiskfs target's `<facet>_dev` is its dm-flakey mapper,
`export_dm_dev`), which a suite finding Lustre mounted otherwise takes
as the raw disk (sanity 39r).  The facet device variables a suite sees
were checked identical either way.  A check that fails cleans up and
formats, as every job did before; `reused` in the run dir says which.
`take_ready` prefers a pending job of that suite when it is at least
half as long as the one the scheduler has for the machine, so long jobs
still go first.  Failover shapes always clean up, and
`--no-keep-mounted` turns it off.  The cleanup a job no longer does at
its end is done by the next job of another suite, before it starts.

Module state that tests change and a reload resets comes along too. The
one found so far is the debug buffer: sanity 63c sets it to 512 MB, and
its cleanup (`set_default_debug`) puts the size back only from
`DEBUG_SIZE`.  On a 2 GiB ZFS VM that filled buffer failed sanity 101c,
101g and 103b in the next job on the mount every time.  On 2 GiB ldiskfs
VMs running sanity 56rf to 64i, the buffer filling in the 64 grant tests
left about 30 MiB available, and two of three runs ran out of memory in
64i or the cleanup after it; with `DEBUG_SIZE` set, three runs kept at
least 233 MiB available and none did.

So every run exports `DEBUG_SIZE` as libcfs's default, 5 MB per possible
CPU (`DEBUG_SIZE_EXPORT`), which test-framework applies to every node as
it loads the modules or finds Lustre mounted; a `DEBUG_SIZE` in the
suite's environment wins.

## A passing job may leave the mount changed

A passing job is not taken as leaving the mount clean
([ltvm_pkg/mount_state.py](../../ltvm_pkg/mount_state.py)).  The queue's
auster copy samples a list of settings (`mount_state.PARAMS`: debug
mask, buffer and fail_loc, timeouts, jobid, client RPC, checksum,
grant and readahead settings, a few server ones) on every node with
one `lctl get_param` each, after its setup (`state.start`) and when the
suite passes (`state.end`).  On a single VM a sample reads 118 values
and took 10 to 40 ms on a busy host.  A job whose end sample differs
from the one taken after the mount was made (its own, or the one the
queue carries from the job that mounted it) does not hand the mount
on: the next job cleans up and formats.  The
attempt's `mount_state` records each change, its job, and the subtests
whose ltsh `modifies:` lists a setting; `summary.json`'s
`mount_state_changes` lists them all.  Nothing is written back.
Settings one sample lacks are recorded, not counted as a change, and a
run without samples (an auster the hook does not match) is reused as
before.

## `--snapshots`

`--snapshots` starts every job of a machine from a memory snapshot of
its first mount (opt in; docs/CLUSTER_SNAPSHOTS.md, "In the suite
queue").  On the machine's first job the queue formats and mounts with
the job's environment through its auster copy, stopped right after
`setup_if_needed` and the settings sample
(`RunOptions(mount_only=True)`, collected to `mounts/<machine>/`), saves
snapshot `queue-mounted`, and runs the job on that mount.

Before each later job it restores the snapshot and runs the job with
`reuse`, whichever suite the last job ran, unless the last job left a
mount kept for this one (a kept mount is faster than a restore; not for
`fresh` jobs): jobs share the snapshot when their `env` matches
(`snapshot_key`), and others format.  Restore and snapshot happen in
`launch` before the attempt is `running`, so the memory watcher leaves
them alone; the attempt's time includes them.  A machine a job crashed,
hung or lost is kept and restored rather than remade
(`keep_for_restore`; not an evicted one), and `fresh` jobs may take a
restored machine.  A queue resumed on a host
`mem_snapshot.host_problems` refuses (one a remote `ltvm bisect` wrote)
runs without snapshots, with a note.

Failover shapes, `--no-keep-mounted`, and shmrdma, shmnet, passthrough,
p2pmem or `--ost-pi` create options run as without the flag
(`snapshot_shape_refusal`; the plan prints `snapshots:` lines), as does
a machine `mem_snapshot.unsupported` refuses.  A failed mount, snapshot,
or a restore refused before it stopped anything leaves the machine to
format; a restore that leaves nodes stopped requeues the job uncounted
and remakes the machine (`RestoreLost`), and two of those turn snapshots
off for the shape.

DiskWatch reserves each machine's snapshot with it (`snapshot_room`: RAM
plus expected data, in `disk_reserve.Machine.snap_dir`), and a hand-run
snapshot reserves through `disk_reserve.admit` too.

Each attempt's `start` (`snapshot`, `restore`, `mounted`, `format`) is
in queue.json, the summary and inputs.json.  Measured on single node
suites, a restore saves about 30 s on each job that would format, a few
percent of a queue's total (the doc's "Measured").
