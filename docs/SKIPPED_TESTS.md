# TODO: Skipped tests

Use [Lustre file subtest headers](LTSH_HEADERS.md) to check placement
from a source tree with `ltvm suite needs`.

Subtests that an ltvm review skips and that we want to run, by what they
need. The list comes from one review of 2.17.90 (`suite queue --review`,
rocky9, ldiskfs, 2026-12-22), which skipped 127 of about 4,300 subtests.
The suites that a review leaves out are listed at the end. Move an entry
to Done once a review runs it.

What a subtest needs belongs in the `requires:` part of its `.ltsh` header,
where the framework and ltvm both read it. Until a subtest has a header,
`suite_shape.SUBTEST_NEEDS` holds the need.

## Waiting for a machine shape or a build

| Needs | Subtests | To do |
|---|---|---|
| 64K pages | sanity-sec 53, sanity-quota 88 (more than 4K) | Needs an aarch64 guest |
| Client pages larger than the server's | sanity 119s | Needs a cluster of two architectures |

## Waiting for a Lustre fix

sanity 398k and 398l need targets small enough to fill (`disk<=320M`; each
OST then has 224 MB free). There they run, and fail every time with LU-17068
("file is not 0 bytes in size", "file is not 1M in size"): a parallel
O_DIRECT write that gets ENOSPC on one OST still extends the file with what
the other OSTs wrote. Add `disk<=320M` for both to
`suite_shape.SUBTEST_NEEDS` when it is fixed.

conf-sanity 153b fails on the `o2ib` shape: its MGS NIDs are all on tcp and
the client has only o2ib, so the mount fails ("has no available nets",
rc = -22). It passes on tcp. A skip for a NETTYPE other than tcp is parked
in lustre-release-private-bugs, branch `conf-sanity-153b-needs-tcp`; until
Lustre has it, leave it out with `--except-subtests conf-sanity=153b`.

conf-sanity 73c and 73e run the `o2ib` shape's 1536 MiB server out of memory.
73c adds 36 LNet networks, and 73e had added about as many at its panic. The
memory each o2ib network takes has not been measured, nor have these run on
a larger server or on a tcp cluster of the same shape. Leave them out of an
o2ib queue, or their job loses the subtests after them.

## SLOW only

28 subtests run only with SLOW=yes: conf-sanity 45, 69, 106, 111, 114;
replay-dual 21b; replay-ost-single 5; replay-vbr 7a to 7i; sanity 27m, 60i,
64b, 71, 135, 136, 230d, 300o, 842; sanity-quota 61; sanity-sec 26; sanityn
33a. On ZFS also sanity 51b, sanity-quota 9 and 12a. A review leaves them
out on purpose. `--slow` on `suite run` or `suite queue` runs them, and the
queue names them when it plans without it. sanityn 33a needs two clients as
well (`sanityn@cluster`).

The list is not kept in ltvm: it is read from EXCEPT_SLOW in the suite
scripts and from `slow: true` in the `.ltsh` headers (`suite_slow.py`).

## Always excluded

Each one needs a look: fix it, or remove it. lustre-rsync-test 2b;
pjdfstest chown_00, utimensat_08; replay-dual 14b; replay-single 36, 59;
sanity 42a, 42b, 42c, 119i, 216, 407, 817, 906; sanity-ec 41d, 53a;
sanity-flr 6a, 6b, 44c, 201; sanity-lnet 253, 254, 410; sanity-pcc 33, 102. On ZFS also
conf-sanity 802a (LU-18652).

## Not ours to run

These skip for a good reason on this configuration.

- kfi networks: sanity-lnet 251, 311, 312.
- An older server or kernel: sanity 31l, 119n, 119o, 180a; sanity-lfsck 15c,
  38; sanity-lnet 202, 208, 255, 280; sanity-quota 97f.
- A newer kernel, with large folios: sanity 849, 858, 859.
- A CPU with GFNI: sanity-ec 0.
- Other limits of the test itself: sanity 118e, 123ae, 150ic; sanity-pfl 4;
  sanityn 100a; sanity-sec 75a.

## Done

