# Bisecting commits: `ltvm bisect commits`

Read this before changing `bisect.py`, `bisect_search.py`,
`bisect_hosts.py` or `cli/bisect.py`.  `ltvm bisect subtests`
([bisect-subtests.md](bisect-subtests.md)) runs on all of it but the
search.

## Overview

`ltvm bisect commits` ([ltvm_pkg/bisect.py](../../ltvm_pkg/bisect.py), the
search in [bisect_search.py](../../ltvm_pkg/bisect_search.py), hosts in
[bisect_hosts.py](../../ltvm_pkg/bisect_hosts.py)) finds the first commit a
test fails on, testing `--ways` commits a round instead of one, so an 8
way split takes about 4 rounds over 3,000 commits where halving takes 12.

```bash
ltvm bisect commits --lustre-tree $CO/9 --good v2_17_50 --bad origin/master \
    --suite sanity --only '64d 64e' --judge 64e --fail-rate 0.5 --ways 6 \
    --host local:vms=2,prefix=co110-b \
    --host sookie:ssh=paf@sookie.dilger.ca,port=22163,dir=/var/cache/ltvm/paf/bisect,ltvm=/var/cache/ltvm/paf/bisect/ltvm/ltvm,vms=8
ltvm bisect commits ... --script check.sh      # a script instead of a suite
ltvm bisect status|resume|stop DIR
```

## A round

`CommitSearch.next_round` picks the commits (`split_points`: `--ways` of
the untested commits between the last good and the first bad, cutting
them into equal parts; commits still short of a verdict first).
`Bisect.assign` spreads them over the hosts by `vms=`, all of one
commit's runs on one host so it is built once, and a commit built before
stays where it was built.  A host where no run of its last round
finished on a VM (`lost_hosts`: no verdict in `VERDICTS`, so a commit
that does not mount does not count against it) gets no more commits
until a `resume`, unless that would leave no host.

Per host (`host_round`, a thread): the commits reach the host's
repository (`Git.ensure`), each is checked out in a worktree
(`worktree_for`: the one already holding it, else the free one holding
the nearest commit, so later rounds build incrementally;
`wt-bisect-<id>-<n>` beside the checkout here, `DIR/<id>/wt-<n>` on a
remote host, where `<id>` is the bisect dir's name and a random part,
and a path that exists already is skipped; `Git.worktree` refuses a path
that is not a worktree of the repository, and `remove_worktree` leaves
anything git will not remove), and built with `ltvm build lustre`,
`builds=` at once (default 2), each still waiting for the host's build
slot (memory and make jobs).

Builds are cheap after the first: the tree is mounted at /lustre in the
container whatever the worktree, so ccache hits across worktrees, and
the configure cache skips configure; a fresh worktree built in 20 s to
80 s here.

A build reused on resume is checked first (`Git.holds`: HEAD is the
commit and no tracked file changed).

### The round's queue on each host

