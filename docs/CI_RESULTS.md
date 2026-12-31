# Test results for a CI system

What `ltvm suite queue` and `ltvm suite run --wait` leave behind for the
program that asked for the tests: one JSON document of the session, its
suites and their subtests, every node's whole console, and each
subtest's part of each log.  The interface is the document and two
commands; a consumer needs no knowledge of the directories.

```bash
ltvm suite queue sanity sanity-pfl --lustre-tree ~/lustre-release \
    --queue-dir /srv/ci/1234 --full-results

ltvm suite results /srv/ci/1234          # how it went, and each failure
ltvm suite results /srv/ci/1234 --all    # the whole document
ltvm suite logs /srv/ci/1234 sanity 64e  # the logs of one subtest
ltvm suite logs /srv/ci/1234 sanity 64e --kind console --node cl1-oss1 --print
```

Both commands read a queue's directory (`--queue-dir`), a run's results
directory (`--results-dir`), or a copy of either on another machine.
They work while the queue runs and after its runner died, from what is
on disk then.

## The document

When a queue or a run ends it writes the document as `results.json` in
its directory.  There is no such file before that: ask `ltvm suite
results --all`, which derives it anew.

```
schema       "ltvm-results/1"
generated    when the document was made
session      id, kind, status, fail_reasons, started, ended, counts,
             ltvm, target, kernel, fstype, clock, lustre
test_sets[]  a suite with its environment and shape:
             id, name, env, shape, status, duration, counts, runs, errors
  subtests[]   in the order they ran:
               name, status, duration, return_code, error, run, final,
               started, logs
runs[]       one attempt of a job, on one machine: id, job, attempt,
             test_set, machine, dir, started, ended, verdict, rc, ltvm,
             clock, crashes, nodes, missing
logs[]       every file of the session
```

Times are seconds since the epoch, durations are seconds.  A field ltvm
does not know is null.  Fields that are only there when they apply are
marked *if* below.

A queue cuts one suite into many jobs, and a job whose machine crashed
goes on with its next subtest on another.  That does not show in
`test_sets`: `sanity` is one set with all its subtests.  Each subtest's
`run` leads to the attempt it ran in.  ltvm runs no subtest a second time
because it failed, crashed or hung.  One does run again when ltvm itself
took its machine (an eviction, for memory or disk); then it can be listed
once per attempt, and `final` is true for the one that counts; `counts`
has only those.

`session.kind` is `queue` or `run`.  `session.lustre` has the `tree` it
was built from and `builds`, each version and commit that nodes ran with
those nodes' roles: more than one when servers and clients differ.
`clock` is `timewarp` when the run skipped idle guest time.

### Statuses

| Subtest | |
|---|---|
| `PASS`, `FAIL`, `SKIP` | as the test framework recorded; `error` has its message |
| `CRASH` | a node crashed while it ran; *if* known, `crashed` names the nodes and `error` is the line of the panic |
| `TIMEOUT` | the run passed its time limit in it |
| `ABORT` | the run ended in it for another reason: it died, or its machine was lost or evicted |
| `UNFINISHED` | it started and has no result, for no reason ltvm knows |
| `NOT_RUN` | it was planned and no run started it |
| `RUNNING` | it runs now |

`counts` can also have `PENDING`, the planned subtests still to come.  A
test set is `PASS`, `FAIL`, `SKIP` (the suite skipped itself), `RUNNING`
or `UNFINISHED`.  Its `errors` are failures that are no subtest's: a
machine that could not be made, results that could not be copied, a
crash in no known subtest.

A session is `PASS`, `FAIL` (with `fail_reasons`), `RUNNING`, or
`UNFINISHED` when its runner stopped before the end; `ltvm suite queue
--resume DIR` goes on with it.  `PASS` and `FAIL` are the exit status of
the queue or of `suite run --wait`, 0 or not.  A crash, a hang or a lost
machine always fails the session.  What an eviction cut off has `final:
false`, which `ltvm suite results` lists as `superseded`.

### A subtest

```json
{
 "name": "test_64e",
 "status": "CRASH",
 "duration": null,
 "return_code": null,
 "error": "LustreError: 4411:0:(osd_handler.c:1889:osd_trans_start()) ASSERTION( oh->ot_handle ) failed:",
 "run": "sanity-20261231-120000",
 "final": false,
 "started": 1798690803,
 "crashed": ["cl1-oss1"],
 "logs": [
  {
   "id": "jobs/sanity.1of2/console.cl1-oss1.log#sanity.test_64e",
   "name": "sanity.test_64e.console.cl1-oss1.log",
   "kind": "console",
   "node": "cl1-oss1",
   "path": "jobs/sanity.1of2/console.cl1-oss1.log",
   "size": 820,
   "run": "sanity-20261231-120000",
   "ranges": [[333, 1153]],
   "open": true
  }
 ]
}
```

*If* fields: `iteration` for a subtest repeated in one run
(`ONLY_REPEAT`); `within`, the outer subtest, and `suite` for one of a
suite that ran inside another's subtest; `inner_test_set` for a subtest
whose whole inner suite the queue ran as jobs of its own; `framework` for
the suite's `setup` and `cleanup`, which `counts` leaves out unless they
failed.

