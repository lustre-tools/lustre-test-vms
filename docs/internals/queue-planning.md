# The suite queue: planning jobs

Read this before changing `suite_plan.py`, `queue_plan.py`,
`suite_needs.py`, `suite_mdts.py`, `suite_nested.py`, `suite_slow.py`,
`suite_inspect.py`, `suite_timings.py`, `ltsh_*.py`, or the data in
`ltvm_pkg/suite-data/`. Shapes are in
[queue-shapes.md](queue-shapes.md), the dial and mandatory subtests in
[queue-dial.md](queue-dial.md), `.ltsh` headers in
[docs/LTSH_HEADERS.md](../LTSH_HEADERS.md), and what a review still
skips in [docs/SKIPPED_TESTS.md](../SKIPPED_TESTS.md).

## Subtests and cuts

The planner lists a suite's subtests from its run_test lines merged
with `<suite>.d/*.ltsh` the way ltsh.sh merges them (`merge_ltsh`,
`sort_key`). It cuts contiguous jobs without splitting a bare number
from its lettered subtests (ONLY=56 runs every 56*). With neither
`--target-minutes` nor `--chunk-minutes`, `cut_for_resources` compares
cuts up to the default 40-minute chunk length and chooses the earliest
projected finish.
It tries cutting singles and clusters independently. For equal
projected finishes, it reduces splittable jobs that would occupy
more than two thirds of the queue and then prefers fewer jobs.
`--target-minutes M` takes the first cut projected to finish within M,
starting with the coarsest. If none meets M, it takes the fastest.
Use `--chunk-minutes` separately to fix a nominal chunk length.
The projection uses the shared resource estimates, measured bring-up
overhead, and reuse of machines and mounts.

## Estimates and selections

The requested shape's local median comes first. For unseen subtests
the planner uses the bundled CI mean times a local/CI ratio, then
single-VM timings if available, then 10 s. `--no-ci` skips CI.
The timing store omits skips. `ltvm_pkg/suite-data/ci-timings.json`
is a snapshot that ships with ltvm; ltvm never asks a CI service at
run time.  `suite-data/cluster-subsets.json` is the subtests file for
`--subtests-key split` (each suite's `single` and `cluster` lists and
its extra `shapes`, and a top-level `_shapes` with the spec of each
shape those name, such as `"c2": "cluster:servers=combined,clients=1"`),
used when `--subtests-key` is given without `--subtests-file`.  A suite whose
subtests cannot be listed runs whole unless the caller supplies their
names.  The planner needs those names to apply subtest needs.  `--subtests`,
`--except-subtests` and `--subtests-file` (`{suite: [...]}`, or with
`--subtests-key` `{suite: {key: [...]}}`) select per suite, and so do
a spec's `ONLY=`, `EXCEPT=`, `START_AT=` and `STOP_AT=`
(`sanity:START_AT=27a,STOP_AT=60`); every selection given applies.  A
group number (`56`) names its subtests.  A file's unknown names are
dropped, the command line's refused.  A job runs with `--only` (and
`--except` for a lettered sibling of a bare-number subtest it left
out, since ONLY=185 runs 185a too); for a suite run whole, the
selection goes to auster as options, since auster clears those
variables from the environment.

## What a job costs beside its subtests

Jobs default to 40 minutes (`--chunk-minutes`).  Each job pays setup
and teardown outside its subtests, which the plan carries as the job's
`setup` and adds to its `est`: `MOUNT_JOB_SECONDS` (46 s) for the first
job of each suite, environment and shape, which formats and mounts, and
`KEPT_MOUNT_JOB_SECONDS` (7 s) for its later jobs, which run on the
mount the one before left (every job mounts where the shape does not
keep mounts).  Measured on Sookie, December 2026: 22 to 24 s for a VM's
first job, 46 s for one that formats after another suite, 6 to 7 s on a
kept mount.  The planner cannot tell which job a VM runs first, so a
suite split across more VMs than one pays more mounts than it counts.
A remainder requeued after a failure runs on a remade machine, so it
gets `MOUNT_JOB_SECONDS`.  Longer jobs pay setup less often, at the
price of coarser packing at the end of a queue, which longest-first
dealing mostly absorbs.

## MDTs and OSTs

