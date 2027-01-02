# Clusters

Read this before changing `vm_cluster.py`, `cluster_krb5.py`,
`cluster_lustre_state.py`, `cli/cluster.py`, or the cfg/local.sh a
cluster's nodes get (`local_sh.generate_local_sh`; [deploy.md](deploy.md)
has what it shares with a single VM's).  Failover pairs and the power
service are in [failover.md](failover.md), the parser traps of `cluster
exec` in [cli.md](cli.md), and IPv6 NIDs in [docs/IPV6.md](../IPV6.md).

## Node specs

A node spec is `roles:vm[:disks[:osts]]`.  The disk count is the
node's MDTs or OSTs; a node with both the mds and oss roles takes that
many of each, or with a fourth field that many OSTs
(`mgs+mds+oss:co3-srv:2:4`: 2 MDTs, then 4 OSTs, which local.sh names
after the MDTs).  An MGS alone on its node, or beside an OSS, has the MGT
on a disk of its own; beside an MDS, MDT0 holds it, unless `cluster create
--mgt-disk` adds a disk for it after that host's MDTs (`mgt_disk` in the
cluster record, `ClusterNode.own_mgt`), which is Autotest's
combinedmdsmgs=false.

### Mixed targets

A cluster may mix targets (`--node-target VM=TARGET`, and
`--node-kernel VM=KERNEL` for one of that node's own target's kernels,
`--node-variant VM=VARIANT` for one of its variants, checked against
the node's target before any node is made: `_node_variants`).
Its nodes share one cluster block naming Lustre's directory (LUSTRE,
RLUSTRE, RPWD), which the framework also uses on the other nodes, and
Debian-family targets install under /usr/lib/lustre while the rest use
/usr/lib64/lustre.  So when a cluster mixes them, `cluster deploy`
links each node's directory under the other name
(`_link_lustre_libdirs`), refusing to replace a real directory there;
each node is still deployed with its own family's paths.

## The commands

```bash
sudo ltvm cluster create co2 mgs+mds:co2-mds:1 oss:co2-oss:3
sudo ltvm cluster create co3 mgs+mds+oss:co3-srv:2:4 client:co3-c1
ltvm cluster deploy co2 --mount
ltvm cluster exec co2 oss 'lctl dl'    # runs on EVERY oss node
ltvm cluster exec co2 co2-oss 'lctl dl'   # or one node by name
ltvm cluster ssh co2 mds               # interactive; one node
ltvm cluster status co2
ltvm cluster list
sudo ltvm cluster destroy co2
```

`ltvm list`, `cluster list` and `cluster status` get a node's state from
`node_state`, and nowhere else.  In the JSON of the cluster commands
`state` is "up", "down", "missing", "corrupt" or "unknown" (its host does
not answer), and "up" means that it has a QEMU.  `paused` says why a guest
that is up does not run, "off" or QEMU's run state, as in `ltvm list`; the
text shows that instead.

`cluster exec <role>` fans out across every node holding the role and
exits non-zero if any node did; `cluster ssh <role>` opens a session on
the first, since it execs a single interactive ssh.  `cluster exec` and
`vm exec` run a command through `vm_commands.exec_on`: a VM that is down
gives 4 at once, output appears as it comes, and a connection lost in the
middle names the commands that show a crash.

A cluster ends with `cluster destroy`, with the destroy of its last
node, when a new one of the name replaces it, or in `ltvm doctor --fix`.
All of these call `vm_commands.forget_cluster`, the only code that
removes a `.cluster` file.  They do it under the lock that `cluster
create` records a cluster under (`_info_lock` of its name), and look
there again whether its VMs are gone (`forget_if_gone`), since there may
be a new cluster of the name.  Anything else this host keeps under a
cluster's name (now its memory snapshots and its power service's port)
goes there, or the next cluster of the name finds it
(`tests/test_forget_cluster.py`).

## Deploying to some of the nodes

