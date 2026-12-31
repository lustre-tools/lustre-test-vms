# The suite queue: machine sizes and shapes

Read this before changing `suite_shape.py`, the default size of a
queue's VMs, or `--shape`, `--default-shape`, `--mem` and `--vcpus`.
Which subtests need which shape is in
[queue-planning.md](queue-planning.md).

## vCPUs

Every VM, single or cluster node, gets 4 vCPUs unless `--vcpus` or a
shape's `vcpus=` says otherwise.  Fewer CPUs hide races, so 4 is the
default even though most suites run as fast on fewer; a lower count is
allowed but loses that coverage.

## Memory

Single VMs default to 1792 MiB on ldiskfs and 2048 MiB on ZFS
(`SINGLE_MEM_ZFS`), and cluster nodes to 1536 MiB.  These are for
guests that dump from the host and reserve no crash kernel; on a host
with `[crash] kdump = on` every default and memory floor is 512 MiB
more (`KDUMP_MEM`).  The sizes were 2048, 2560 and 2048 while every
guest reserved 512 MiB for kdump, and on Sookie (2026-12-20, sanity 0a
to 103a without 51f, recovery-small, replay-single on a cluster) the
new ones give the same results as the old: ldiskfs sanity passed 516
at 1792 MiB in two runs and at 2048, with at least 329 MiB available
against 578; ZFS sanity passed 502 at 2048 and at 2560, with 298 MiB
against 640; recovery-small passed 130 on both backends (264 MiB left
at 1536 on ldiskfs, 349 at 2048 on ZFS); and replay-single's nodes at
1536 MiB kept 812 MiB.  ldiskfs at 1536 MiB failed a read-ahead
subtest in each of two sanity runs (101c, then 101h, which never fail
in CI), with as little as 110 MiB available.  ZFS at 2048 MiB has the
memory the old 2560 MiB VM had under kdump, which ran the ZFS review
set with no OOM kills or memory failures, where 2048 MiB under kdump
had four OOM kills and three crashes (`lustre_design_docs`
plans/ltvm-test-time, `data/sookie-zfs2560-1215`).  `--mem` sets a
single VM's memory and a shape's `mem=` sets its memory.  Admission
and the summary's GB-hours use each VM's actual size.

## Shapes

Each job carries a `shape`, a name the queue's config resolves to every
setting (`config.shapes`, kept in queue.json so `--resume` makes the
same machines), and the shape's `kind`, single or cluster.  `single` is
the `--vcpus`/`--mem`/`--mdt-disks` VM; `cluster` is the October
burndown layout, `mgs+mds:<c>-mds1:2 oss:<c>-oss1:4 client:<c>-c1
client:<c>-c2` at 4 vCPU (`--vcpus`), 1536 MB (512 more with `[crash]
kdump = on`) and 3G disks a node.

`--shape NAME=SPEC` defines or redefines one (`cluster:clients=3,mds=2`,
`cluster:mgs=separate|disk|oss`, `cluster:failover=mds+oss`,
`cluster:mds=2,mdt_placement=consecutive`, `cluster:ost_fs=zfs`,
`cluster:servers=combined,clients=1`, `single:mgs=1,mdts=4`,
`single:fs2=1`, `single:disk=3G`, `single:numa=2`, `single:cgroup1=1`
(the memory controller on cgroup v1), `cluster:ipv6=1`, `cluster:ssk=1`,
`cluster:krb5=1` (`cluster krb5` after the deploy; sanity-krb5 gets it
by default), `cluster:target=ubuntu2404,server_target=rocky9` (one
Lustre tree on two distros), and `nics=2`, `slow=1`, `rdma=1`,
`selinux=1` and `target=rocky8` on either); `SUITE@NAME` puts a suite on
it, `--default-shape` the suites given none.  A single VM's `disk` is
its disk size, in place of the queue's `--disk-size`.

### Settings

