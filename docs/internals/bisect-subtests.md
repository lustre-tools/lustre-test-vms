# Finding the subtests a failure needs: `ltvm bisect subtests`

Read this before changing `bisect_deps.py` or `bisect_ddmin.py`. Hosts,
builds, queues, judging and state are the commit bisect's
([bisect.md](bisect.md)).

## Overview

`ltvm bisect subtests` ([ltvm_pkg/bisect_deps.py](../../ltvm_pkg/bisect_deps.py),
the search in [bisect_ddmin.py](../../ltvm_pkg/bisect_ddmin.py)) finds a
small set of earlier subtests that a subtest fails only after (sanity
857 crashes after 51f and passes on a fresh VM without it).  It is a
mode of `ltvm bisect`, not a command of its own, because everything but
the search is the commit bisect's: hosts, builds in worktrees, one suite
queue per host and round, `judge_attempt`, the policy and its
confidence, the state file, `resume`, `status` and `stop`
(`runner_for` picks the runner by the state's `kind`).

```bash
ltvm bisect subtests --lustre-tree $CO/9 --commit origin/master \
    --suite sanity --subtest 857 --candidates '51a..51f 56a..56c' \
    --fail-rate 0.9 --mem 3072 --host local:vms=2,prefix=co110-d
```

## Cases

A case is some of the candidates (`--candidates`, names and `A..B`
ranges of the suite's order, default every subtest before `--subtest`;
`suite_order` reads the order from the commit's own scripts with `git
archive`, and those after the subtest are dropped), run as `ONLY='<case>
<subtest>'`, so in the suite's order, with any lettered subtests a bare
number would also run put in EXCEPT (`suite_plan.siblings`), and judged on the
subtest's own row alone (`exact`: `185` is not `185a`).  `case_key`
names it by a hash of its subtests; the run records carry it (`case`,
from the job's `bisect.case`), and `Deps.tallies` counts by it.  Each
run is on a fresh VM unless `--reuse-vm`: a VM that ran a case keeps its
cache and its debris (refused with `--fail-rate`, whose bound assumes
independent runs). Every case runs on the one commit, so after a
machine's first job each case starts from a restore of its snapshot (the
commit bisect's snapshots, [bisect.md](bisect.md)) rather than a new VM.
The commit is built once (`build_key` is `sha@host`), in the same
worktree each round. It runs on one `--host`: a failure one host shows
and another does not would make cases disagree, and nothing checks that
hosts agree.

Refused, as they would change what a case runs or proves:
`--setup-fail-is-bad` (a setup failure comes before any candidate),
`--env` setting ONLY, EXCEPT, START_AT, STOP_AT, ALWAYS_EXCEPT, a
per-test `ONLY_<n>`/`EXCEPT_<n>` or the suite's own `<SUITE>_ONLY`,
`_EXCEPT`, `_START_AT` or `_STOP_AT` (`selection_env`), an empty
`--candidates`, a `--subtest` that is not one of the suite's names, and
`resume --ways`.  A state from before the cases carried the suite's
order is refused rather than resumed (`runner_for`).  The report's rerun
line gives the EXCEPT the cases ran with.

## The search

The search (`Reducer.plan`, replayed from the tallies on every call, so
resume needs no search state).  Round 1 runs the subtest after every
candidate and alone: if it fails alone, or passes after all of them
(`needed` times), or either cannot be tested, it stops (exit 3), as soon
as either shows it.  With `--fail-rate 1`, a case that both passed and
failed ends the search as inconsistent (exit 4). Then ddmin: cut the set
into n parts in order (`chunks`); a part that fails becomes the set (n =
2); else a complement that fails (n - 1); else, while n < the set's
size, double n.  All of a step's cases run in one round.  A case that
skipped, was missing or unclear counts as not failing; when one of the
final single removals could not be tested, that subtest is reported as
unresolved rather than needed.  One needed subtest among N takes about
log2 N reduction rounds; k needed ones more, since parts stop failing
and n grows.

## Confirmation

This is `Reducer._confirm`.  The set ddmin stops on depends on the
outcomes, so the passes that let it stop are not a fixed sample: of the
many cases tried, one that does fail can pass its runs by chance, the
problem the commit bisect's final confirmation handles.  So once the set
is fixed, each single removal (the set less one subtest) is run again
under a key of its own (`case_key(case, "confirm")`, so only runs made
after the set was chosen count), until every removal has n passes.  A
removal that fails there is a smaller failing set, and the search goes
on from it (the empty set failing ends it: the subtest fails alone).

Each confirmation may wrongly accept a set, so the j-th gets the share
(1 - C) / (j (j + 1)) of the error (`allowance`), fixed before any
outcome, and needs |set| (1 - P)^n <= that share (`confirm_needed`); the
shares sum to 1 - C, so the search as a whole names a subtest that is
not needed with chance at most 1 - C, however many confirmations it
takes (the review found that giving each one the whole 1 - C reached
5.2% at C = 0.95).

A removal that cannot get its n fresh passes (its runs keep telling
nothing) leaves its subtest unresolved: kept in the sequence, listed as
not shown to be needed, and no confidence is claimed (the step shows
such a removal as `short`, not `good`).  With `--fail-rate 1`, a case
that both passed and failed in any phases together ends it as
inconsistent, naming the case.  The set's runs are topped up to the
policy's count under a third key (`final`), so they never change a step
already decided, and the report counts its passes and failures from
every phase, with runs that told nothing apart.

A failure is taken as proof, as in `bisect commits`, so the subtest must
pass alone (round 1 checks it).  With `--reuse-vm`, no failure rate is
claimed to be ruled out.
