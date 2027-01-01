# The flake farm: `ltvm suite flake`

Read this before changing `suite_flake.py`, `flake_stats.py` (the bisect
uses it too) or `suite_capture.py`.  The user's view is
[docs/FLAKE_FARM.md](../FLAKE_FARM.md).

## How it runs

Statistics are in `flake_stats.py`, capture in `suite_capture.py`.  The
farm passes its machine options to `queue_command.config_from_args`. The
queue's `Ops` creates, deploys and retires machines owned by
`suite-flake:<dir>`. Each worker uses the same start, wait, status and
collection methods as a queue job. The farm sets `ONLY_REPEAT` and
`ONLY_MINUTES` for each batch. It uses `keep_mounted` and `reuse` as the
queue's same-suite jobs use them, and `stop_on_error` (auster's
`--stop-on-error`: the suite exits with `STOP_NOW_RC` 111 at the first
failure, skipping cleanup).

`judge()` turns a batch into pass, failure, crash (a node's boot_id
changed), skipped or infra.  Every iteration is its own results.yml
entry under ONLY_REPEAT, so `batch_rows` counts them, with the
framework's setup and cleanup entries left out.

`follow` waits in `WAIT_WINDOW` windows.  Between them it asks for the
run's status, which has the live count, checks the farm's stop flag (and
stops the run's session with `suite_run.stop_run` when the rule says
so), and asks a `suite_watch.Watch` whether the run is over, as the
queue does
([suite-run.md](suite-run.md#hangs-and-crashes-under---wait)).  A batch
that the farm has stopped is not taken as hung.

A hang, a crash, and a failure whose results did not come back are
named by `Farm.last_subtest`, which asks `queue_collect.what_ran`, as the
queue does, for the last step that the run was seen in.  A step that the
farm does not select has no name ("?"): the suite's cleanup, or a subtest
that `SANITY_ONLY` adds.

## Freezing a failure

A failure or crash goes to `Farm.freeze`: collect with debug logs,
`capture_node` per node, QMP stop, and with `--dump` `dump_memory` per
node (one at a time, `dump_lock`).  The machine is marked `keep` before
any of that can fail, and nothing destroys a kept machine.  A frozen
worker is replaced by a new machine (`Farm.replace`) while the rule
wants more reproductions.  A hang (the Watch's `timeout`) is frozen too.
A stop the farm sent counts
only when the run did not end on its own first (rc 111 or 0), so a
failure that raced the stop is kept.

farm.json, farm.log and summary.json are written by the queue's
`RunnerFiles` ([queue-runner.md](queue-runner.md)), so a full filesystem
does not end a farm that runs.  The log line names what could not be
written, and the next write has it.  Three cases are apart:

- A farm whose first farm.json cannot be written does not start.
- `freeze` writes a machine's nodes, with their QEMU pids and as paused,
  before it pauses them, and leaves them running when it cannot.  So a
  worker that farm.json has as `capturing`, with no runner, is a frozen
  one (`_open`), and `--thaw` and `--release` find its nodes.
- When the last write fails, the farm names the machines that are still
  there and exits 1.  So do `--release` and `--thaw` when what they did
  could not be written.

`loop` freezes the machine before it writes the batch's line to the log
or its event to farm.json, so no error in those loses the reproduction.

A bare number's stop list (`stop_list`) has the number with one or two
lower case letters, and the names that `suite_run.deployed_subtests`
finds on the machine.  They are read once per deployment (`listed`).  When
that fails the batch goes on with the letters alone, the log says so, and
the next batch tries again.  `number_of` counts a number's subtests, those
listed and those with a result, to size a batch and to tell whether all
iterations are of one subtest, which `flake_stats.rate` asks.

One runner per directory (`flock` on `.runner.lock`); `--thaw` during a
run goes through `control.json`, and thaw checks each node's QEMU pid
against the one recorded at the freeze.

The stop rule is checked by the main thread each second over the summed
tallies (`flake_stats.stop_reason`); `batch_repeat` sizes each batch to
its share of an iteration cap.  The QEMU command line carries `-device
vmcoreinfo` for these dumps: without it drgn refuses a dump-guest-memory
core.
