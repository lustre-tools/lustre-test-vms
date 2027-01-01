# Results for a CI system

`ltvm suite results DIR` and `ltvm suite logs DIR` read a queue's or a
run's directory, or a copy of one, and answer in JSON.
[CI_RESULTS.md](../CI_RESULTS.md) has the schema and what consumers may
rely on; this page is about the code.  Tests share
`tests/results_fixture.py`.

- **`suite_results.py`**: `document()` derives the document from what is
  on disk, at any time.  Who passed comes from
  `queue_summary.job_history` and `summarize`, never from a second
  reading, and `results_fixture.agrees()` holds the two to the same
  counts; the queue's own end to end tests call it.  A suite run is read
  as a queue with one job (`_run_state`).  `write()` makes results.json
  when a session ends, and a resumed queue removes it first.
- **`run_console.py`**: each node's console from the launch of an
  attempt to its end, `console.<node>.log`, with `console.json` on how
  each was found.  At launch the queue records each log's length and a
  hash of the bytes before it, since QEMU truncates the log when it
  starts: a log that no longer has those bytes there is taken from its
  start.  `suite_run.start` also has every node print `ltvm: suite run
  <id>` through /dev/kmsg, by which `suite collect` and VMs on other
  hosts are cut.
- **`log_cuts.py`**: finds each subtest in a console or a suite log from
  the test framework's marker lines, as byte ranges.  Nothing is copied,
  and a node without a marker gets an empty list and the reason.
- **`run_end.py`**: where a run was when it broke off, from its logs and
  results, for the queue and bisect
  ([queue-runner.md](queue-runner.md)).
- **`crash_text.py`**: finds a panic's cause in a console or a dmesg.
- **`failure_capture.py`**: `--full-results`.  It keeps a failed
  subtest's debug logs, and for a hang or a crash each answering node's
  state, bounded in time and bytes, before the machine goes.
  `failure.json` has what it could not get.
- **`results_command.py`**: the two commands.

Nothing in `failure_capture`, `run_console` or `write()` raises: a
verdict never depends on them.

Changing or removing a field of the document means a new
`suite_results.SCHEMA`; adding one does not.