Then the commits that built get their runs as jobs of one `ltvm suite
queue` on the host: `make_queue` writes its queue.json (one shape per
commit, the default single VM or `--shape SPEC`, with a `lustre_tree`
key, which `Ops.deploy_argvs` deploys instead of the queue's tree) and
`start_queue` runs `ltvm suite queue --resume QDIR` detached, so the
queue's admission, disk floor, memory watcher, fair share with the
host's other queues, crash capture and inputs.json all apply.  A commit
whose machine cannot be made or deployed four times is given up alone;
the round's other commits run.

The queue's own `lustre_tree` is a path that does not exist: an ltvm
that does not know shape trees fails its deploys rather than test the
wrong commit.

Jobs carry `max_attempts: 1` (`finish_attempt` honours it: the job does
not go on after a crash, a hang or a dead run, which would mix a second
run into the first's outcome; `prepare_resume` keeps such a job's
attempt once it has a verdict), `keep_mounted` is off (each run formats) unless snapshots are on (below), and `--fresh-vm`, or
`--fail-rate`, marks them `fresh`: runs that share a boot are not the
independent trials the confidence assumes.

### Fresh runs start from a memory snapshot

Fresh runs start from a memory snapshot by default
(`Bisect.snapshot_refusal`, `--no-snapshots` turns it off): the queue
gets `snapshots` and `keep_mounted`, so each machine (one per commit's
shape) formats and mounts on its first job, saves itself, and restores
before every later job of that commit, as `--snapshots` does for any
queue.  A fresh job never takes a kept mount, so every run after the
first starts from a restore.  Restores of one snapshot do not repeat the
guest's random numbers: /dev/urandom read after each of two restores
differed on rocky8 and rocky9 guests.  A queue with no more runs than
the host's VMs takes none, since each run then has a machine of its own
and a snapshot only costs its first job about 20 s.

Runs that may share a VM (no `--fresh-vm` or `--fail-rate`, `subtests
--reuse-vm`) take no snapshot. A shape `snapshot_shape_refusal` refuses
(failover, `--ost-pi`, shmrdma and the rest) or a local host
`mem_snapshot.host_problems` refuses runs as before, with one note in
bisect.log; a remote host that cannot take snapshots turns them off in
its queue on `--resume`, with a note in the queue's log, and a machine
the queue refuses formats as in any queue.  A state from before
`snapshots` resumes without them.

The deploys get no `--configure` (the build had it; deploy given any
`--configure` builds again on every job, which would also drop a
`--script`).  Deploy rebuilds only staging that is stale or for another
kernel; a rebuild there would use the target's default configure, a
known gap with `--configure`.

### Following a queue, and stopping in between

The queue is recorded in the state before it starts, with its launch
count and time, so a stop in between never plans it again over itself
and a resume waits out the start grace before starting it again.  The
grace runs from when the launch returned, and a launch that failed (its
reply may be lost after the runner started) is left to the polls rather
than closing the round.

A copy is recorded with the queue's end in one save, and checked on
resume (`copied_whole`: state and every collected attempt's directory),
so a damaged copy is fetched again.

`follow_queue` polls every 30 s (`queue_state`: summary.json written, or
the runner's flock held; a lock it cannot test is an error, not a live
runner), resumes a queue whose runner died (3 times), and rsyncs a
remote one back to `rounds/<n>/<host>/`.

When a host cannot be polled 10 times running, or its queue copied back
in 3 tries, `QueueLost` leaves the round open and the runner exits 1, to
be resumed when the host answers; the round is not judged on what is
missing.

A host that fails before its queue starts (the transfer, a worktree)
charges each of its commits one infra run.  One whose queue runs but
cannot launch VMs charges every run, so with more runs a commit than
`--infra-retries` its commits are `unclear` after that one round.

## Outcomes

`judge_attempt` decides them, on the `--judge` subtests, default
`--only`'s; a bare number stands for each of its lettered subtests, and
a span, 60-70, for each subtest in it, as ONLY takes them (`matches`); a
span holding a subtest that skips still makes the run a `skip` when none
failed, so name the subtest that matters with `--judge`; only the job's
own suite's results count (`suite_blocks`), and `--suite sanity.sh` is
taken as `sanity`, the name results carry.

A run's outcome is one of: `fail` (one has status FAIL
in this attempt's results, however the run then ended: copied whole, and
from an attempt that ran, not a launch that failed; or the guest crashed
or hung past the job limit while one had started and had no status: a
row with none, or, since results.yml gets a row only when a subtest
ends, the subtest that the queue names as the attempt's `interrupted`
([queue-runner.md](queue-runner.md)), which `judge_attempt` works out with
the same `run_end.look` when a host's older ltvm left it out; a crash in
a subtest that does not decide, started later or added by SANITY_ONLY, or
after it ended, in cleanup, is infrastructure), `pass` (every one has a
result and passed,
`--iterations` times each, and the suite wrote its status), `skip` (one
skipped, or the suite skipped itself), `missing` (the run ended and one
has no result: not at that commit; also a `setup-fail` whose setup
passed with no row for any, as ONLY naming nothing leaves), and `infra`
(create or deploy failed, the run died or was lost with no failure
written, its results were not copied whole (the attempt's `collected`,
which `finish_attempt` now records), a status line cut short, fewer
iterations than asked, no suite status, auster's setup failed (a `fail`
with `--setup-fail-is-bad` only when no judged subtest has a row and the
setup step failed or never wrote one, as a mount failure before logging
leaves), the suite failed with no subtest failed (it stopped part way),
the generated `--script` suite found its script missing, the build
failed on the host, or the host failed before its queue ran).

A run is one trial whatever `--iterations`: the iterations share a boot.