### Logs

| Field | |
|---|---|
| `id` | names the log in this document; pass it to `suite logs --id` |
| `name` | a file name to show or save it under |
| `kind` | see below |
| `node` | whose it is, or null |
| `path` | the file, relative to the directory; `.gz` is compressed |
| `size` | bytes of the file, or of the cut |
| `run`, `test_set`, `subtest` | *if* it belongs to one |
| `ranges` | *if* it is a cut: `[start, end)` byte ranges of the file |

A log with `ranges` is part of a file, not a file of its own.  An empty
list means the log has nothing of that subtest, and `why` says so: a
node that printed no line for it, for example because its console level
was lowered.  `open` says that the cut runs to the end of the log, since
nothing says where the subtest ended: it hung or crashed.

| `kind` | |
|---|---|
| `console` | a node's serial console from the run's start to its end, crash and reboots included |
| `suite_log`, `output` | the suite's output; everything auster printed |
| `test_log`, `dmesg` | a failed subtest's output, and each node's kernel log, as the test framework saved them |
| `debug_log` | a node's Lustre debug log |
| `tasks`, `memory`, `lustre` | of a hang or a crash: a node's blocked tasks and all stacks; its memory state; its devices, imports and recovery |
| `crash_dmesg`, `vmcore` | a crashed node's kernel log and memory dump |
| `results`, `inputs`, `node` | results.yml; what the run used; the framework's description of a node |
| `queue_log`, `machine_log` | what the queue did; what ltvm printed making and removing a machine |
| `other` | anything else in the directory |

`path` of a vmcore is where it is on disk.  They are large; `--grep`
leaves them out unless asked for by `--kind` or `--id`.

### Runs, nodes and crashes

`runs[].nodes` has each node's `name`, `hostname`, `roles`, `target`,
`variant`, `distro`, `arch`, `kernel`, `lustre_version`,
`lustre_commit`, `fstype`, `vcpus`, `mem_mb`, `nids` and `targets`.
They are per run because a queue's machines need not be alike.

`runs[].crashes` has, for each node that crashed, `kind` (`assertion`,
`lbug`, `bug`, `oops`, `lockup`, `hung_task` or `panic`), the `line`
itself, *if* known `function` and `at` (file and line), the `subtest`
the node was in, and the ids of its `kernel_log` and `vmcore`.  That
subtest need not be the one with status `CRASH`: it can pass after a
server died, and the run then stops in a later one.

`runs[].missing` has what could not be got, as `kind`, `node` and `why`.
Read it before concluding that a log is absent because nothing
happened.

`runs[].verdict` is how the attempt ended: `done`, `skip`, `crash`,
`timeout`, `died`, `lost`, `evicted` and others; null while it runs.  It
is for people; decide by the statuses.

## Fetching

```bash
D=/srv/ci/1234
ltvm suite results $D | jq '.failures[] | {test_set, name, status, error}'
ltvm suite logs $D                           # every log of the session
ltvm suite logs $D sanity --kind console     # one suite's
ltvm suite logs $D sanity 64e                # one subtest's, all attempts
ltvm suite logs $D sanity 64e --run RUN      # one attempt's
ltvm suite logs $D --id ID --print           # one log, by its id
ltvm suite logs $D sanity 64e --kind console --grep 'evict|LBUG'
```

Without `--print` the answer is JSON.  With `--grep` it is the matching
lines (`matched`, and up to 1000 `matches` with `id`, `node`, `line` and
`text`), and `searched`, the logs that were looked at.  `--print` writes
the text itself, uncompressed, with an `==> id <==` line before each log
when there are several.  Exit status 0 means that the question was
answered, whatever the tests did; 2 that the directory, suite, subtest
or log is not there; 1 any other error.  Errors are JSON on stderr.

To read a cut without ltvm, seek to each range's start and read to its
end.

## More on failures: `--full-results`

An option of `suite queue` (kept by `--resume`, which can also add it),
`suite run --wait` and `suite collect`.  Without it a failed subtest has
its console cuts, test_log and dmesg, and a crash its kernel log and
dump.  With it:

- a failed subtest also has its Lustre debug logs from every node,
  compressed;
- when a run hangs, dies or crashes, every node that still answers is
  asked for its debug log, kernel log, blocked tasks and stacks, memory
  and Lustre state before its machine goes.  Each node has two minutes
  for this.

An attempt keeps at most 256 MiB of these.  When the results are on the
same filesystem as the VMs' disks, they stop at the disk floor.  What was
left out is in `missing`.  None of it can change a result.

A `suite collect --full-results` of a run that is still going takes the
same look at its nodes, which empties their debug logs.

A console is kept whole up to 64 MiB per node and run.  A longer one
keeps its first 16 MiB and its last 48, with a line where the rest was,
and its log entry says how much is gone in `left_out`.

A queue over several hosts (`--host`) has its results here only once
they are copied back, when each host's part ends.

## Stability

`schema` is `ltvm-results/N`.  Within one N, fields, statuses and kinds
are only added, so ignore what you do not know, and treat an unknown
subtest status as a failure.  Anything removed or changed in meaning
raises N.  File names and directories are not part of the promise: use
`path` and `id` as given, and do not parse them.