- ZFS only: conf-sanity 108a, 108d, 141, 166; sanity 104c, 119l, 154k,
  312, 805a; sanity-lfsck 2i, 34a. They run on a VM with ZFS targets
  (`zfs=1`) when the Lustre build has ZFS (`ltvm build lustre --zfs`).
  Without it, the queue names them when it plans.
- Machine shapes: sanity-hsm 19a, 19b (6 OSTs); sanity 27N (separate MGS);
  sanity 411c (2560 MiB: a quarter of the dirty limit has to make 16 write
  RPCs); sanity 411a, 411b (cgroup v1 and 5G disks: a boot argument, not
  something missing from the image); mds-survey 2 (one MDT); conf-sanity
  18 (5G disks), 200f (2 NUMA nodes).
- In the image, once it is rebuilt: `cvs` (sanity 99), `iptables`
  (sanity-lnet 239), and the loop module with 8 devices, loaded at boot
  (sanity 54c, which skipped on every VM, not only on forks). An image from
  before 2026-12-23 still skips the three.
- InfiniBand: sanity-lnet 180, 313, 314, 315, on a server and a client with
  o2ib over shmrdma (`rdma=1`). Where the host cannot do shmrdma, the queue
  names them when it plans.
- Shared key or any GSS: sanity-sec 1, 28, 29, 30, 30b, 32, 33, 67, 70,
  79, 100 to 106, 200, 201. They run on an MDS, an OSS and a client with
  `SHARED_KEY=true` (`ssk`, `suite_shape.SSK_SPEC`). No special build is
  needed: Lustre's configure turns GSS and SSK on when it finds their
  libraries, which the build containers have. The queue names them when
  it plans if the staged build has no `lgss_sk`.

## Suites a review leaves out

None of these is being added to reviews, but each runs by its name alone:
`suite queue racer parallel-scale`. The machine and the settings a suite
needs are in `suite_shape.SUITE_SHAPE` and `SUITE_ENV`. The results are
from 2.17.90, rocky9, in December 2026.

These pass, apart from the subtests named:

| Suite | Machine | Minutes | Subtests that fail or skip |
|---|---|---|---|
| racer | single VM | 11 | |
| performance-sanity | single VM | 23 | |
| sanity-benchmark | single VM | 7 | iozone is SLOW only, and passes (4 minutes) |
| sanity-ltsh | single VM | 3 | 1g, 1h, 1i, 1j and 8b test skipping |
| mds-survey | single VM, 2 for one MDT | 3 | |
| obdfilter-survey | single VM; a client and a server for 3a | 3 | 2a, 2b: Lustre removed netdisk |
| lfsck-performance | single VM, SLOW | 16 | 6 crashed the MDS once in two runs, LU-15297 |
| scrub-performance | single VM, SLOW | 2 | Needs FLAKEY=false: it formats a dm-flakey device it has removed |
| dom-performance | single VM; 5G disks for compbench | 45 | IOR, below |
| large-lun | single VM | 4 | 2 reports a false skip on ldiskfs, below |
| sanity-lsnapshot | ZFS targets | 4 | 4 fails with an MGS of its own (LU-17209) and skips without |
| sanity-selinux | a server and a client with SELinux | 5 | 4 needs another SELinux policy |
| parallel-scale | cluster | 67 | parallel_grouplock is excluded, LU-9429 |
| parallel-scale-nfsv3, -nfsv4 | cluster | 7 each | compilebench, connectathon (v3), racer_on_nfs are excluded |
| recovery-mds-scale | cluster, 2 MDS pairs, 3 clients | 30 | |
| recovery-oss-scale | cluster, 2 OSS pairs, 3 clients | 30 | |
| recovery-double-scale | cluster, 2 MDS pairs, an OSS pair, 5 clients | 49 | With fewer than 5 clients it ends in a skip, before its ninth step |

In the recovery suites every failover pair went over and back. They ran
with 928 to 1024 MB a node, not the default 1536 MB.

These have failures. "Not explained" means that nobody has found the cause:

