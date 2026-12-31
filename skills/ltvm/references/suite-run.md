# Running one suite

For a whole suite, or a long `--only` list, use `ltvm suite`.  It starts
the suite the way CI does -- unmounted, `CLEANUP_DM_DEV=false`, `auster
-k -v -r -H`, detached under its own session keyring -- each of which
was a wrong result when left out (the paragraphs below say why):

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
during the run (a crash: `ltvm vm crash-collect <node>`).  One suite at a time per
VM or cluster; `run` refuses a second.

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
ltvm suite run co1-single sanity --only '24H 100' --wait                 # exit 5 if 24H skips
ltvm suite run co1-single sanity --only '24H 100' --wait --require ran   # skips allowed
```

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
run` or `suite queue`: the VM talks to itself through socklnd (o2iblnd on
a SoftRoCE VM) instead of `0@lo`, which bypasses the LND.  It works with
`--timewarp`.  The deployed Lustre needs one LNet change; without it the
run stops before the suite and says so.  See docs/REAL_NIDS.md.

## Where the time goes

To see where a run's time goes, add `--wait-census` to `suite run` or
`suite queue`.  Every `sleep` the suite's shells run is logged with its
subtest and call stack, and each node's CPU use is sampled once a
second; `collect` brings both back under `waits/<node>/` (not with
`--timewarp`, whose clock is not the wall clock).  Then:

```bash
ltvm suite waits ./ltvm-suite/co1-single/<run-id> --source <tree>/lustre/tests
ltvm suite waits <queue-dir> -o waits.json   # every job of a queue
```

prints wall time split into sleeps, other idle (no node busy, no sleep:
a timeout inside Lustre, a remote command) and busy, per suite and
subtest, then the sleeps by call site and framework helper, and which
timeout each one scales with.  Subtest edges come from whole-second
banners, so per-subtest figures are good to about a second.

## By hand, inside the VM

For a single subtest by hand:

```bash
ssh co1-single 'sudo -E ONLY=42a bash /usr/lib64/lustre/tests/sanity.sh'
ssh co1-single 'cd /usr/lib64/lustre/tests && sudo -E ./auster sanity --only 42a'
```

auster's `-s` is `SLOW=yes`, not "suite": CI runs `SLOW=no`, so leave it off
unless the slow tests are the point.  Through ltvm it is `--slow`, on `suite
run` and `suite queue`; a queue without it names the subtests it leaves out.

Mount first. Only llmount.sh formats the targets, so on a VM that has
never been mounted a bare `sanity.sh` fails setup with "has not been
formatted with mkfs.lustre". `deploy-lustre --mount` or `ltvm llmount
<vm>` does it (`ltvm cluster llmount <cluster>` for a cluster), and
`deploy-lustre` without `--mount` says so when the targets are blank.
`REFORMAT=yes` on the suite, or `auster -r`, formats as well. Both
`llmount`s take down a Lustre that is already mounted and reformat, as
`deploy-lustre --mount` does.

For a whole suite, start unmounted, as CI does, and let auster format
and mount:

```bash
ssh co1-single 'cd /usr/lib64/lustre/tests && bash llmountcleanup.sh &&
    auster -k -r -H sanity'
```

A suite that finds Lustre already mounted -- by `deploy-lustre --mount`,
`llmount`, or an earlier suite in another shell -- takes the raw disks
(`/dev/vdb`...) as each target's device instead of the dm-flakey mapper
it is mounted through, so tests that read the device behind Lustre's back
see stale data: sanity 39r fails every time.  `-H` makes `--only` honour
the suite's `ALWAYS_EXCEPT` list; without it, a test named in `--only`
runs even when CI skips it as known-broken.

After llmount or a suite, each server target sits on a dm-flakey device,
`/dev/mapper/<facet>_flakey` (`mds1_flakey`, `ost1_flakey`), and is
mounted as type `lustre_tgt`. To remount one by hand use that device and
type: `mount -t lustre_tgt /dev/mapper/ost1_flakey /mnt/lustre-ost1`.

A suite left running after the ssh that started it has gone needs a
session keyring of its own:

```bash
ssh co1-single 'cd /usr/lib64/lustre/tests &&
    setsid nohup keyctl session - ./auster -k -r -H sanity-sec \
    > /tmp/sec.out 2>&1 < /dev/null &'
```

Without `keyctl session`, the job inherits the ssh login's keyring,
which is revoked at logout, and every encryption test then runs
without encryption: mount reports "could not insert dummy encryption
key into session keyring" and sanity-sec fails a dozen tests.

Auster logs land in `/tmp/test_logs/YYYY-MM-DD/HHMMSS/` inside the VM.
Redirect long runs to a file and grep the file afterwards rather than
piping a slow command through `grep`.

### Fewer targets, another backend: cfg/local.sh

The VM's shape is in `cfg/local.sh`: deploy appends blocks setting
`MDSCOUNT`, `OSTCOUNT`, `MDSDEV*`/`OSTDEV*`, the sizes and `FSTYPE` (and
on a cluster which node holds what) after the stock `${VAR:-default}`
lines. The two counts and `FSTYPE` still take the environment's value,
as on a stock tree, so `MDSCOUNT=1` or `OSTCOUNT=1` runs fewer targets
than the VM has (a larger one puts the extra OSTs in files under /tmp),
and `FSTYPE=ldiskfs` runs ldiskfs on a VM deployed with `--zfs`. Reformat
with the same count:

```bash
ssh co1-single 'cd /usr/lib64/lustre/tests && MDSCOUNT=1 bash llmount.sh'
ssh co1-single 'MDSCOUNT=1 ONLY=42a bash /usr/lib64/lustre/tests/sanity.sh'
```

The rest -- devices and sizes -- are plain assignments and win over the
environment. A VM deployed by an older ltvm takes the counts and
`FSTYPE` from the environment only after its next deploy.

On a cluster the servers run parts of a suite (`rpc.sh`) from their own
`local.sh`, without the client's environment. There, point `CONFIG` at a
file that sources local.sh and then sets the count, on every node
(`cluster exec`):

```bash
printf '. /usr/lib64/lustre/tests/cfg/local.sh\nMDSCOUNT=1\n' > /root/one-mdt.sh
CONFIG=/root/one-mdt.sh ONLY=42a bash /usr/lib64/lustre/tests/sanity.sh
```
