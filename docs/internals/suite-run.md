# Running one suite: `ltvm suite run`, `status`, `collect`

Read this before changing `suite_run.py`, `suite_require.py`,
`run_record.py`, `random_order.py`, `wait-census.sh`, `wait_census.py`,
`wait_report.py`, `suite_trim.py` or `timewarp*.py`.  A suite queue
starts, follows and collects its jobs through the same functions
([queue-runner.md](queue-runner.md)).

## The recipe

`ltvm suite run|status|collect`
([ltvm_pkg/suite_run.py](../../ltvm_pkg/suite_run.py)) starts one Lustre
test suite detached in the guest and reads it back.  The value is the
recipe in the generated `run.sh`, each line of which a burndown run got
wrong without: `CLEANUP_DM_DEV=false` in cfg/local.sh,
`llmountcleanup.sh` first (after the clients, [deploy.md](deploy.md)),
`auster -k -v -r -H`, launched under `setsid
nohup keyctl session -`.  The module docstring says why each one.

A run lives in `/root/ltvm-suite/<run-id>/` on the VM, or on a cluster's
`ClusterInfo.local_node()` (first client, else the MGS -- where `cluster
llmount` runs too).  `status` is "running" while run.sh's pid is alive,
"done" once it wrote `done`, "died" otherwise; a node whose boot_id is
not the one recorded at the run's start crashed under it, unless
`ltvm-power` rebooted it.  A node that `ltvm-power` had to crash rather
than power off is a warning (`RunStatus.crashed_off`).

`collect` rsyncs the run dir back without `*.debug_log.*` and parses
results.yml line by line (a killed suite leaves invalid YAML).
`--debug-logs` (on `collect` and on `run --wait`) copies the debug logs
too; without it the summary counts the ones left in the guest
(`debug_logs_skipped` under `--json`); the queue does not count them.
`--full-results` (on `collect`, `run --wait` and `suite queue`, whose
`--resume` keeps it or can add it) copies the failed subtests' debug
logs compressed, and more of a hang or a crash.  `run --wait` and
`collect` also leave each node's console, `status.json` (what ltvm last
knew of the run) and `results.json` ([ci-results.md](ci-results.md)).

The run dir stays in the guest after `suite run`, so `collect` can copy
it again.  The queue deletes a job's run dir once the job passed and is
settled in its state (`Ops.remove_run`), so a kept VM's root disk does
not fill with them; it keeps failed, crashed and timewarp runs, and
mount runs.

`--start-at`, `--stop-at`, `--except` and `--only` become auster's own
options: auster's `run_suites()` unsets ONLY, EXCEPT, START_AT and
STOP_AT before each suite, so `run` takes them out of `--env` and passes
them as options (`suite_run.split_selection()`).

## Hangs and crashes under `--wait`

`suite_watch.Watch`
([ltvm_pkg/suite_watch.py](../../ltvm_pkg/suite_watch.py)) decides how a
run ends, for `run --wait`, the queue, the mounts of the queue's
snapshots and the flake farm.  Each tells it what every look found
(`see`, or `unanswered` when the run's node did not answer) and gets an
`End` once the run is over or will come to nothing.  Two things differ,
as arguments: the queue and the farm have it ask for a node whose QEMU
has ended, which is lost at once (`gone`), and the farm waits for a
crashed node to be back, so that the host has written its dump
(`dumped`).  `tests/test_run_verdict.py` has each event under each
command.

Nothing in the guest ends a subtest that hangs.  The Watch's limit on a subtest is 10 times what it usually takes (the
longest median in the timing store, or CI's mean), at least 30 minutes
and at most an hour over the usual.  Once a node's kernel reports a
blocked task or an LBUG in that subtest, it is 3 times the usual, at
least 5 minutes.  A report does not end the wait by itself, because some
subtests block tasks on purpose; it is printed as it comes.  The reports
are read from the consoles on the host.  `--hang-minutes` replaces the
limit, 0 turns it off, and DURATION in the run's environment
(smoke_DURATION for lnet-selftest) raises it, as it does a queue job's.
Without DURATION the recovery-*-scale suites get a day.  A subtest that
repeats (ONLY_REPEAT) has the limit for each round.  `bisect` turns it
off, as `--job-timeout` is its limit.  The suite's setup and cleanup keep
their own limit when `--hang-minutes` is shorter.

`run --wait` also ends when a cluster's node crashed (it booted again, or
its console has a panic that ltvm-power did not make), or did not answer
for 10 minutes, while the run went on on its client.  A node that
crashes as the run ends leaves it its own end: a warning and `rebooted`
in results.json name the node.  Each of these
(`_cut_short`) collects the run, saves every node's stacks and logs as
`--full-results` does, whether it was given or not, and leaves the run
and the machines as they are.  A hang exits 6 (`EXIT_HUNG`), a crash 1, a
silent node 4.  In the results document a hang is a `timeout`.

