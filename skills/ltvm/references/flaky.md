# A subtest that fails now and then: ltvm suite flake

**For a subtest that fails now and then, use `ltvm suite flake`**
rather than looping `ONLY=` by hand.  Reach for it whenever the job is
"reproduce this intermittent failure", "how often does 56x fail", or
"get me a node right after it fails": it runs the subtest in batches
(auster `ONLY_REPEAT`, no remount between iterations) on `--workers`
machines until the stop rule is met, and the machine that fails is
caught before cleanup: its auster logs with the debug logs dumped at
the failure, `lctl dk`, dmesg and any crash dump from every node are
saved, its nodes are paused with QMP stop, and `--dump` writes each
node's memory to a vmcore that `lustre-crash`/drgn open.  A VM that
dies or loses ssh is counted as infrastructure trouble, not as a
reproduction, and remade:

```bash
ltvm suite flake sanity 56x --lustre-tree ~/lustre-release --workers 4 \
    --prefix co3f --dump                       # until the first failure
ltvm suite flake sanityn 77k --shape cluster:servers=combined,clients=2 \
    --lustre-tree ... --failures 3 --time 120  # 3 failures or 2 hours
ltvm suite flake sanity 56x --on co1-single    # a VM already deployed
ltvm suite flake sanity 56x ... --failures 0 --iterations 100  # 100 runs,
                                   # whatever fails: a pass rate
ltvm suite flake --status DIR      # counts, rate interval, workers
ltvm suite flake --thaw DIR        # unpause the frozen nodes, then ssh
ltvm suite flake --release DIR     # destroy them when done
```

The runner stays in the foreground: start it in the background and
read `--status DIR` (`--json` for the numbers).  It runs where its VMs
run; on a busy host, run it on the spillover host instead.  A subtest
that only skips on the shape stops the farm.  `--prep SCRIPT` runs a
script on every node first (a fail_loc hook, a test of your own).
docs/FLAKE_FARM.md has the details.
