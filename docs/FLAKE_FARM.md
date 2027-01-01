# Flake farm: `ltvm suite flake`

`ltvm suite flake` runs one Lustre subtest (or a short list) over and
over on several VMs or clusters until it fails, then keeps the machine
that failed paused, with its logs, its Lustre debug buffer and
optionally a memory dump of every node.  Use it for a subtest that
fails once in tens or hundreds of runs: by hand that meant making VMs,
looping `ONLY=` under auster, and racing the test's cleanup to the
failing node.

```bash
# sanity 56x on 4 VMs until it fails once, with a vmcore of the failure
ltvm suite flake sanity 56x --lustre-tree ~/lustre-release --workers 4 \
    --prefix co3f --dump

# a cluster shape, three failures, at most two hours
ltvm suite flake sanityn 77k --shape cluster:servers=combined,clients=2 \
    --lustre-tree ~/lustre-release --workers 2 --failures 3 --time 120

# machines you already deployed (never destroyed by the farm)
ltvm suite flake sanity 56x --on co1-single --on co2-single

# the rate of a subtest that may not fail at all: 2000 iterations
ltvm suite flake sanity 56x --lustre-tree ... --failures 0 --iterations 2000

ltvm suite flake --status DIR [--json]   # rate, workers, frozen machines
ltvm suite flake --stop DIR              # stop a running farm
ltvm suite flake --thaw DIR              # unpause frozen machines to ssh in
ltvm suite flake --release DIR           # destroy them when done
ltvm suite flake --collect DIR           # rewrite summary.json
```

As `ltvm suite run` does, `--on` refuses a machine that another session
has claimed, that is down, or on which a suite is still running.

The runner stays in the foreground and prints a line per batch; run it
in the background (or under nohup) and read `--status` from elsewhere.
Its directory defaults to `./ltvm-suite/flake-SUITE-<time>/`.

## What a run looks like

```
flake farm .../flake-flaky-demo-...: flaky-demo 1 on single, ended (failures), 9m02s
  rule: stop at the first failure
  412 iterations to the first reproduction: rate 0.0061% to 0.89% (95%, from iterations to first failure)
  The farm stopped at the first failure, so the interval comes from the number of iterations to it and assumes independent iterations. For a rate, run with --failures 0 --iterations N.
  ...
  FROZEN co47-f3 (1 FAIL): evidence in .../frozen/co47-f3
    paused; to log in: ltvm suite flake --thaw DIR, then ssh co47-f3
    vmcore of co47-f3: .../frozen/co47-f3/co47-f3/vmcore
  release: ltvm suite flake --release DIR
```

## How it works

**Iterations without a remount.**  A worker runs the subtest in
batches.  A batch is one auster run with `ONLY_REPEAT=--batch` (default
20) and `ONLY_MINUTES=--batch-minutes` (default 10): test-framework's
`run_test` repeats the subtest that many times, removing `$tdir` and
`$tfile` between runs, with no cleanup or setup in between.  The batch
also passes auster `--stop-on-error` with the subtests, so the first
failure makes the suite exit at once (auster's `STOP_NOW_RC`, 111)
without cleaning up: the node stays in the state the failure left.  A
batch that passed leaves Lustre mounted and the next one reuses it, as
`suite queue` does (`keep_mounted`, `REUSE_CHECK`).  Setup is paid once
per machine, and each iteration costs the subtest plus about half a
second; the batch's own start costs a few seconds.  A list of subtests
runs each `--batch` times in turn, in the suite's order (auster's
`--only` selects, it does not order).  A bare number (`56`) selects
its lettered subtests, and the farm stops on any of them: on those with
one or two lower case letters, and on the other names (`27Ca`) that it
finds in the suite's script on the machine.  Each of them counts as a
subtest: `--iterations 100` of a number with four runs each 25 times.

**On a failure** the worker stops at once and, while the guest still
runs, copies the batch with its debug logs to `frozen/<machine>/auster/`
and from every node saves `lctl-dk.log` (the debug buffer),
`lctl-params.txt`, `dmesg.txt`, `uptime-boot.txt`, and the crash dump
(`crash-dmesg.txt`, `crash/`) if the node crashed.  test-framework's
`error()` already dumped every node's debug buffer at the moment of the
failure, into `auster/logs/*/*/*.debug_log.*`, so that is where the
failure's trace is; `lctl-dk.log` holds what the node logged after it.  Then it pauses every
node with QMP `stop` (`--no-pause` leaves them running): the guest's
clocks stop, so no timer fires and no client is evicted while it waits
for you.  A machine that `farm.json` could not record, on a full
filesystem, is kept but not paused.  With `--dump` (format `elf`, or `kdump-zlib`) QEMU writes each
node's memory to `frozen/<machine>/<node>/vmcore` with
`dump-guest-memory`; the guest is not killed and stays paused.  An ELF
dump of a 2 GB guest takes about a second and 2 GB of disk; kdump-zlib
takes 4 to 10 s and 160 to 900 MB, depending on how much of the guest's
memory is in use.

`lustre-crash recipes overview --vmlinux <vmlinux> --vmcore vmcore`
reads either format, and so does `crash`.  The vmlinux is the target's
kernel artifact, `artifacts/<target>/<arch>/kernels/<kver>/vmlinux`.
`drgn -c vmcore -s <vmlinux>` reads an ELF dump directly, but a
kdump-zlib dump needs `drgn --architecture x86_64`, since QEMU leaves
the machine name empty in its header (lustre-crash takes the
architecture from the vmlinux).  Reading any dump needs QEMU's
`vmcoreinfo` device, which every ltvm VM now has: a VM started before
that change must be restarted before its dump is readable.

