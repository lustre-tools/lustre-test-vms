# Bisecting a regression, or a failing order

`ltvm bisect commits` finds the first commit a test fails on, testing
several commits a round (`--ways`, default 4), each built in a worktree
of its own beside the checkout and run on VMs that one `ltvm suite
queue` per host makes and destroys.  Use it rather than a `git bisect`
by hand: an 8 way split needs about 4 rounds over 3,000 commits, not 12.

```bash
ltvm bisect commits --lustre-tree ~/lustre-release --good GOOD --bad BAD \
    --suite sanity --only '64d 64e' --judge 64e --fail-rate 0.5 \
    --ways 6 --host local:vms=2 --dry-run     # the range and first round
ltvm bisect commits ... --script check.sh     # exit 0 pass, 125 cannot test
ltvm bisect status DIR [--json]               # verdicts so far, the report
ltvm bisect stop DIR; ltvm bisect resume DIR  # nothing decided is redone
```

- `--only` runs the subtests; `--judge` names those whose result
  counts (the rest set the stage).  A requested subtest that skipped or
  has no result is never a pass: each run is pass, fail, skip, missing
  or infra (the VM, deploy, run or copy failed: says nothing, retried
  `--infra-retries` times, then "unclear").  A guest crash or hang
  during a judged subtest is a failure.  Both take spans (`60-70`).  A
  span holding a subtest that skips makes the run a skip unless one
  failed: name the subtest that matters with `--judge`.
- A commit that does not compile is skipped like `git bisect skip`; a
  build that failed on the host (no kernel artifacts, podman) is
  infrastructure and retried.  Skipped commits next to the boundary
  make the answer a range (exit 4), and the report lists them.
- The first round also runs the good and bad commits: if the test fails
  on the good one or passes on the bad one, the bisect stops (exit 3)
  and says so.
- Flaky test: give `--fail-rate P` (how often one run fails on a bad
  commit; `ltvm suite flake`, in flaky.md, measures it there).  A commit is good after enough passes, and the last good
  commit gets more runs before the end, so the boundary holds with
  `--confidence` (0.95) over the whole search; the report gives the
  probability.  Each run then gets a fresh VM, since runs that share a
  boot are not independent.  `--repeats N` instead runs each commit N
  times.  `--iterations N` adds ONLY_REPEAT within a run: it makes one
  run likelier to show the failure, but a run still counts once, and
  passes only if all N iterations ran.
- A pass above the first failure ends as "inconsistent" (exit 4): not
  one regression, or rarer than `--fail-rate`.  With `--fail-rate` such
  a commit is run again first, as often as the last good one.  Exit 1
  with the round left open means a host stopped answering: `resume`
  when it is back.  A host that loses a whole round before any run
  finishes on a VM gets no more commits until a `resume`, while another
  host works.
- Other hosts: `--host USER@HOST:PORT,dir=DIR,ltvm=PATH,vms=N`, or
  `NAME:ssh=USER@HOST,port=N,dir=DIR,...` to name one.  `ltvm=` must be
  an ltvm with bisect (a checkout copied there will do; default the one
  on PATH), and commits travel as git bundles (`seed=URL` fetches the bulk
  from a public URL first).  `vms=` is the most at once; fewer run while
  the host lacks the room.  Name each host's VMs with `prefix=`.
- Everything is in the bisect dir (`--dir`): `bisect.json`, `bisect.log`,
  `builds/`, `rounds/<n>/<host>/` (each a suite queue's directory, with
  every run's logs and inputs.json) and `report.json`.

## A subtest that fails only after others

A subtest that fails in a long run and passes alone: `ltvm bisect
subtests` finds the earlier subtests it needs (delta debugging, a fresh
VM per case, judged on `--subtest` only) and prints the `ONLY` list to
rerun.  Same hosts, policy and resume/status/stop.

```bash
ltvm bisect subtests --lustre-tree <tree> [--commit REV] --suite sanity \
    --subtest 857 [--candidates '51a..56c']
```