A single VM's `mgs=1` is one more MDT-slot disk that the job names as
`MGSDEV` with `MDSCOUNT` one lower (`single_env`): deploy writes no
MGSDEV, so the environment's value stands.

`fs2=1` is one more MDT-slot disk and two more OST-slot disks, named as
`fs2mds_DEV`, `fs2ost_DEV` and `fs3ost_DEV` with `MDSCOUNT` and
`OSTCOUNT` set back: conf-sanity's second file system then sits on block
devices, which its ldiskfs tests 21e, 24a, 24b, 33a, 36, 43b and 77 need
(with loop images beside a block-device MDT they skip).

`nics=N` is LNet interfaces: above 1, every node gets N `--nic
tcp:net=tcp0` NICs, all on tcp0, and eth0 carries only ssh
(setup-lnet-config.sh takes LNet off eth0 once a node has an extra NIC,
so one extra NIC alone still gives LNet one interface).

`slow=1` runs the shape's jobs with `SLOW=yes` (auster `-s`), for
subtests a suite leaves out without it, and `suite queue --slow` sets it
on every shape. Without it the queue plans those subtests at no time and
names them (`suite_slow.py`, from EXCEPT_SLOW and `slow: true` in an
`.ltsh` header), and its summary lists those it left out; it and `fs2`
key their own timings.

`ipv6=1` (clusters only) puts the NIDs on IPv6: every node gets the
`nics=N` tcp NICs, at least one (eth0 has no IPv6 address), and `cluster
deploy` runs with `--ip-family ipv6` (`suite_shape.deploy_args`), which
writes `FORCE_LARGE_NID=true` and the MGS's IPv6 NID into local.sh
([docs/IPV6.md](../IPV6.md)).

