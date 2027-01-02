# Several suites, or one split over VMs: ltvm suite queue

**For more than one suite, or a suite split across VMs, use `ltvm
suite queue`** rather than making a VM per suite by hand.  It cuts the
suites into jobs, makes the machines, reuses them and destroys them.

```bash
ltvm suite queue sanity sanity-pfl sanity-sec:SHARED_KEY=true \
    --lustre-tree ~/lustre-release --max-vms 6 --prefix co3q --dry-run
ltvm suite queue ... --subtests sanity=0a..48e --except-subtests sanityn=77k
ltvm suite queue sanity-krb5@cluster sanity ...   # a suite on a cluster
ltvm suite queue --subtests-key split \
    --max-vms 6 --max-clusters 2 ...   # each suite's lists on their shape
ltvm suite queue --resume ./ltvm-suite/queue-<date>-<time>  # runner died
ltvm suite queue --set DIR --max-vms 20 [--max-clusters 2]  # while it runs
ltvm suite queue --stop DIR           # stop the runner; guests' runs go on
ltvm suite queue --full [--zfs] ...   # every suite Autotest's full groups run
ltvm suite queue sanity sanityn@cluster --image-lustre [--target rocky9] ...
ltvm suite queue --review [--zfs] ... # the suites review testing runs on a patch
ltvm suite queue ... --host local --host big1   # suites spread over hosts
```

The runner stays in the foreground, so start it in the background and
read `--status DIR`.  Which machines a suite runs on, and how to give it
others, is in queue-shapes.md.

A suite inside a subtest (sanity-compr's and sanity-dom's sanity and
sanityn) is cut into jobs too, reported as `sanity-compr/sanity`, and
any failure inside fails sanity-compr's `test_sanity`. Select it with
`--subtests sanity-compr=sanity`, or part of it with
`sanity-compr:SANITY_ONLY="0a 1"`.

`--image-lustre` instead of `--lustre-tree` runs the Lustre the
target's image was built with: VMs get no deploy and clusters `cluster
deploy --image-lustre`.  The plan comes from the image's own test
scripts, which ltvm reads out of the image file (debugfs, no VM), and
its last line names the version.  It does not go with `--zfs`,
`--server-tree`, `--deploy-opt` or `--changed-since`.

## How many machines, and how long the jobs

The queue cuts suites into jobs using local timings and the host's
expected capacity.  The planner compares cuts up to the default 40-minute
chunk length and normally picks the earliest projected finish.
`--target-minutes M` picks the first cut projected to finish within M
minutes, starting with the coarsest.  If none meets M, it picks the
fastest cut.  Use `--chunk-minutes` on its own to fix the nominal chunk
length.

The queue targets 85% of the memory and CPU room left by host admission,
with the disk floor still in force; `--resource-target PERCENT` changes
that share.  `--max-vms` and `--max-clusters` are optional caps with no
default count.  Resource estimates use the queue's suite
and shape history where available; host admission supplies the fallback.

Long jobs go first, and a blocked cluster gets an estimated reservation.
Other jobs can fill spare room while preserving that start.  Workers
reuse the machines that fit their next job and destroy machines whose
room the rest of the queue can use.  A dry run shows the estimated finish
and mix of machines over time.

## Results

Results land in the queue dir (`./ltvm-suite/queue-<date>-<time>/`,
or `--queue-dir`): `jobs/<job>/` as `collect` makes them, and a summary
of pass/fail/skip per suite, planned subtests that left no result
(`not run`), and the VM-hours, vCPU-hours and GB-hours it cost, per
shape and in all.  Pick a `--prefix` no VM uses: it refuses names that
exist (VMs `PREFIX1`..., clusters `PREFIX-cl1`...), and never deploys
to or destroys a VM or cluster another owner made.

The queue retries no subtest.  One whose guest crashed, hung or was lost
has failed, and its job goes on with the next on a new machine; what a
second crash or hang of the job left is `not run`.  A hang is a subtest
that runs far past its usual time (`--hang-minutes`, see "Hangs and
crashes" in suite-run.md).  To see whether a
failure repeats, run it again yourself.

To read a failure, start with these, which answer in JSON, also while
the queue runs:

```bash
ltvm suite results DIR               # outcome; each failure, crash and
                                     # timeout with its logs