**A crash** (a node rebooted during the batch: its boot_id changed, or
its console has a panic) is
a reproduction too, counted apart from failures and as one iteration
(the one that crashed).  **A hang** is an iteration that runs far past
what the subtest usually takes: 10 times that, at least 30 minutes and
at most an hour over it, and less once a kernel reports a blocked task,
as for `suite run --wait`.  `--hang-minutes M` sets the limit yourself,
and 0 turns it off.  test-framework
checks `ONLY_MINUTES` only between iterations, so a hung subtest would
never end its batch.  It is frozen like a failure, with the run still
going in the guest.  A crashed node is frozen like a failure too.  The
farm saves the host's dump of the node, and its `/var/crash`, which only
a guest booted with `--kdump` fills.  `suite flake --release` deletes
the host's copy with the VM: it first saves any dump written since the
capture, and keeps a VM whose dump it cannot save.

**Infrastructure trouble is not a reproduction.**  A machine whose QEMU
is gone, that does not answer ssh for 10 minutes, that cannot be made,
deployed or prepared, or whose batch ended without running the subtest
(setup failed, a framework step failed) is counted under `infra` and
reported apart.  The worker destroys and remakes its machine, up to
`--max-remakes` times (default 2); a machine given with `--on` is not
remade, and its worker ends.

**The stop rule** is checked over all workers once a second:
`--failures N` reproductions (default 1; 0 turns it off),
`--iterations N` in total, or `--time MIN`.  Until it is met, the other
workers run on after one freezes, and a new machine takes the frozen
one's place (`--on` machines are not replaced), so `--failures 3`
freezes three machines whatever `--workers` is.  When it is met, the running batches are stopped (an
iteration cap instead lets them end: each batch asked for no more than
its share of what was left) and the farm destroys every machine it made
that is not frozen.  A subtest that only skips on the shape stops the
farm (`skipped`).

**The rate.**  How the farm reports a rate depends on how it stopped.
A run that ends at a number of iterations or a time limit is a fixed
number of trials, so the failure rate is reproductions over iterations,
with a Wilson score interval (`--confidence`, default 0.95).  With no
failure the summary gives the interval's upper bound ("rate below 0.7%
at 95%").  `runs_for_95` in the JSON is how many iterations it takes to
see a failure with 95% probability at that rate.  For a rate to quote,
run with `--failures 0 --iterations N`.

A run that stopped at its failure limit is not a fixed number of
trials: how long it ran depended on when the failure came.
Reproductions over iterations would then run high (for a true rate of
1%, the mean of that figure is about 4.7%) and a Wilson interval would
hold the true rate only about 84% of the time at a nominal 95%.  So the
summary gives no point rate and no `runs_for_95` for such a run.  With
one subtest and the default `--failures 1`, it reports the iterations
to the first reproduction and an interval for the rate from the
geometric distribution: the low end is the rate at which a failure
this early has 2.5% probability, and the high end the rate at which
getting this far without one has 2.5% probability.  That interval
holds the true rate at least 95% of the time for independent
iterations.  With several subtests, or a limit above one failure, it
gives the counts and the stop reason only, with the counts per
subtest.  In the JSON, `total.interval` says which: `wilson`,
`geometric` (with `trials_to_failure`), or null.  Iterations on one
mount are not fully independent, and parallel workers may finish an
iteration or two after the failure before the stop reaches them, so
read either interval as a guide.  The summary
also gives the mean subtest duration from results.yml, and the farm's
iterations per hour of wall time with the batch time per iteration,
which is what an iteration costs once auster's start and the farm's
looks are counted.

**Machines** are made with the queue's own Ops: `ltvm create --wait`
(the host memory budget and its wait apply) and `deploy-lustre`, or
`cluster create --wait` and `cluster deploy` for a cluster shape (one
cluster create at a time).  `--shape` takes `single`, `cluster`, a
preset (`ipv6`, `interop`, `dne-selinux-ssk`) or a SPEC as for `suite
queue --shape` (`cluster:clients=1,servers=combined`, `single:mdts=1`).
Names are `PREFIX1`... or `PREFIX-cl1`... (default prefix `ltvmf`), and
each machine's owner is `suite-flake:<dir>`: the farm deploys to and
destroys only its own.  `--prep SCRIPT` runs a bash script as root on
every node before the first batch, for installing a test or setting a
fail_loc hook.

One runner holds a farm directory at a time (a lock file); `--thaw`
while it runs asks the runner to do it, and `--release` waits for it
to end.  `--thaw` resumes only nodes still running the QEMU the farm
froze, not a VM made since under the same name.

**Another host.**  The farm runs where its VMs run.  To use a second
host (Sookie, say), run a second farm there with the same subtest and
read both with `--status`; the two do not share a stop rule.

## Files

The farm directory holds:

- `farm.json`: the state, rewritten on every change (config, stop rule,
  each worker's state, tally and frozen record, events);
- `farm.log`: the runner's lines;
- `vms/<machine>.log`: create, deploy and destroy output;
- `workers/<machine>/<run-id>/`: each batch, as `ltvm suite collect`
  leaves it;
- `frozen/<machine>/`: the evidence (above);
- `summary.json`: what `--status --json` prints, written at the end;
  `--collect` rewrites it from the saved state (a batch the runner
  copied but had not yet counted when it died is not in it).

## Trying it

`docs/flake-farm/flaky-demo-prep.sh` installs `flaky-demo.sh`, a suite
whose test 1 writes a file to Lustre and then fails with probability
`FLAKY_PCT` percent:

```bash
ltvm suite flake flaky-demo 1 --env FLAKY_PCT=2 --workers 4 --dump \
    --prep docs/flake-farm/flaky-demo-prep.sh --lustre-tree ~/lustre-release
```
