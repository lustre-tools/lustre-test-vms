# Two Lustre trees: interop queues and upgrade chains

Read this before changing `suite queue --server-tree`
(`interop_from_args`, `suite_shape.tree_nodes`) or `ltvm suite upgrade`
(`suite_upgrade.py`, `upgrade-files.sh`).

## Interop: `--server-tree DIR`

Servers run DIR's Lustre and clients `--lustre-tree`'s, whose test
scripts drive every suite, as in Autotest's interop testing: the suite
lists, `merge_ltsh` listing, estimates and dial key all read the client
tree, as they read the queue's one tree otherwise.  `interop_from_args`
keeps the pair in `cfg["interop"]` (server tree, `--server-target`,
`--server-kernel`, both trees' versions from
`lustre_version.tree_version`, which writes nothing, and a `label` of
their releases, `s2.17.60-c2.15.8`).

Every job runs on a cluster: the default shape is the `interop` preset
(`servers=combined,clients=1`, one server holding the 2 MDTs and 4 OSTs,
and a client), a split's `single` list goes to it, and a job left on a
single shape is refused. An explicit `--max-vms` caps clusters unless
`--max-clusters` is supplied. `cluster_default` puts the label in every
cluster shape as `interop`, a setting no SPEC may give, which keys the
timings
(`ldiskfs@cluster:clients=1,servers=combined,interop=s2.17.60-c2.15.8`),
so the store's same-version durations stay clean.

A machine is made with `--node-target`/`--node-kernel` for its server
nodes (`suite_shape.server_nodes`; failover partners follow their
primary) and deployed twice (`Ops.deploy_argvs`): `cluster deploy
--server-only` from the server tree with `--zfs`, which records the
backend in the cluster, then `--client-only` from the client tree, which
takes it from there. Each tree is built once for all the clusters, by
the deploy build turn. The plan and summary name both sides, and
summary.json's `interop` records both trees, targets and versions.
Mounting stays with the run's llmountcleanup and auster, from the
client.

### A tree per role

`--server-tree mds=DIR`, `oss=DIR` and `mgs=DIR` give one role's nodes a
tree of their own (Autotest's mdsversion and ossversion), and
`--server-target` and `--server-kernel` take the same `ROLE=`.  A role
left out runs the plain `--server-tree`, or `--lustre-tree` without one.
The default shape is then `cluster`, the label names every role
(`mds2.17.60-oss2.16.1-c2.15.8`), and each tree is one `cluster deploy
--node ...`, the clients' last (`suite_shape.tree_nodes`).  A shape whose
servers share a host is refused, and `mgs=` wants `mgs=separate`: an MGS
beside the MDT runs the MDS's.

## Upgrade and downgrade chains

`ltvm suite upgrade CHAIN --old TREE --new TREE`
([ltvm_pkg/suite_upgrade.py](../../ltvm_pkg/suite_upgrade.py)) makes one
cluster, then for each step moves some nodes to one of the two builds,
mounts the file system the disks already hold, tests it and unmounts it.
Cluster creation shares a boot across compatible nodes by default. Pass
`--no-fork` to boot each node independently.

```bash
ltvm suite upgrade clean --old ~/lustre-2.15 --old-target rocky8 --new ~/lustre-release
ltvm suite upgrade rolling --old ~/lustre-2.15 --old-target rocky8 \
    --new ~/lustre-release --new-target rocky9 --new-kernel 5.14-rhel9.8 \
    --suite 'sanity=0a 1 17a' --zfs
ltvm suite upgrade all=old,servers=new,clients=new --old ... --new ...
```

`clean` and `rolling` are Autotest's chains, their steps under its names
(`clean-upgrade-init`, `rolling-upgrade-oss`).  A rolling upgrade goes
OSS, MDS, client1, client2, and the downgrade in the opposite order,
client2 first, which is the order Autotest's sessions were submitted in.
Any other chain is `NODES=old|new,...` (`parse_chain`).  A build is a
tree, a target and a kernel.  A node whose target or kernel changes
gets a new root disk (`vm reimage`), and its `/etc/hostid` back, without
which a ZFS server's pools do not import; on the same ones the deploy
replaces the Lustre in place.  Both trees are built before the first VM
is made.

- Each step's nodes are deployed to with `cluster deploy --node`.  The
  file system is down while they move: a step tests that the versions
  work together on the same disks, not that clients ride through the
  move.  Autotest also provisions its nodes between steps.
- After the first step the mounts are `cluster llmount --no-format`, and
  suites run with `suite run --no-reformat`.  A suite that formats
  (conf-sanity) destroys what the chain carries.
- `upgrade-files.sh` stands in for Autotest's `file_creation` (1000
  small files) and `file_creation_validation` (one md5 over them), which
  are not in the Lustre tree.  In every step each client checks every
  set of files written so far, then writes one: the small files, one
  file of each layout, attributes, links and, with several MDTs, a
  striped directory.  The records, with each file's md5 and layout, are
  kept on the host in `files/`.  The layout is `trusted.lov` less the
  bytes that hold a generation or a stripe offset, which 2.15 and 2.17
  clients return differently for the same file.
- Suites are driven from client1, so from `rolling-upgrade-client1` on
  they are the new tree's tests.
- `/sys/fs/lustre/version` is read on every node after each mount, and a
  node not on its build's version ends the chain.
- A move or a mount that fails ends the chain; later steps are "not
  run", with the failed step as the reason.  A file check or suite that
  fails fails its step alone.  `upgrade.json` holds each step's result
  and is rewritten as the chain goes.
- There is no writeconf, as in Autotest's upgrade steps: a reimaged VM
  keeps its addresses, so the servers' NIDs do not change.

It is not a kind of `suite queue` job because the queue reorders jobs and
remakes machines that break, which would lose the disks.  It takes the
queue's cluster shapes (`--shape`) and its `Ops`; a shape with a setting
the steps would lose (SSK, Kerberos, IPv6, a target of its own; the list
kept is `CARRIED`) is refused.  Timings go to the chain's own
directory: mixed versions must not teach the queue's planner.
