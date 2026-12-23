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

## Waiting for something in the image

| Needs | Subtests |
|---|---|
| `cvs` | sanity 99 |
| `iptables` | sanity-lnet 239 |
| A free loop device on a fork | sanity 54c |

## Waiting for a Lustre fix

sanity 398k and 398l need targets small enough to fill (`disk<=320M`; each
OST then has 224 MB free). There they run, and fail every time with LU-17068
("file is not 0 bytes in size", "file is not 1M in size"): a parallel
O_DIRECT write that gets ENOSPC on one OST still extends the file with what
the other OSTs wrote. Add `disk<=320M` for both to
`suite_shape.SUBTEST_NEEDS` when it is fixed.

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
| large-lun | single VM | 4 | 2 always ends in a skip on ldiskfs, after its work |
| sanity-lsnapshot | ZFS targets | 4 | 4 fails with an MGS of its own (LU-17209) and skips without |
| sanity-selinux | a server and a client with SELinux | 5 | 4 needs another SELinux policy |
| parallel-scale | cluster | 67 | parallel_grouplock is excluded, LU-9429 |
| parallel-scale-nfsv3, -nfsv4 | cluster | 7 each | compilebench, connectathon (v3), racer_on_nfs are excluded |
| recovery-mds-scale | cluster, 2 MDS pairs, 3 clients | 8 of the default 30 | |

These start, but have not been seen to finish:

- recovery-oss-scale, recovery-random-scale and recovery-double-scale have
  the same setup as recovery-mds-scale, and have not been run.
- parallel-scale-cifs needs an image with Samba. It mounts the clients
  over SMB and runs compilebench, which took over 13 minutes on a busy
  host when it was stopped. dbench, fsx and iozone have not been run.
- dne_sanity runs two copies of sanity at once. In 1792 MB it ran out of
  memory in 51f; it now gets 3072 MB, and has not been run with that.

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
