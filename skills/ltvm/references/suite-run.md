# Running one suite

For a whole suite, or a long `--only` list, use `ltvm suite`.  It starts
the suite the way CI does (unmounted, `CLEANUP_DM_DEV=false`, `auster -k
-v -r -H`, detached under its own session keyring); each of these was a
wrong result when left out (suite-by-hand.md says why):

```bash
id=$(ltvm suite run co1-single sanity)          # returns at once
ltvm suite run co1-single sanity --only '39r 42a'
ltvm suite run co1-single sanity --start-at 56 --stop-at 130   # a split
ltvm suite run co2 sanity-sec --env SHARED_KEY=true --wait  # cluster
ltvm suite status co1-single [$id]   # running / done rc=N / died
ltvm suite collect co1-single $id    # logs to ./ltvm-suite/..., summary
ltvm suite collect co1-single $id --debug-logs   # the debug logs as well
```

A cluster runs it from its first client.  `--wait` collects at the end
and exits non-zero on any failure; `status` flags a node that rebooted
during the run (a crash: `ltvm vm crash-collect <node>`).  One suite at a
time per VM or cluster; `run` refuses a second.

`ltvm create` makes 1 MDT unless told otherwise, and a suite's DNE
subtests skip on it: `suite run` on such a VM says how many ("about 67
of replay-single's subtests skip without more").  Make a VM for suites
with `--mdt-disks 2`, as the queue does.

Split a suite with `--start-at`/`--stop-at` (or `--only`, `--except`),
never `--env START_AT=`: auster clears ONLY, EXCEPT, START_AT and STOP_AT
before each suite, so as environment they ran the whole suite on every
VM.  `run` now turns them into the options, with a note.

A suite that passes ends unmounted, on ldiskfs and ZFS alike: auster
mounted Lustre, so it cleans up after a clean run (a failed one is
usually left mounted).  For ad-hoc checks afterwards, `ltvm llmount <vm>`
(`ltvm cluster llmount <cluster>`) mounts it again, reformatted.

Collected logs go to `./ltvm-suite/<target>/<run-id>/` under the
directory you run from; `run` and `collect` print the full path, and
`status` shows `collected to <dir>` once a run has been collected.
`--results-dir DIR` on `collect` or `run --wait` puts them elsewhere:
use it when the current directory is a git tree that should not get
them.  The `*.debug_log.*` files stay in the guest unless `collect` or
`run --wait` is given `--debug-logs`; the summary says how many were
left.

To read the results, start with `ltvm suite results DIR`, and `ltvm
suite logs DIR SUITE SUBTEST` for one subtest's logs, its console
included.  `--full-results` on the run keeps more when it fails; see "To
read a failure" in suite-queue.md.

## Hangs and crashes

`--wait` ends by itself when a subtest hangs (exit 6), a cluster node
crashes (exit 1) or one stops answering for 10 minutes (exit 4), so do
not poll beside it. It then saves every node's stacks, debug buffer and
kernel log in `failure/` in the results, and leaves the run and the
machines as they are, for a look. Restart the machine to use it again.

A subtest is taken as hung after 10 times its usual time, at least 30
minutes and at most an hour over the usual. That comes down to 5 minutes
or 3 times the usual once a kernel reports a blocked task.
`--hang-minutes M` sets the limit yourself, for a
subtest you made slower or one you expect to hang: `--hang-minutes 2`.
`0` turns it off. The suite's setup and cleanup keep their own limit.

Failures and kernel reports are printed as they come. `ltvm suite status`
shows how long the run and its subtest have taken and what has failed so
far.

## Did what I asked for run?

A `--only` run reports each requested subtest as passed, failed,
skipped (with the reason) or missing (a typo, or the run stopped
first): `requested: 2 of 5 passed` and a warning in the text summary,
`requested.not_passed` under `--json`. Setup and cleanup rows are not
counted as passes. With `--wait`, such a run exits 5 when nothing
failed but a requested subtest did not pass (a failure still exits 1).
`--require ran` allows skips but not missing subtests, and `--require
none` only reports, for the rare run where a skip is expected. Whole
suite and `--start-at`/`--stop-at` runs are unaffected:

```bash
ltvm suite run co1-single sanity --only '24H 100' --wait    # 5 if 24H skips
ltvm suite run co1-single sanity --only '24H 100' --wait --require ran
```

A subtest the suite leaves out without `SLOW=yes` is skipped, as in CI;
`--slow` runs it.

## Random order

`--random-order` runs the selected subtests (or the whole suite) in a
random order, to find subtests that depend on the ones before them.
ltvm picks a seed and prints it with the command that replays the same
order; `--random-seed N` gives the seed yourself. The seed is in the
summary (`random_order` under `--json`), in `random-order.json` beside
the results and in `inputs.json`, and the summary says whether the
subtests started in the planned order. The order is a sort by a hash
of the seed and each subtest's name, so a narrower `--only` with the
same seed keeps the order of the subtests it still has: useful for
cutting a failing order down. Expect failures that file order never
shows; most are order dependencies in the suites, not Lustre bugs:

```bash
ltvm suite run co1-single sanity --only 0-30 --random-order --wait
ltvm suite run co1-single sanity --only 0-30 --random-seed 81234 --wait  # replay
ltvm suite queue sanity ... --random-order   # each job's subtests shuffled
```

## Shorter timeouts

For a patch-level run, `--short-timeouts` (on `suite run` and `suite
queue`) sets `ldlm_enqueue_min=20` on every node and `RECOVERY_TIMEOUT=5`:
the recovery suites finish 20 to 35% sooner with the same results.
Leave it off for branch and batch runs, which keep the real timeouts.

## The network code on one VM

To test the network code on a single VM, add `--real-nids` to `suite
run` or `suite queue`, or to a deploy or a mount (`deploy-lustre --mount`,
`llmount`, and their `cluster` forms): the VM talks to itself through
socklnd (o2iblnd on a SoftRoCE VM) instead of `0@lo`, which bypasses the
LND.  It works with `--timewarp`.  It stays on for later mounts and runs
on that VM until `--no-real-nids`.  The deployed Lustre needs one LNet
change; without it the mount or the run fails and says so.  See
docs/REAL_NIDS.md.

## Where the time goes

To see where a run's time goes, add `--wait-census` to `suite run` or
`suite queue`.  Every `sleep` the suite's shells run is logged with its
subtest and call stack, and each node's CPU use is sampled once a
second; `collect` brings both back under `waits/<node>/` (not with
`--timewarp`, whose clock is not the wall clock).  Then `ltvm suite
waits` prints the split:

```bash
ltvm suite waits ./ltvm-suite/co1-single/<run-id> --source <tree>/lustre/tests
ltvm suite waits <queue-dir> -o waits.json   # every job of a queue
```

It gives wall time split into sleeps, other idle (no node busy, no sleep:
a timeout inside Lustre, a remote command) and busy, per suite and
subtest, then the sleeps by call site and framework helper, and which
timeout each one scales with.  Subtest edges come from whole-second
banners, so per-subtest figures are good to about a second.
