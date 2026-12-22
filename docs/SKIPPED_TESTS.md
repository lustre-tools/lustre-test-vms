# TODO: Skipped tests

Subtests that an ltvm review skips and that we want to run, by what they
need. The list comes from one review of 2.17.90 (`suite queue --review`,
rocky9, ldiskfs, 2026-12-22), which skipped 127 of about 4,300 subtests.
Whole suites that a review leaves out are not covered. Take an entry out
once a review runs it.

What a subtest needs belongs in the `requires:` part of its `.ltsh` header,
where the framework and ltvm both read it. Until a subtest has a header,
`suite_shape.SUBTEST_NEEDS` holds the need.

## Waiting for a machine shape or a build

| Needs | Subtests | To do |
|---|---|---|
| InfiniBand (`nettype: o2ib`) | sanity-lnet 180, 313, 314, 315 | Place them on a shmrdma shape |
| Shared key (`security: ssk`) | sanity-sec 28, 29, 30, 30b, 32, 33, 70, 79, 100 to 106, 200, 201 | Build Lustre with GSS, and run them on a cluster shape with `ssk=1` |
| GSS (`security: gss`) | sanity-sec 1, 67 | Build Lustre with GSS |
| 6 OSTs | sanity-hsm 19a, 19b | Add `osts>=6` |
| Separate MGS | sanity 27N | Use a shape with `mgs=1` |
| One MDS | mds-survey 2 | Use a shape with one MDT |
| 2 NUMA nodes | conf-sanity 200f | Create the VM with `--numa-nodes 2`; there is no shape setting for it |
| Larger targets | conf-sanity 18 (MDT of 2 GB) | Add a disk size |
| Smaller or emptier OST | sanity 398k, 398l (at most 1.2 GB free) | Use a shape with small OSTs |
| More memory | sanity 411c (dirty limit too small) | Find how much it needs |
| 64K pages | sanity-sec 53, sanity-quota 88 (more than 4K) | Needs an aarch64 guest |
| Client pages larger than the server's | sanity 119s | Needs a cluster of two architectures |

## Waiting for something in the image

| Needs | Subtests |
|---|---|
| `cvs` | sanity 99 |
| `iptables` | sanity-lnet 239 |
| cgroup setup | sanity 411a, 411b |
| A free loop device on a fork | sanity 54c |

## SLOW only

26 subtests run only with SLOW=yes: conf-sanity 69, 106, 111, 114;
replay-dual 21b; replay-ost-single 5; replay-vbr 7a to 7i; sanity 27m, 60i,
64b, 71, 135, 136, 230d, 300o, 842; sanity-quota 61; sanity-sec 26.
To do: a separate SLOW run, not part of every review.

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