The probe also counts the subtests that passed, failed and were skipped,
from the PASS, FAIL and SKIP lines in `out`.  `run --wait` prints each
failure as it comes, and `status` the counts and how long the run and its
subtest have taken.

## Where results go

Collected results go to `./ltvm-suite/<target>/<run-id>/` under the
working directory (`suite_run.results_root()`), where people look for
them.  `--results-dir DIR` (on `collect`, where `--dest` is its old
spelling, and on `run --wait`) puts one run's results in DIR instead,
for a caller standing in a git tree that should not get them.  `run`
names the place, as an absolute path, when it starts and the summary
names it again at the end; `run --wait` checks it is writable before
launching, not after the suite.  `status` prints `collected to <dir>`
(`results_dir` under `--json`) for a run found under the working
directory, or in `$XDG_STATE_HOME/ltvm/suite/`
(`suite_run.state_root()`), where collects went for a while on
2026-10-13; nothing migrates or prunes them.  `run --wait` waits in the
guest (`wait_for`: a loop there that looks every 2 s, one ssh per 30 s
window), so it notices the end at once.

## The timing store

Every collect also feeds the **timing store** (`suite_run.learn`,
`suite_plan.TimingStore`): the last 5 durations per fstype, shape, suite
and subtest, in `$XDG_STATE_HOME/ltvm/suite-timings.json`
(`LTVM_SUITE_TIMINGS` moves it), written read-merge-replace under a
flock.  run.sh records the run's fstype (from cfg/local.sh) for it, and
a results.yml already read is not counted twice.  `ltvm suite timings
[SUITE] [--import DIR]` shows it and adds old results to it.

`suite_shape.timings_key` makes the key, for a queue's plan, for what its
runs add and for `suite run`.  The queue knows the shape it gave a
machine.  `suite run` and `suite collect` (`run_shape`) file a VM's times
under the plain single VM, those of a run with SLOW=yes under
`single:slow=1`, and add none of a cluster's, whose shape they do not
know, also when the run is collected by its node's name.  Until
2027-01-01 they filed all of these under the plain single VM.  Such a store
corrects itself: a plan takes the median of the 5, so 3 more runs on a
VM settle a subtest.

## Requested subtests and `--require`