ltvm suite logs DIR sanity 64e       # every log of one subtest
ltvm suite logs DIR sanity 64e --kind console --print   # its console
ltvm suite logs DIR sanity 64e --grep 'evict|LBUG'
```

A subtest's console is its part of each node's serial console.  Add
`--full-results` to the queue when a failure will need debugging: it
keeps the failed subtests' Lustre debug logs, and for a hang the task
stacks and memory state.  `docs/CI_RESULTS.md` in the ltvm checkout
describes the document.

The files behind it are in each job's directory
(`jobs[].attempts[].dir` in `summary.json`):

- `logs/*/*/` has test-framework's logs, `<suite>.test_<N>.test_log.*`
  and `.dmesg.*` from every node, beside results.yml.  The Lustre debug
  logs are there only with `--debug-logs`, or `--full-results` for the
  failed subtests; without either they are gone with the VM.
- `console.<node>.log`, each node's whole serial console.
- After a crash or a hang, `crash-dmesg.txt` and `crash/` (the dump), in
  a directory per node for a cluster; crashes.md says how to open the
  dump.
- `inputs.json` has the kernel, Lustre and settings to rerun it with.

Then run that subtest alone with `ltvm suite run --only`, or many times
with `ltvm suite flake` (flaky.md) when it may be intermittent.

## While it runs

To see where things stand:

```bash
ltvm suite queue --status DIR --json   # jobs, work left, finish estimate
ltvm suite queue --status              # every queue running here
ltvm host capacity --json              # room to admit now, and each
                                       # queue's weight, share and use