`cluster deploy --server-only` and `--client-only` build for and deploy
to the MGS/MDS/OSS nodes, or the pure clients, alone
(`lustre_deploy._chosen`): the rest keep the Lustre they
have, so two trees share a cluster (2.15 servers, a master client).
Every node still gets local.sh, /etc/hosts and pdsh.  `--server-only`
used to mean only `llmount.sh --server-only` and required `--mount`,
while still building the tree for every node's target, the client's
included; with `--mount` it still mounts the servers only.
`cluster deploy --node VM` (repeatable) does the same for any nodes.
A deploy unloads Lustre on the nodes it touches, their clients first
([deploy.md](deploy.md)), so
unmount first (`cluster llumount`).  No deploy formats anything without
`--mount`; `cluster llmount --no-format` mounts what the disks hold
(`NOFORMAT` in the environment, since 2.15's llmount.sh takes no
options).

## The Lustre of the image: `--image-lustre`

`cluster deploy --image-lustre` (`image_lustre_versions`) builds and
installs nothing: the nodes run the Lustre their images carry.  It runs
`_IMAGE_LUSTRE_PROBE` on every node first (lustre.ko's version, the
server modules on a server, the test scripts, and no
`/var/lib/ltvm/deployed-files`, which any deploy leaves), then the same
`_configure_cluster` a tree deploy ends with.  An option that it could
only ignore is refused (`deploy_options.IMAGE_WHITEOUTS`).  `cluster create
--image-lustre [--mount]` calls it after the create.  The run record
reads the same deploy marker on each node for `lustre_from`.  `suite
queue --image-lustre` plans from the image's tests, copied out of the
image file with `debugfs rdump` into `<state>/image-scripts/<hash>/`
(`image_lustre_from_args`, `scripts_tree`).

## Backends per target kind

`--fstype`, of `cluster deploy` and `deploy-lustre`, is every target's;
`--mdt-fstype`, `--ost-fstype` and `--mgt-fstype` name another for those
targets (`--fstype ldiskfs --ost-fstype zfs`; `_backends`). They become the
framework's MDSFSTYPE, OSTFSTYPE and MGSFSTYPE in cfg/local.sh, are
kept in the record (`fstypes`) and by later deploys, and go when
one gives `--fstype` or `--zfs`.  `deploy-lustre` on a cluster's node
refuses the three.  ZFS is shipped when any target is on
it.  FSTYPE in a job's environment still wins, for all of them.  `wbcfs`
is Lustre's experimental in-memory OSD: it uses no disk, a target is
empty again after a restart, and MDT0 has to hold the MGT where they
share a host.  conf-sanity's setup fails on it: the framework gives
every wbcfs target one label, `wbcfs-target`, and waits for an import of
that name.  Give it `mdts=1`: a striped mkdir fails on two MDTs, so
sanity test_1 does.  The queue's shape settings are `mdt_fs`, `ost_fs`
and `mgt_fs`, and `suite_shape._fold_backends` spells each set one way
(`mdt_fs=zfs,ost_fs=zfs` is `zfs=1`), so it has one timing key.

## The shared directory

With at least two client nodes, every deploy, including
`--userspace-only`, exports `/export/shared` from the first client
(`local_node()`) to the other nodes' management addresses and mounts it
at `/mnt/shared` via `/etc/fstab`; on the client itself that path is a
symlink. The generated local.sh defaults `SHARED_DIRECTORY` to it only
after every node mounts it. sanity-pcc, sanity-hsm and recovery-*-scale
check for it, the last on the servers too, which they then power off: so
the share cannot be on a server.

## Module loading

The generated local.sh defaults `LOAD_MODULES_REMOTE` to true, so the
framework loads the modules on every node with its own options, and
unloads them and checks for leaks at cleanup.  The stock file has set it
false by the time the cluster block runs, so the block first goes back
to the value the environment gave (`ENV_SAVED`); `LOAD_MODULES_REMOTE=false`
in the environment still turns it off, except on an IPv6 cluster
(`FORCE_LARGE_NID=true`), where the block sets it true after the
default, as the stock file does for `FORCE_LARGE_NID`: a node that
loads its modules on mount configures LNet without `--large` and comes
up on IPv4.  Autotest leaves it false outside its IPv6 sessions, where
the servers load their modules on mount.