results.yml has a row for the framework's setup and cleanup, and none
for a name the suite does not have or a subtest the run never reached,
so `--only "24H 100 99999"` on one VM used to exit 0 with "2 pass, 2
skip" while nothing asked for ran.  `summarize` now counts setup and
cleanup rows under `framework`, not in `counts` (a failed setup is still
a failure; the queue's per-job counts change the same way).

A run with an explicit selection (`--only`, or `ONLY=`/`<suite>_ONLY=`
in `--env`) reads the suite's script and `.ltsh` files from the target
before it starts (`deployed_subtests`, one ssh; a wrapping suite's too),
resolves the words as build_test_filter does (a bare number takes its
lettered subtests, `N-M` a numeric span), narrows them by `--except`,
`--start-at` and `--stop-at`, warns at once about a word naming no
subtest, and keeps the result as `requested.json` in the run dir (and
the collected dir), so `suite collect` judges it too.

The summary's `requested` (null for a run without a selection) gives
each requested subtest as passed, failed, skipped (with the framework's
reason) or missing (an unknown name, or the run ended first), its counts
and `not_passed`; the text summary prints `requested: N of M passed` and
a warning listing the rest.  A suite whose subtests cannot be listed
takes each word as a name and matches rows as the framework would.

A `--wait` run with a selection exits 5 (`EXIT_UNMET`) when the
requested subtests are not met, by default: `--require pass` (the
default) wants every one passed, `--require ran` accepts a skip but not
a missing one, and `--require none` only reports (the exit status before
this check). `--require pass` or `ran` given explicitly is refused
without `--wait` or without a selection.  A failed subtest, a died run
or a failed setup still exits 1, which wins over 5.  JSON adds `require`
and `unmet` to a run with a selection.  Runs without a selection (whole
suites, spans) behave as before: their skips are legal.

## What a run used: `inputs.json`

Every collect of an ended run (`run --wait`, `collect`, and the queue's,
before it destroys the machine) writes `inputs.json` beside the results,
so a rerun, a bisect step or a crash analysis can use the same inputs.  It
holds the subtests the `out` file shows starting, in order and with
repeats; the auster command line and its `--env`; the backend; each node
as ltvm made it (OS, kernel, disks, cluster roles); the allowlisted
settings, hosts and devices from cfg/local.sh after sourcing it; and per
node, from one ssh running a python3 probe, the kernel release, Lustre
version and commit, the GNU build ID of every Lustre, ldiskfs and ZFS
module (loaded from /sys/module/*/notes, else from the installed file,
with `match` when both), compared with the staging of the tree the VM
was deployed from, and SHA-256 of the test scripts.

Known random inputs are resolved under `random_inputs`: conf-sanity 32a
to 32d each upgrade from one image picked in rotation (LU-20869), so 32d
alone uses a different one than after 32a to 32c; the record names each
test's image from its `Upgrading from` line, with the `T32IMAGE=` that
pins it.

Inputs it cannot resolve (bash `$RANDOM`) are listed as `unknown`.  A
field it cannot read goes under `errors`; a record never fails a run.
The queue logs how a later attempt's inputs differ from the first one's
(`run_record.diff`); `suite run` has only one.

## Short timeouts: `--short-timeouts`

`--short-timeouts` on `suite run` and `suite queue` (the queue keeps it
in its config, so `--resume` does too) is the profile for patch-level
runs; branch and batch runs keep the default. `start` writes `options
ptlrpc ldlm_enqueue_min=20` to
`/etc/modprobe.d/ltvm-short-timeouts.conf` on every node, in the ssh
that reads its boot_id, and llmountcleanup's module reload applies it.
It adds `RECOVERY_TIMEOUT=5` to auster's environment unless `--env` sets
one, which `set_recovery_timeout()` makes obd_timeout in the recovery
suites (10 by default).  A run without it removes the file, so a VM
never carries the profile into a default run.  Measured side by side:
recovery-small 10a to 22 took 679 s against 1,047 s, replay-vbr 1a to 7a
734 s against 915 s, replay-single 0a to 34 588 s against 605 s, with
the same passes.  Its runs stay out of the timing store (run.sh carries
`# ltvm short timeouts`), which keeps the default profile's durations.

## Real NIDs: `--real-nids`

`--real-nids` makes a node reach itself through its LND instead of
`0@lo`, so a single VM tests socklnd or o2iblnd.  `start` writes `options
lnet local_nid_dist_zero=0` to `/etc/modprobe.d/ltvm-real-nids.conf` on
every node, or removes it for `--no-real-nids`.  A run with neither
follows what the nodes have (`_follow_nids`), since a mount or a deploy
may have set it, and says so when it is on.  It is read before anything
on the nodes changes, and a node that does not answer stops the run.  The
parameter alone still
leaves imports on `0@lo` on a node that is its own MGS, so the Lustre
needs the LNetDist() change that ranks `0@lo` last with it (LU-21736).
`REAL_NIDS_HOOK`, sourced in the run's auster copy after
`setup_if_needed`, runs the check of a mount (`mount_check.script`) on
every node, keeps the answers in `real-nids` in the run dir, and exits 1
when a node has a problem, such as an import on `0@lo`, or has not
answered, so a run never tests `0@lo` by mistake.  Its runs stay out of the
timing store (run.sh carries `# ltvm real nids`), and it is in a fork
template's key.  Timewarp ignores TCP connections to any of the guest's
own addresses (`external_peer` in the module, `own_addresses` in
guest.py).  Before that, a guest with two LNet NICs skipped 7 s of a run
where it now skips 173 s.  [docs/REAL_NIDS.md](../REAL_NIDS.md).

## Timewarp: `--timewarp`

`--timewarp` on `suite run` and `suite queue`, or `ltvm vm timewarp NAME
on` for the suites of one VM (single x86_64
Rocky 8/9/10, Debian 13, mainline or Ubuntu 26.04 server VMs, or aarch64
Rocky 9/10 ones on arm64 Linux or macOS, off by default) skips guest
time while every vCPU is idle and nothing is in flight, so sleeps and
recovery windows cost little wall time while the guest sees them pass in
full.  The guest module is `timewarp/ltvm_timewarp.c`, built on first
use against the kernel artifact's build tree and cached per user;
`timewarp/guest.py` runs the suite under it and undoes every guest
change afterwards.  Callers ask `timewarp.py`, for suites and for the
other commands that take the option; `timewarp_module.py` is how it is
done, and `timewarp_nodes.py` who may not have it.  An ordinary launch
makes two file tests in `/run`: it is refused while another command has the
clock on, and says how far the date is ahead if an earlier one left it so.
An ordinary collection into a directory of timewarp results is refused.
Recovery-small ran about 5 times faster and replay-single and sanityn
about 3.5 times, with the same results.  A hung test cannot run the
clock away: each setup, subtest and cleanup may skip at most
`--timewarp-budget` guest seconds (1800 by default) between
test-framework progress lines, enforced as a ceiling in the module's
idle decision; at the cap the supervisor records the phase under `guard`
in timewarp.json and returns the run to ordinary time. Design, the
meaning of idle, blind spots and limits:
[docs/TIMEWARP.md](../TIMEWARP.md).

## Random order: `--random-order`, `--random-seed N`

`--random-order` and `--random-seed N` on `suite run` and `suite queue`
([ltvm_pkg/random_order.py](../../ltvm_pkg/random_order.py)). A suite
script calls run_test in file order and ONLY only filters, so the order
is changed inside the one suite process rather than by one auster per
subtest: on a 4 vCPU single VM with Lustre left mounted, 12 sanity
subtests took 85 s and 93 s as 12 invocations against 13 s and 6 s as
one, about 7 s more per subtest.

run.sh writes the hook (`random_order.HOOK`) into the run dir and
appends `CONFIG_LINE` to the deployed cfg/local.sh once; the line
sources the hook only when the auster command line sets
`LTVM_RANDOM_HOOK`, so other runs read local.sh as before, and the
user's tree is not touched.  init_test_env sources the config after
test-framework.sh defined run_test and complete_test, so the hook wraps
them, for the suite named in `LTVM_RANDOM_SUITE` only (`TESTSUITE`;
sanity inside sanity-compr keeps file order in `suite run`, and in a
queue is the suite shuffled): run_test records the name, message and
`ERROR_TYPE` (run_test_must_fail), and complete_test, which every suite
calls once at its end, first takes the `.ltsh` subtests not yet taken
(ltsh_run_before), then runs every recorded subtest through the original
run_test with `LTSH_RUNNING` set, sorted by sha256 of `SEED:SUITE:NAME`
(python3 in the guest, else sha256sum).

ONLY, EXCEPT, START_AT and STOP_AT behave as before: the original
run_test filters each, and the spans are exclusions from the script's
list before any subtest runs. Top-level code between run_test lines now
runs before every subtest, and that and every other order dependency the
shuffle uncovers belong to the suites.  A suite that only runs another's
script (parallel-scale-nfsv3) keeps file order.

Because the order is a sort by key, two subtests keep their relative
order in any selection with the same seed: a narrower `--only`, a queue
job, what is left of one.

ltvm computes the same order (`random_order.order`) on the host.  With
no seed it picks one (`new_seed`, below 10^9), prints it on stderr with
the replay command (the command line with `--random-seed N` in place of
`--random-order`, less `--results-dir`), and keeps `random-order.json`
(seed, suite, planned order of the requested or listed subtests, replay)
in the run dir; the hook writes `random-order`, every subtest it
ordered. `summarize` adds `random_order` (`report`: applied, and whether
the subtests the `out` file shows starting followed the plan); the text
summary prints the seed, the check and the replay, and warns when the
order differs or the hook did not run.  inputs.json has the seed and
hook state under `random_inputs.subtest_order` and the variables in
`env`; `run_record.diff` compares the seed but not the per-run paths.
Results are scored by name, so the order changes no count.

### In the queue

In the queue the seed is the queue's (`config.random_order`, kept by
`--resume`, which refuses a new one) and the shuffle is within a job:
chunking, `--dial`, `--must-run`, subtest needs and placement pick each
job's subtests in file order first, so `tests`, `only` and the plan's
spans stay in file order, and `order` in the job is its run order.
Every job's run gets the seed (a job run whole too), and the worker's
progress and `remainder` read the attempt's subtests in run order
(`run_order`): after a crash, a hang or a loss the job goes on with the
one after the interrupted subtest in that order.  Kept mounts
and snapshots are unchanged: the mount-state check still decides
whether a mount is reused.  Mandatory subtests are judged by name, so
`--require` checks them whatever the order.  Each attempt's check is in
summary.json (`jobs[].attempts[].random_order`), and `random_order`
there has the seed, the replay and `not_as_planned` jobs; the job's
`random-order.json` replays it alone as `ltvm suite run VM SUITE --only
'<its subtests>' --random-seed N`.

## Wait census: `--wait-census` and `ltvm suite waits`

With `--wait-census` on `suite run` or `suite queue`, `start` installs
`/var/tmp/ltvm-waits/census.sh` on every node, hooks it into
cfg/local.sh (which rpc.sh sources on the servers) and starts a 1 s
/proc/stat sampler; run.sh sources it before auster.  It exports a bash
`sleep` function that logs each call with TESTNAME and the call stack,
using builtins only, so the wrapped sleep costs no fork beyond the real
one.  `collect` brings each node's `waits/` back to
`<dest>/waits/<node>/` and stops the samplers once the run is over.
Measured overhead: sanity 0a to 65n took 944 s plain and 952 s with the
census, same results. Only bash's `sleep` is seen: sleeps in C, perl, or
`sh -c` on a guest whose sh is dash are not.  `ltvm suite waits DIR...`
splits wall time into sleep, other idle (every node under `--idle-cpu`
CPUs) and busy, per suite and subtest, and ranks call sites and
framework helpers; `--source TESTS_DIR` reads each site's line, which
also marks sleeps sized by a timeout.  Without `--wait-census` nothing
in the run changes.  It is refused with `--timewarp`, whose guest clock
skips idle time.
