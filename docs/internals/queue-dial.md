# The suite queue: the dial, mandatory subtests, the plan's cost

Read this before changing `suite_dial.py`, `suite_changes.py`,
`apply_dial`, `mark_must_run` and `plan_cost` in `suite_plan.py`, or
`--dial`, `--changed-since`, `--must-run` and `suite queue --require`.

## The dial: `--dial PCT`

`--dial` is off unless given.  `suite_plan.plan` works in two passes:
`_resolve_specs` settles every spec's subtests and estimates, then the
jobs are cut.  Between them `apply_dial` acts on all the specs at once,
whatever selections, splits or shapes made them. Each subtest the
bundled `suite-data/dial-values.json` has a value for (estimated bugs
caught per run, by backend, from a year of Autotest review testing; made
in lustre_design_docs `plans/test-selection-dials/`) costs its estimated
seconds times its shape's GB of RAM over all nodes (`suite_shape.size`).
They are taken by value over cost until PCT% of their total GB-hours is
spent; one that does not fit is left out and the next tried.

Subtests the file lacks, suites it lacks and suites run whole always
run, outside the budget.  A left-out subtest leaves its spec limited, so
its jobs get `--only`, and the bare-number rule
([queue-planning.md](queue-planning.md), Estimates and selections) puts
a left-out `185a` in the job's `--except` when `185` runs.

`--dial-rotate N` runs a left-out subtest anyway when sha1 of
`key\tsuite\tsubtest` is 0 mod N, the key being the tree's HEAD commit
or `--dial-key`, so each commit runs a fixed slice of the rest.

The record (`Dial.record`: shares of GB-hours and of estimated catches
kept, the always-run counts, `left_out_by` spec tag, and a `curve` of
the GB-hour and catch shares `--dial` 10 to 100 would give the same
selection, from the same budget rule) goes in queue.json as `dial`, into
the `--json` dry run and summary.json, and is printed with the plan;
`--resume` reads it and the jobs from the state, so it neither replans
nor takes `--dial`.

One row per subtest of the plan (`Dial.rows`, `DIAL_TABLE_COLUMNS`:
estimate and its source, cost, value, rank, cumulative shares in rank
order, decision) goes to `dial-table.tsv` and `.json` in the queue dir,
not into queue.json, which is rewritten on every change; a dry run
writes them with `--dial-table FILE` or prints them under `--json`.
`ltvm suite dial` (`dial_explanation`) explains all of this in plain
words, with the values file's window, alpha and date.

## Mandatory subtests

`--changed-since REV` and `--must-run SUITE=LIST` name them.
`suite_changes.since` diffs the tree's working tree against its merge
base with REV: a changed `<suite>.d/*.ltsh` makes every subtest it
defines mandatory; in `<suite>.sh` functions are compared by body (so a
moved one is no change) and a changed `test_X` or `run_test X` line, X
being a run_test name, is mandatory.

Changed helpers (non-subtest functions, lines outside functions,
test-framework.sh functions) are only listed, with the script's subtests
that call them.  The commits' Test-Parameters are parsed as data (shlex,
never run): ONLY words with a testlist are mandatory in each listed
suite; a bare testlist and every other directive are reported as not
used.

`suite_plan.MustRun` carries these; `mark_must_run` (in `plan`, before
`apply_dial`) marks them in each spec, and `apply_dial` sets them aside
as `mandatory` rows (with a `why` column) outside the ranking and
budget, so PCT% is of the rest; `dial.record["mandatory"]` has their
count and GB-hours.  The record (`subtests` with reasons and specs,
`not_planned` with why, `helpers`, `notes`) is printed with the plan,
goes into the `--json` dry run and queue.json as `must_run` (older
queues wrote `required`, which `must_run_record` still reads); a
`--must-run` name not in the plan is refused.  Neither option goes with
`--resume`.

### Checked in the run

Mandatory subtests are checked in the run (`mandatory_report`, which
uses `suite_require.outcome`, `tally` and `unmet`).  For each mandatory
subtest and each queued selection (spec tag) that runs it, the summary
judges the last word of the jobs that hold it: passed, failed, skipped
(with the reason; a suite that skipped itself counts as skipped) or
missing.  Each job's outcome is logged when the job ends (`mandatory
123ac skipped (...); the queue fails`), and summary.json carries
`mandatory` (`require`, `tests`, `counts`, `not_passed`, `unmet`) and
each job's own under `jobs[].mandatory`. The queue's `--require` (`pass`
by default, `ran`, `none`; kept in `config.require`, and `--resume` may
change it) says what fails: an unmet one adds `mandatory subtest not
passed` to `fail_reasons`, and a skip allowed by `ran` is still printed
as a warning.  summary.json's `result` is `fail` when `fail_reasons`
holds anything (`a job failed`, a placed skip, or the mandatory check);
the queue exits 5 when the mandatory check is the only reason and 1
otherwise (`queue_exit`). Ordinary planned subtests keep their handling:
a skip is legal, no result fails the job.

## The plan's cost

`plan_cost` works it out and `cost_lines` prints it.  The plan prints,
and the `--json` dry run carries as `plan_cost`, the whole queue's
estimate in GB-hours of guest RAM (each job's `est` times its shape's
memory over all nodes), split into the subtests the dial ranked and
kept, the mandatory ones, those that always run (all the rest without a
dial), and the jobs' fixed setup (each job's `setup`); each shape's line
gives its own total.  The dial's own line counts only the ranked share:
at `--dial 25` the ldiskfs split review plan ranks and keeps 9.3 of the
25.2 GB-hours the queue costs (54.9 at `--dial 100`).
