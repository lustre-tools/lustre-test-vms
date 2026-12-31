# The machines a suite queue runs on: shapes

A job runs on a shape: `single` (the `--vcpus`, `--mem`, `--mdt-disks`
VM) or `cluster` (an MGS+MDS host with 2 MDTs, an OSS with 4 OSTs, two
clients, 1536 MB a node).  Every VM gets 4 vCPUs by default, because
fewer hide races; `--vcpus` or a shape's `vcpus=` changes it.  A single
VM gets 1792 MiB (2048 with `--zfs`), 2 MDTs and 4 OSTs unless `--mem`,
`--mdt-disks`, `--ost-disks` or a shape's settings change them.

## Subtests the queue places by itself

The subtests that need more (4 MDTs, 8 OSTs, 2.5 GiB, bigger disks, a
client on its own node, MDTs on two hosts) or one MDT run together in
jobs of their own on a shape that has it (`suite_shape.SUBTEST_NEEDS`).
ZFS-only subtests of an ldiskfs queue get a VM with ZFS targets when the
Lustre build has ZFS (`ltvm build lustre --zfs`); without it the queue
names them as it plans.  The subtests that need shared keys or GSS
(sanity-sec 28 to 33, 100 to 106 and others) get an MDS, an OSS and a
client with `SHARED_KEY=true`.  `docs/SKIPPED_TESTS.md` lists what a
review still skips and what each needs.

Which subtests need 3 or 4 MDTs the queue reads from the tree's scripts
(an MDSCOUNT guard in the subtest, or `requires: mdtcount` in an `.ltsh`
header), and only those go to a 4-MDT VM; replay-single's 112a to 112n,
117 and 136 do, and its other DNE subtests run on the 2-MDT VMs.

## A shape of your own

`--shape NAME=SPEC` defines more, and `SUITE@NAME` puts a suite on one:

```bash
ltvm suite queue sanity@c2 sanity-hsm@c3 --lustre-tree <tree> \
    --shape c2=cluster:servers=combined,clients=1 \
    --shape c3=cluster:clients=3 --dry-run
```

More examples of `NAME=SPEC`:

- `c2=cluster:servers=combined,clients=1`: a server node holding every
  target and one client. `c3=cluster:clients=3`: three clients.
- `mgt=single:mgs=1,mdts=4`: an MGT of its own, and 4 MDTs.
- `fs2=single:fs2=1`: conf-sanity's second file system on disks.
- `nis2=single:nics=2`: two LNet interfaces.
- `slow=single:slow=1`: `SLOW=yes`.
- `fo=cluster:failover=mds+oss`: failover partners.
- `dne=cluster:mds=2`: two MDS hosts with their MDTs round-robin
  (`mdt_placement=consecutive` on a cluster for the old layout).
- `cluster:ipv6=1`: NIDs on IPv6.

`selinux=1` boots the clients SELinux enforcing (a single VM whole),
`ssk=1` runs the jobs with `SHARED_KEY=true`, and `target=rocky8` makes
the shape's machines on that target.  A cluster can also have its MGT on
a disk of its own (`mgs=disk`), other backends for some targets
(`ost_fs=zfs`), another distro, kernel or image variant on its servers or
one role of them (`server_variant=selinux`, `oss_target=rocky8`), and run
the suites from a server (`run_from=mds1`).

## Shapes with a name already

These need no `--shape`.  `mdt4` is one VM with 4 MDTs, to run a
whole suite there (`replay-single@mdt4`); `--mdt-disks 4` does the
same for every single VM.  `o2ib` runs a suite with LNet on o2ib over
shmrdma, on one server and one client: `ltvm suite queue sanity@o2ib
sanity-lnet@o2ib ...`.  `ipv6` is Autotest's review-dne-ipv6
(2 MDS nodes with 4 MDTs, an OSS with 8 OSTs, 2 clients, LNet on IPv6
NIDs), so `ltvm suite queue sanity@ipv6 sanity-lnet@ipv6 --max-clusters
1 ...` runs that group.  `dne-selinux-ssk` is the layout of Autotest's
two SELinux review groups (rocky8, 2 MDS hosts with 4 MDTs, an OSS with
8 OSTs, 2 SELinux-enforcing clients, servers not, SSK on). Build its
client image once; the queue refuses to start without it:

```bash
ltvm build lustre rocky8 --lustre-tree <tree>
ltvm build image rocky8 --variant selinux --lustre-tree <tree>
ltvm suite queue sanity@dne-selinux-ssk \
    sanity-sec@dne-selinux-ssk recovery-small@dne-selinux-ssk \
    sanity-selinux@dne-selinux-ssk --lustre-tree <tree> --max-clusters 2
```

The image is labelled when it is built, so its VMs boot enforcing
straight away (one built on macOS relabels at first boot instead, which
takes minutes).  sanity-selinux test_4 skips there, as in Autotest: the
stock policy does not allow its role changes.

## Each suite split between VMs and clusters

With `--subtests-key split`, each suite in the subtests file (one comes
with ltvm; `--subtests-file FILE` names your own) runs its `single` list
on single VMs and everything else of it (`cluster`, `unsure`, and
subtests in no list, which it notes) on a cluster; an entry's `"shapes":
{"mgt": ["5f"]}` sends those to shape `mgt` instead (the file's `_shapes`
defines each such shape, so the bundled file needs no `--shape`; a
`--shape` of the same name wins).  A skip of one of those on its shape is
an error in the summary (`--no-placed-skips-fail` turns that off): a
shape too small for a subtest makes it skip, not fail.  A suite the file
does not name runs whole on `--default-shape`.

## Interop: servers on one Lustre version, clients on another

`--server-tree DIR` deploys DIR's Lustre to the servers
(`cluster deploy --server-only`) and `--lustre-tree`'s to the clients
(`--client-only`), whose test scripts run the suites, as in Autotest.
Every job runs on a cluster, by default `interop`, a server holding
every target and one client.  If only `--max-vms` is given, the interop
queue uses that cap for clusters.  The clients take `--target`/`--kernel`,
the servers `--server-target`/`--server-kernel`:

```bash
ltvm suite queue sanity sanityn --lustre-tree ~/lustre-2_15 \
    --target rocky8 --server-tree ~/lustre-release --server-target rocky9 \
    --max-vms 6 --chunk-minutes 20 --dry-run
```

`--server-tree mds=DIR`, `oss=DIR` and `mgs=DIR` (repeatable; the same
with `--server-target` and `--server-kernel`) give one role's nodes a
release of their own, on a cluster whose servers are separate hosts.

Its timings are kept apart from same-version runs, under the two
releases (`interop=s2.17.60-c2.15.8`), and summary.json's `interop`
names both trees and versions.