```

Change a running queue's target with `--set DIR --resource-target
PERCENT`, or set a machine cap with `--max-vms N` or `--max-clusters N`.
A decrease allows active jobs to finish before reclaiming their machines.

Stop a runner with `--stop DIR`, never `pkill -f` (its pattern also
matches your own ssh command line): it ends as Ctrl-C does, the guests'
runs go on, and `--resume DIR` picks them up.  The queue keeps its own
settings: `--resume` takes a new `--max-vms`, `--max-clusters`,
`--resource-target`, `--disk-floor`, `--weight`, `--hang-minutes`,
`--require`, `--placed-skips-fail`, `--full-results` and `--no-fork`,
names on stderr any other option that it ignores, and refuses those that
ask for another plan, and `--dry-run`.

The queue makes a machine only while the filesystem holding the VM disks
keeps `--disk-floor` (default 15G) free after the machines have grown,
waits otherwise (`ltvm create` refuses, or waits under `--wait`, by the
same floor for the VM it makes), and resumes its own guests QEMU paused
on a full disk (io-error) once there is room; `--status` shows the free
space, any such guests, and what the queue is short of when it makes no
more machines.

Several queues on one host share it by `--weight` (default 1): each
gets its weight over the sum of the running queues' weights, a queue
needing less leaves the rest to the others, and freed room goes to the
queue furthest below its share. A queue started on a full host reaches
its share as the others' jobs finish; nothing is evicted for it. VMs
you make by hand are admitted as before and are never held for a
queue.

## A patch: which subtests to run

`--changed-since REV` (for a patch, `HEAD~1` or `origin/master`) makes
the subtests the tree changed since REV mandatory: a changed `.ltsh`
file, a changed `test_X` function or `run_test X` line, and the ONLY
subtests of the commits' Test-Parameters.  `--must-run SUITE=LIST` names
more.  Mandatory subtests run whatever `--dial` does, and the dial
ranks only the rest; the plan lists each with its reason, and changed
helpers with their callers (not made mandatory).  They must also pass:
the queue fails (exit 5 when nothing else failed) if one fails, skips
or has no result, and the summary lists each one's outcome.
`--require ran` lets a mandatory subtest skip (still printed as a
warning); `--require none` only reports.

The plan ends with the whole queue's estimated cost in GB-hours of
guest RAM: what the dial ranked and kept, mandatory subtests, those
that always run, and each job's fixed setup.  The dial's own share is
only the first of these.

`--dial PCT` (try it with `--dry-run` first) runs only the subtests
with the most bugs caught per GB-hour of VM RAM (by Autotest's last
year of review testing), up to PCT% of the run's GB-hours; the plan
says what share of the estimated catches that keeps and which subtests
it leaves out.  Subtests with no data always run.  `--dial-rotate N`
also runs 1 in N of the left-out ones, a different slice for each
commit.  Use it for a quick local check; Autotest still runs everything
on the pushed patch.  The plan also shows what 10% to 100% would keep,
and `dial-table.tsv` in the queue dir (`--dial-table FILE` on a dry
run) has every subtest's cost, value, rank and decision.  `ltvm suite
dial` explains how it works and where the numbers come from.

## Skipping idle time

`--timewarp` skips idle guest time on single x86_64 Rocky 8/9/10, Debian
13, mainline or Ubuntu 26.04 server VMs, and on aarch64 Rocky 9/10 VMs on
arm64 Linux or an Apple silicon Mac. Cluster jobs and single VMs on
unsupported targets or with NVMe PI run in ordinary time. The option
defaults to off, whatever a VM of yours is set to. (For one VM without a
queue: vm-options.md, "Timewarp".) Try `ltvm suite queue --review
--subtests-key split --timewarp --lustre-tree <tree> --dry-run` to see
the clock mode of each job. Resume keeps the planned modes. Results
record the skipped time, and only ordinary jobs train the timing store. A
phase (setup, a subtest, cleanup) that skips more than
`--timewarp-budget` guest seconds (1800 by default) without
test-framework progress returns the run to ordinary time, so a hung test
ends by the queue's deadline; `guard` in timewarp.json names it.
`--timewarp-vcpus N` gives the time warp jobs' VMs N vCPUs instead of
`--vcpus`. On recovery-small, 2 vCPUs ran about as fast as 4 on two
thirds of the host CPU, but fewer vCPUs can hide races. Read
`docs/TIMEWARP.md` before relying on it.

## One queue over several hosts

Give `--host` once for each host:

```bash
ltvm suite queue --review --lustre-tree ~/lustre-release --kernel 5.14-rhel9.9 \
    --host local --host big1 --host me@big2:2222,vms=20,dir=/nvme/q
```

The queue is planned here, and every suite then runs whole on one host,
as a queue of that host's own: give it several suites, since one long
suite takes as long as it did.  Suites go, longest first, to the host
that would finish them earliest by the memory and CPUs it has free at
the start (a host too full for one machine gets none), and
`--dry-run` shows the split.  `vms=`, `clusters=` and `prefix=` are that
host's `--max-vms`, `--max-clusters` and `--prefix`, `dir=` is where its
trees and results go (default under `~/.local/state/ltvm`), and `ltvm=`
its ltvm when that is not on PATH.  A `--max-vms` given for the queue
holds for each host without a `vms=`.  Leave out `local` and nothing
runs here.

Each host needs the target's image, and is asked before anything starts:
it must be able to make the VMs, and boot the same kernel as the others.
The Lustre trees are copied there with what `ltvm build` staged, and are
built there only if the host's kernel build differs.  A path in another
option (`--create-opt`, a shape's) names a file on each host.

The tree's copy (about 1 GB) stays on the host for the next queue from
the same tree, and so do each queue's results there: delete them under
`dir=` when they are no longer wanted.

This host follows the queues, brings the results back and prints one
report, with machines named `HOST:VM`.  Ctrl-C only stops the following.
`--status`, `--set`, `--stop` and `--resume` on the queue's directory act
on every host.  A host out of reach for 30 minutes is given up on and
the queue fails; `--resume` picks it up again, and its suites are not
moved to another host.