- recovery-random-scale failed in both of its runs. In the first, a round
  took 200 s and the failover period was 180 s; it is now 300 s. In the
  second, the `tar` load on the client that had been powered off stopped
  after the client came back. By the script, it could not make its
  directory. Why is not explained: its log was lost with the VM. A copy
  converted to .ltsh passed once with 300 s. Autotest
  failed this test in 50 of 60 runs in the 30 days before, also with
  "returned 1" (EX-11211); whether for the same reason is not known.
- parallel-scale-cifs (35 minutes) needs an image with Samba. Every target's
  package list has it since 2026-12-23, so the next release will. On Rocky 8,
  Rocky 10 and Ubuntu 26.04 server images built that day, dbench, fsx and
  iozone pass, and compilebench passes on the two Rocky ones. Ubuntu skips
  compilebench: the image has it, but the suite's shell there does not get
  `cbench_DIR`. dbench needs the test change on the private-bugs branch
  `cifs-dbench-pid-text`; without it the test waits for "dbench PID", and
  rundbench has printed "dbench pid" since LU-15495. iozone needs 3 GB nodes,
  which the suite's shape now asks for: with 1.5 or 2 GB its fsync mostly
  failed with "Remote I/O error", the client's name for the server's "no
  memory". Which allocation fails is not known. No write or fsync call on the
  Samba node returned ENOMEM.
- sanity-hsm 40, which a review does run, failed once in one run on a
  cluster with a remote client: `rm` of the copytool's archive directory
  said "Directory not empty". Not explained, and not run again. The other
  170 subtests that ran passed, and so did sanity-pcc (110).
- dne_sanity runs two copies of sanity at once, on one file system. It has
  not been seen to finish. With 1792 and 3072 MB it ran out of memory in
  51f; with 6144 MB both copies passed 51f. That run was stopped by hand
  after 72 minutes, at 833: 1236 passes, 79 failures and 605 skips, over
  both copies.

The dne_sanity failures, by what the log shows:

- The two copies collide. 0e and 65o make a directory the other copy has
  made. 101g, 123d, 232a, 232b, 240, 401ga, 401gb and 820 cannot unmount
  /mnt/lustre, which is in use. With 3072 MB, 27Ce, 27D and 27G could not
  make a pool that existed, and 27M found the pool of 27Ia.
- The test takes its directory to be at the root of the file system, and
  here it is in dir1 or dir2: 162a, 226c, 247f, 247g, 247h, 413g, 421h.
- Not explained: 17r, 27Cj, 27E, 27Ia, 27R, 27U, 30d, 33hh, 33i, 39r, 39v,
  49b, 49c, 56Ee, 56Eg, 56xC, 56xD, 63c, 64g, 105f, 119e, 119k, 119q, 119r,
  119x, 119y, 123i, 123k, 123l, 130i, 133f, 134a, 134b, 153, 154A, 154dc,
  154g, 154ga, 160f, 160g, 160h, 160n, 160p, 160s, 160x, 165b, 165e, 170b,
  204a, 204e, 205b, 238, 413d, 413f.

large-lun 2 has two bugs. It mounts each OST as ldiskfs with
OST_MOUNT_OPTS, `-o localrecov` by default, which ldiskfs refuses. The
test does not notice, and llverfs fills the server's root disk. `SUITE_ENV`
gives it an option ldiskfs takes, and it then does its work on the OSTs. It
still ends in "No OST with enough space is available", since only the ZFS
path clears its `skipped`. The private-bugs branch
`large-lun-2-fills-root` fixes both; with it 2 passes without the setting.

These cannot pass without a change to Lustre's tests:

- replay-single-lmv (7 subtests) is not in `lustre/tests/Makefile.am`, so no
  build installs it.
- sgpdd-survey (2) skips: `_check_progs_installed` in test-framework.sh
  uses a program's path as the name of a variable. With that fixed it
  passes, on SCSI disks (`tcm_loop` makes them in a VM) with
  `SGPDD_YES=yes`.
- dom-performance IOR skips on an MDT below 20 GB, and above that IOR 4
  refuses its options: `-z` with a transfer as large as the block.

The other scripts in `lustre/tests` (acceptance-small, ha, lockorder, oos,
oos2, ost_oos, rpc, run-llog, the `run_*`, `setup_*` and llmount scripts)
have no subtests: they are helpers.