A failed build is the commit's (`build-failed`, skipped like `git bisect
skip`) only when this build's part of its log (read from the offset
before it) shows a configure error, a compiler error at a file and line,
or an undefined symbol, and nothing of the host's (a full disk, out of
memory, an I/O error, permission denied); anything else, make giving up
on its own included, is the host's and is retried (`build_failure`).

## Verdicts

`verdict` gives `bad` on any failure, `good` after `needed` passing
runs, `build-failed`/`skip`/`missing` untestable, `unclear` after more
than `--infra-retries` infra runs (or `Policy.max_runs` runs without a
verdict), else `pending`.  A failure is taken as proof, so the test must
not fail on good commits: the first round runs the good and bad
endpoints as often as any good verdict needs, and stops (`ends_problem`,
exit 3) as soon as the good one fails, the bad one passes, or either
cannot be tested, whatever the other has shown yet. `--no-check-ends`
skips that.  The result (`result`): `found` (exit 0), `ambiguous` (exit
4: untestable commits between the last good and the first bad, listed
with why), `inconsistent` (exit 4: a commit judged good above the first
bad one, with `--fail-rate` only after it was run to `final_needed`
passes too, so not one regression, or a failure rarer than
`--fail-rate`, or with `--fail-rate 1` a commit that both passed and
failed; no confidence is claimed, and none is printed while such a
conflict stands), `stopped` (exit 3).

## Flaky failures

`--fail-rate P` (the chance one run fails on a bad commit) and
`--confidence C` (0.95) set `needed` to `flake_stats.runs_for(P, C)` and
the runs per commit to match; `--repeats N` alone sets both to N.  Per
commit confidence is not enough: a search judges many commits, and with
P = 0.5 one search in five over 120 commits went wrong in simulation
(`test_bisect_search.py`). Given one regression and a test that never
fails on a good commit, the answer is wrong only when the last good
commit is itself bad.

Which commit ends as the last good one depends on the outcomes, so the
bound is taken over every commit that could (K, all but the bad
endpoint): before the search ends `confirm` runs that commit, and any
judged good above the first bad one, until K (1 - P)^n <= 1 - C
(`final_needed`, computed in logs by `passes_for` so a tiny 1 - C does
not round away).  The first n runs of any one bad commit all pass with
chance (1 - P)^n however the search came to run it, so this holds over
the whole search.  A bound over the commits judged good, which the first
version used, does not: the review found a case that went wrong 7.7% of
the time at C = 0.95.  For 120 commits at P = 0.5 the last good commit
needs 12 passes; the simulation went wrong 0 times in 200 (10 stops on a
bad endpoint that passed all its runs).

A confirmation whose runs keep telling nothing (more lost, skipped or
missing runs on that commit than `--infra-retries`) stops the search
(`confirm_stuck`) rather than claiming the boundary.

With `--repeats` alone the report gives the failure rate p with K (1 -
p)^n = 1 - C (`rate_bound`), unless runs of a commit could share a VM
(no `--fresh-vm`): then they are not independent and no bound is
printed. `ONLY_REPEAT` or `ONLY_MINUTES` in `--env` is refused, so the
judge knows how many iterations to expect. `flake_stats.py` is the flake
farm's (PR #131), copied unchanged.

## Hosts

`--host HOST[,KEY=VAL...]`, default `local`.  HOST is `[user@]host[:port]`
as for `create --host`, or `NAME:ssh=USER@HOST` to name it
(`bisect_hosts.parse_host`, which reads a queue's `--host` too, and
`remote_host.ssh_to`, which every ssh to a host goes through, as the
user behind a `sudo ltvm`).  A remote host needs `dir=` (absolute), and
takes `ltvm=` (a checkout with bisect: the queue there runs it; default
the `ltvm` on PATH), `port=`, `vms=` (its queue's `--max-vms`,
default `--max-vms`), `clusters=` (both caps: `make_queue` writes the
default `resource_target`, and the queue starts as many as its host has
room for), `builds=`, `prefix=` (VM names, default `ltvmb`), `repo=`
(default `DIR/lustre.git`, made bare) and `seed=URL` (its branches
fetched before the first transfer, with `--no-tags`: an unrelated tag
there could clash, and the version tags come from here).  Commits get
there as a git bundle (`Git._bundle`, made in a scratch bare repository
in the bisect dir that borrows the checkout's objects through
alternates, since a bundle needs refs and the user's refs are not
touched), less what the host's refs already reach; `git push` is not
used.  The bundle also carries the tags LUSTRE-VERSION-GEN describes
each commit by (`git describe --match "[0-9]*"`), so a build there gets
the version it gets here rather than a fallback (the first real run
built 2.17.61 there against 2.17.61_139_gb70f27e here).  git and rsync
are needed on every host, and flock on a remote one (`check_tools`, at
the start; here ltvm tests the lock itself, since macOS has no flock
command), and git, rsync and ssh here when a host is remote
(`check_controller`).  ssh,
rsync and git failures, timeouts included, are `HostError`s, so they
take the retry paths.

## State

The state is `bisect.json` (in the bisect dir, `--dir`, default
`./ltvm-suite/bisect-<time>`; `version` 2, and a bisect started under
other judging rules is refused rather than resumed): the commits, the
hosts, every build (`builds[sha]`: host, ok, kind, seconds, log, tree,
round), every run's judged record (`runs`: commit, round, host, job,
outcome, why, dest), the rounds (runs per commit, hosts, queues with
their start and end, build seconds) and the worktrees.  Tallies are
recomputed from builds and runs (`Bisect.tallies`), so `resume` neither
rebuilds nor reruns a decided commit: a round not yet judged is taken up
where it stopped (builds recorded in it are kept, a queue started is
followed), and judging a round replaces whatever records that round had,
so a stop in the middle of judging counts nothing twice.  `resume` takes
the runner lock before it reads the state. `stop` SIGTERMs the runner
only, and exits 1 if it still runs a minute later; the round's queues
finish and destroy their VMs, and `--queues` stops them too (exit 1
naming any it could not reach).  The endpoints: `--good` must be on the
first-parent line of `--bad` (`commit_range` checks the oldest commit's
first parent), and the search runs on that line.  `--arch` is refused,
and a `--shape` whose target is not `--target` too.  At the end the
worktrees are removed (`--keep-worktrees` keeps them) and `report.json`
written: result, confidence, per commit verdict, tally, build and runs
(with each run's results directory), and per round its wall time,
longest build and longest queue.  With no room for the report or the
state the worktrees stay, the command fails, and `resume` writes them.