## Mounting

A servers-only mount (`cluster deploy --server-only --mount`, `cluster
llmount --server-only`) runs on the MGS node with the servers' own test
scripts, since the clients may hold another tree or none
(`_SERVER_ONLY_MOUNT`).  llmount.sh took `--server-only` in 2.15.56; an
older one, every 2.15.x release included, hands it to init_test_env,
which prints its usage and exits 0 with nothing mounted.  So when the
node's llmount.sh lacks the option, ltvm sources test-framework.sh and
runs `formatall; setupall server_only` itself, which setupall has long
supported.

The rest of a mount is the same for a single VM:
[deploy.md](deploy.md), "Mounting: one path", which also says what
`llmount` of a cluster's node does.

## MDT placement

With more than one MDS node, `generate_local_sh` writes the MDTs
round-robin across them (`vm_state.mdt_layout`), as Autotest does: its
review-dne sessions (2 MDS hosts, 4 MDTs) put mds1 and mds3 on the first
host and mds2 and mds4 on the second.  Each node's MDTs still use its
own disks from /dev/vdb in order; a node with fewer disks drops out of
the rotation when they run out.  Until 2026-12 ltvm filled each node in
turn, so MDT0 and MDT1 shared the first host and sanity 48f skipped
("needs different host for mdt1 mdt2").  `cluster deploy --mdt-placement
consecutive` gives that layout back; it is kept in the cluster record
(`mdt_placement`, absent for round-robin) like `--ost-count`, and
`cluster_failover.node_facets` reads the facets from the same block, so
a failover moves the right MDTs.  The queue's cluster shapes take
`mdt_placement=consecutive` (passed to deploy, and in the timing tag
only when set).

## Kerberos

`ltvm cluster krb5 <name>` sets up Kerberos for sanity-krb5
([ltvm_pkg/cluster_krb5.py](../../ltvm_pkg/cluster_krb5.py)): a KDC on the
first MDS node, each node's lustre_{mgs,mds,oss,root} and host keys in
its own /etc/krb5.keytab, password principals for the test users.  The
guest-side work is `krb5-node.sh` and `krb5-kdc.sh` beside it, piped to
`bash -s`.  Every node, the KDC included, may be rhel- or debian-family
(Ubuntu, Debian), and `family_problem` checks them all before anything
runs; suse is refused.  On Debian the KDC is `krb5-kdc` (kdc.conf in
/etc/krb5kdc, database in /var/lib/krb5kdc), and the images keep it and
kadmind disabled until `cluster krb5` enables the KDC.  An Ubuntu server
needs Lustre's `lsvcgss.service`, which `l_getauth` restarts lsvcgssd
through: configure installs systemd units only when `pkg-config systemd`
answers, and Debian moved systemd.pc into `systemd-dev`, which the
package maps add to the build containers.  VM-proven 2026-12-16 on
aarch64: sanity-krb5 from an ubuntu2404 client on a rocky9 server, and
on ubuntu2604-server with MGS, MDS, OSS and client on their own nodes
(22 pass; test_102 is a known flake).

## pdsh, and names inside a cluster

The framework runs every remote command through pdsh.  The rocky10
and mainline images take it from the epel-10 branch (their 10.1 base
pins an EPEL branch without it), and `cluster deploy` installs it on a
node whose older image lacks it (`_ensure_pdsh`).

`cluster create`, and every `cluster deploy`, write a `# --- ltvm
cluster <name>` block naming every member into each member's
`/etc/hosts`.  pdsh, ssh and the `*_HOST` lines of the cluster's
local.sh all use names, and the guests' first nameserver is the host's
bridge address, which only ltvm's own dnsmasq is sure to answer at once:
a dnsmasq that forwards a bare name upstream (Patch Watcher's run
containers did, without `domain-needed`) makes each lookup wait out the
resolver's 5 s timeout, and its AAAA query for a name it holds only an A
record for does the same.  With the block, A lookups and `getaddrinfo`
never reach DNS; a lookup for IPv6 only (`getent hosts`) still does.