A single VM has 2 MDTs and 4 OSTs unless `--mdt-disks` and
`--ost-disks` say otherwise.  Autotest runs nearly every review suite
in its DNE groups, with 4 MDTs on 2 MDS hosts and 8 OSTs, and a single
VM with 1 MDT and 2 OSTs skipped about 300 subtests per backend that
those groups run.  Running sanity, 2 MDTs and 4 OSTs used about 70 MB
more guest memory on average than 1 and 2 (65 MB ldiskfs, 80 MB ZFS)
and each subtest took about 13% longer; 4 MDTs and 8 OSTs on every VM
would cost about 200 MB (ldiskfs) and 240 MB (ZFS) and 30% longer
(`lustre_design_docs` plans/ltvm-test-time,
`research/right-sizing-audit.md`).

## Subtests that need more MDTs, and `.ltsh` headers

Subtests that need 3 or 4 MDTs run on a 4-MDT copy of the job's single
shape, and nothing else does, since a 4-MDT VM holds more memory for its
whole life.  Which ones those are comes from the tree's own scripts
(`ltvm_pkg/suite_mdts.py`), not from a table that goes stale: a guard in
the subtest's function that skips on MDSCOUNT (`[ $MDSCOUNT -lt 4 ] &&
skip`, `(( MDSCOUNT >= 3 )) || skip`), or `requires: mdtcount: N` in an
`.ltsh` header, the subtest's own over its file's.

The message is not read: sanity 310a and 310b say "needs >= 4 MDTs" but
check for 2.  A count over 4 (sanity-ltsh 8b's 1000) is a subtest meant
to skip and stays put, and an entry in SUBTEST_NEEDS wins over a shell
guard (recovery-small 145 needs mds2 and mds3 on separate hosts, so it
goes to `MDS2`).

An `.ltsh` header wins over SUBTEST_NEEDS for each field it states
(`ltvm_pkg/suite_needs.py`): mdtcount, ostcount, mdsnodes, ossnodes,
clientcount, remote_client, remote_mds, remote_ost, remote_nodes,
failover, ipv6, memory, nics, devices, mgs and the target sizes under
`requires:` all place the subtest.  A header whose `fstype` (or
`mds1_fstype`, `ost1_fstype`) allows only ZFS puts the subtest of an
ldiskfs queue on a copy of its shape with `zfs=1`, and so does `zfs` in
SUBTEST_NEEDS.

`nettype: [o2ib]`, or `rdma` in SUBTEST_NEEDS, puts one on a copy with
`rdma=1`: `--shmrdma` machines, whose deploy writes NETTYPE=o2ib to
local.sh, where the host can make them (`queue_plan.rdma_shape_problem`;
the queue names the subtests where it cannot).

A ZFS machine is deployed with `--zfs` and is never a fork. It takes a
Lustre build that has ZFS already (`queue_plan.zfs_shape_problem`),
since a deploy would otherwise rebuild the tree in the middle of the
queue.  Without one, and for a ZFS queue's ldiskfs-only subtests,
nothing is placed: the framework reports the skip, and the queue names
the ZFS-only ones when it plans.

A header's `duration` is the estimate for a subtest that has neither a
local time nor one from CI. `docs/SKIPPED_TESTS.md` lists what a review
still skips.

The `mdt4` preset is the same VM, so `replay-single@mdt4` runs a whole
suite there and shares its timings; with `--subtests-key split`,
cluster-subsets.json redefines `mdt4` with a separate MGT
(`single:mgs=1,mdts=4`).  With `--image-lustre` the scripts are the
image's.

The 4-MDT VM keeps the single VM's memory: at 1792 MiB on ldiskfs
(rocky9, 2026-12-20) replay-single's 16 subtests that need it all passed
with at least 690 MiB available, where the 2-MDT VM kept 705 MiB through
47 of the suite's other DNE subtests.

## Subtest needs: `SUBTEST_NEEDS`

The few subtests that need more than the queue's single VM or its 4-MDT
copy, or less, are in `suite_shape.SUBTEST_NEEDS`: per suite and
subtest, either bounds (`mem>=MIB`, `mdts>=N`, `osts>=N`, `disk>=SIZE`,
or `<=` of any: sanity 300m and 300ui want one MDT) or a cluster SPEC.  `remote` is a combined
server and one client (sanity 27T, 78, 100: a client apart from the
servers; with `disk>=5G` for sanity 300k, whose client fail_loc must not
reach the MDS), and `MDS2` two MDS hosts (sanity 24H, 48f: MDT1 on
another host).

A cluster need takes the vCPUs, MDTs and OSTs per host, NICs, target and
disk size it does not name from the single VM; memory stays the cluster
default.

After subtest selection the planner copies the job's single shape with
the need applied (`fit_need`), reusing a shape of the same settings when
the queue has one, so `osts>=8` lands on sanity-ec's `single-osts8` and
`remote` on the subtests file's `c2`.  A suite's subtests moved to one
shape run there together in their order, cut at the job length like any
run, and the rest of the suite runs as if they had been left out.

Those jobs are placed, so a skip there is reported in the summary.  A
subtest whose shape already meets its need stays where it is, except
that a memory floor at or above the shape's memory still gets a job of
its own on that shape.  For example, a queue at the default memory,
ldiskfs or ZFS, runs sanity 51f and 398c in one `single-mem2560` job,
and a queue at `--mem 2560` in one `single` job.

A cluster takes only the memory and disk floors, on every node: 51f ran
a 1536 MiB client out of memory. The floors were 3072 MiB under kdump's
reserve; at 2560 on a fresh VM 51f and 398c passed with at least 721 MiB
available on ldiskfs and 496 on ZFS, and sanityn 16k with 1169 and 1092.

A placed job holding a subtest with a memory floor is marked `fresh`
(`mark_fresh`) and runs only on a VM that has run no other job (`ran` in
its machine record): a VM that has run one leaves it to a new VM
(`pending_for`), and a new VM takes it first.  At 3072 MiB less kdump's
512 MiB reserve, as it was then, on ZFS sanity 51f ran out of memory
after 470 other subtests on one VM, and on a later run after a passing
sanity job whose mount the floor job reused; on a fresh VM it passed.

sanity 857 has no floor although its LBUG, LU-21428, is more likely with
less memory (on ZFS, with kdump's 512 MiB reserved, 2 of 5 runs at 2560
MiB, none of 5 at 3072, 2 of 2 at 2048): the crash depends on what the
lu_site cache holds, and on a fresh 3072 MiB VM it crashed in all 12
runs after 51f and in none of 9 without it, on both backends.

A single-VM sanity-compr job gets 3072 MiB (`SUITE_MEM`) when a suite it
invokes was not cut out of it (Suites inside a subtest, below).

## Suites inside a subtest

sanity-compr's subtests sanity and sanityn, and sanity-dom's, each run
that whole suite with settings of their own.  The queue cuts the inner
suite into jobs (`sanity-compr.sanity.3of21`) and leaves the outer
suite's other subtests in jobs of the outer suite.  A job of an inner
suite runs the outer subtest through auster, with
`SANITY_COMPR_ONLY=sanity` to select it and `SANITY_ONLY=...` for the
job's share, so the outer script still sets the layout and environment.
A plain `--only sanity` would also reach sanity-compr's inner suite as
`ONLY=sanity`, which then runs nothing and passes.

- `find` reads the subtest list from the outer script (sanity-dom's
  `testlist`), and accepts only the statements it understands.  A
  subtest with any other statement around the inner run stays whole,
  and the plan prints a note with the reason.  dne_sanity stays whole:
  it runs copies of sanity at the same time, which is its test.  So does
  a list that depends on the server's version when the servers run
  another Lustre.  sanity-compr's fsx passes a fixed `ONLY`, so it is an
  ordinary subtest.
- Trees since LU-21643 start the inner suite with `run_nested_suite`,
  which keeps its rows out of results.yml, in
  `SUITE.TEST.INNER.yml` beside it.  `suite_run.read_results` puts them
  back after the outer subtest's row, so read a results.yml with it
  rather than with `parse_results`.
- Needs, headers, PI and memory floors are the inner suite's.  Its
  `split` entry in a subtests file places its subtests.
- `--subtests sanity-compr=sanity` and `--except-subtests` select the
  outer subtest.  `sanity-compr:SANITY_ONLY=0a 1` narrows the inner
  suite, and replaces sanity-dom's list as it does in the script.
  `--subtests sanity=...` applies to the plain suite alone.
- Reports, summary.json and the timing store name the inner suite
  `sanity-compr/sanity`.  Estimates start from the plain suite's times
  and use its own once it has them.  A retry goes on from the inner
  subtest.
- The outer subtest gets one result over all its jobs (`outer_results`;
  `nested` in summary.json, and one count in the outer suite's row).  It
  fails if anything inside failed or did not run, whatever the script
  returned: sanity-compr's sanityn always returns 0.

## A patch's run: `--review`

`--review` adds the suites Autotest's review testing runs on a patch for
the backend (`suite_plan.review_suites`, the `review` lists in
full-suites.json): on ldiskfs the full groups' suites plus
sanity-selinux, less sanity-lsnapshot and the performance and scale
suites (performance-sanity, sanity-benchmark, parallel-scale and its NFS
variants, obdfilter-survey).  Those suites are in the optional
review-dne-part-9 group, which runs on about 12% of review builds.  Use
it to test one patch as Autotest does; `--full` is the batch run.

## A full run: `--full`

`--full` adds every suite Autotest's full groups ran to the suites given
(`queue_plan.with_full`), the ZFS groups' (`full-zfs-part-N`) with
`--zfs` and the ldiskfs groups' (`full-part-N`) without; a suite already
given plainly, or with a shape, is not added twice, while one given only
with its own environment (`sanity-sec:SHARED_KEY=true`) still gets its
plain run. The list is `ltvm_pkg/suite-data/full-suites.json`
(`suite_plan.full_suites`), seeded offline from a session export like
the CI timings: ltvm does not ask CI at run time.  It reaches suites
nobody names, such as sanity-lsnapshot (which `--review --zfs` adds
too).  That suite is ZFS only (it skips itself on ldiskfs, counted as
done), runs on the default single VM, and skips its test 4 there and on
any cluster with the MGS on the MDT, as Autotest does.  Test 4 needs a
separate MGT (`single:mgs=1`), where it fails today (LU-17209).

## `--subtests-key split`

`--subtests-key split` reads the cluster subsets file (`{suite: {single,
cluster, unsure, whole_suite_on_cluster, shapes}}`, keys may carry the
suite's environment, `sanity-sec:SHARED_KEY=true`) and, after reading
each list against the suite's subtests (a group number stands for its
lettered subtests, so overlaps are between subtests, not spellings),
makes a spec per shape: `Selection(only=single)` on `single`,
`Selection(only=list)` for each `shapes: {NAME: [...]}` list on that
queue shape (defined by the file's `_shapes` or by `--shape`, which wins
for the same name), and `Selection(exclude=single + those lists)` on
`cluster`.  The last is the complement of the others by construction, so
no subtest is dropped or run twice.  A `shapes` list wins over the other
lists and a name may be in only one of them; a name in the single list
and the cluster or unsure list counts as cluster; subtests in no list go
to the cluster with a note (`unclassified`).  `whole_suite_on_cluster`,
or an empty single list, runs the rest whole on the cluster, without
`--only` unless a `shapes` list takes some out.  A suite script that
only runs another (parallel-scale-nfsv3.sh runs parallel-scale-nfs.sh)
lists that one's subtests, so when the `shapes` lists take all of them
there is no rest job; a suite whose subtests cannot be listed keeps its
rest, run whole with the placed ones excepted.

### Placed subtests that skip

A subtest the file put on a shape that skips there usually means the
shape is too small for it (a second client it lacks, MDS and OSS on one
host), and a skip is not a failure.  So with `--subtests-key split` the
queue counts such a skip as an error (`--placed-skips-fail`, default on
for split runs; `--no-placed-skips-fail` turns it off): the summary
lists them (`placed_skips` in summary.json, `SKIP@<shape>` lines) and
the queue exits non-zero.  Only the `shapes` lists count, not `single`
or the cluster's rest, and skips by the run's own exclusions
("skipping excluded test", ALWAYS_EXCEPT, SLOW) do not.  A placed job
whose suite skips itself before any subtest counts too.  The sibling
`--except` still applies per job, so `75` on a
single VM excludes the cluster's `75a`.  A suite given `@NAME`, or with
no entry, runs on its shape whole.