`selinux=1` boots a cluster's clients with `--node-variant
<client>=selinux` and leaves its servers on the base image, as
Autotest's review-dne-selinux-ssk clients are enforcing and its servers
have SELinux disabled; on a single VM it is `--variant selinux`.

`ssk=1` (cluster only) puts `SHARED_KEY=true` ahead of the job's own
environment (`suite_shape.env`).  The subtests that need shared keys or
any GSS (`ssk` in `suite_shape.SUBTEST_NEEDS`, or `requires: security:
[ssk]` or `gss` in an `.ltsh` header) get `cluster:clients=1,ssk=1` by
themselves (`SSK_SPEC`), machines no other subtest uses.  Every Lustre
build has GSS and SSK unless its container lacks the libraries;
`ssk_shape_problem` looks for `lgss_sk` in the staging, and without it
the plan names the subtests that will skip.

### Targets, kernels and variants per node

`target=NAME` makes the shape's machines on that target instead of the
queue's `--target`, and then leaves out the queue's `--kernel`, which
names a kernel of the queue's target.  `variant=NAME` boots one of that
target's image variants (`mofed-24`, the OFA stack).  The server nodes
take `server_target`, `server_kernel` and `server_variant`, and `mds_`,
`oss_` and `mgs_` with the same words set them for the nodes of one role
(`suite_shape.own_build`, passed as `--node-target`, `--node-kernel` and
`--node-variant`): `server_variant=selinux` is enforcing servers,
`mds_kernel=5.14-rhel9.8,oss_target=rocky8` a mixed server side, and
`variant=mofed-24,server_variant=base` OFA clients alone.  A role with
its own target takes no `server_kernel` or `server_variant`.  `mds_` and
`oss_` need hosts apart, `mgs_` needs `mgs=separate`.  A cluster of
mixed builds is never a fork.

`run_from=mds1` (`mdsN`, `ossN`, or `mgs` of its own) runs the suites on
that server, Autotest's `facet=`: the node gets the client role too,
which makes it the cluster's first client and mounts one more client
there.  ssk, krb5, an interop queue and a failover partner for that node
are refused.

`ipv6`, `selinux`, `ssk` and `target` key their own timings.

### Presets

`suite_shape.PRESETS` names shapes a suite may use without `--shape`,
added to `config.shapes` only when a suite or `--default-shape` names
them, and a `--shape` of the same name replaces one.  `ipv6` is
Autotest's review-dne-ipv6 layout (`cluster:mds=2,mdts=2,osts=8,ipv6=1`:
2 MDS hosts with 2 MDTs each, an OSS with 8 OSTs, 2 clients), so `ltvm
suite queue sanity@ipv6 sanity-lnet@ipv6` runs that group.
`dne-selinux-ssk` is
`cluster:mds=2,mdts=2,osts=8,selinux=1,ssk=1,target=rocky8`, Autotest's
review-dne-selinux-ssk-part-1 and -part-2 layout.

Before it makes anything, a queue checks that each variant its shapes
name, and each server's own target and kernel, is declared and has an
image (`check_variants`), naming the `ltvm build image` to run.

`o2ib` is `cluster:servers=combined,clients=1,rdma=1`, so `sanity@o2ib`
runs a suite with LNet on o2ib; `check_rdma` refuses it before making
anything where the host has no shmrdma.  sanity's NVMe PI subtests go to
`pi-rdma`, a single VM, where Lustre's own traffic is on 0@lo.

### `servers=combined`

`servers=combined` puts the MDS and OSS roles on one host,
`mgs+mds+oss:<c>-srv:<mdts>:<osts>` (or `mds+oss` beside
`mgs=separate`): with `clients=1` that is two VMs, a server node holding
every target and a client, for the subtests that need only the client
apart from the servers (nodemap, SSK, client and server fail_locs kept
apart), and with `clients=2` three.  It takes one MDS and one OSS and no
failover; the targets keep their counts, so MDSCOUNT and OSTCOUNT are
the same as on the 4-node cluster.  It keys its own timings
(`cluster:clients=1,servers=combined`).  SOFT failover (ltvm's) stops
and starts one target on the shared host and leaves the others up; HARD
failover powers the host off, so subtests that use it stay on separate
hosts.

## Timings per shape

Timings are per shape: the queue's single VM's under the fstype, as
always, any other's under `<fstype>@<tag>` (`suite_shape.tag`: the kind
and the layout settings that differ from the queue's single VM or the
default cluster, `ldiskfs@cluster`, `ldiskfs@single:mdts=4`).  Siblings
a job excluded (recorded as 0 s skips), and auster's setup and cleanup
when they pass, are left out of the store and the counts.
A cluster shape estimates from its own, then CI's (which come from
clusters), then the single VM's.  `ltvm suite timings --shape cluster`
shows them.

## Suites with a shape or settings of their own

A suite that needs more OSTs than its shape has runs on a copy of the
shape with them (`suite_shape.SUITE_OSTS`, `queue_plan.fit_shapes`):
sanity-ec, which skips most subtests below 8, goes from `single` to
`single-osts8` and from `cluster` to `cluster-osts8` (a cluster's OSTs
spread over its OSS hosts).  The copy is added to the queue's shapes
and keys its own timings (`single:osts=8`).  `sanity-ec:OSTCOUNT=7`
still runs fewer, as Autotest's full groups do.

A suite that skips itself on the default single VM names its own shape
in `suite_shape.SUITE_SHAPE` and the settings it needs in `SUITE_ENV`,
so `suite queue recovery-mds-scale` is enough: parallel-scale and its
NFS and CIFS variants get a cluster, lfsck-performance and
scrub-performance SLOW, sanity-selinux the selinux image, and the
recovery-*-scale suites three clients (recovery-double-scale five),
failover pairs, HARD failures and 30 minutes instead of 24 hours.
`SUITE@SHAPE`, `--default-shape`, a split file's
entry and an interop queue each win over the shape, and
`SUITE:VAR=VAL` (`recovery-mds-scale:DURATION=86400`) over a setting;
`queue_plan.own_shape` adds the shape to the queue's.  Where the
target has no selinux image, sanity-selinux runs and skips on the
default shape, with a note, so a review does not stop for it.
`suite run` uses neither table: it takes the machine it is given.
