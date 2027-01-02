# Clusters

```bash
ltvm cluster create co2 mgs+mds:co2-mds:1 oss:co2-oss:3 client:co2-client
ltvm cluster deploy co2 --build <tree> --mount
ltvm cluster exec co2 oss 'lctl dl'        # every node with the role
ltvm cluster exec co2 co2-client 'lfs df'  # one node by name
ltvm cluster status co2
ltvm cluster llumount co2                  # llmount to mount it again
ltvm cluster stop co2                      # start to bring it back
ltvm cluster destroy co2
```

`cluster exec <role>` fans out and exits non-zero if any node did.
`cluster ssh <role>` is interactive and lands on the first node.

`ltvm start`, `stop`, `claim`, `release`, `llmount` and `llumount` take a
cluster's name too. Do not give a cluster the name of a VM outside it:
those commands then mean the VM. `ltvm cluster set` is `ltvm vm set` for
every node of a stopped cluster.

Options can go anywhere after `cluster create <name>`, between the
target and the node specs included.

The cluster commands take the single-VM flags that carry over.
`cluster create --kernel <name>` boots every node on that kernel, and
`cluster deploy` then builds Lustre for it -- the way to run an interop
cluster on a kernel an older branch still supports:

```bash
ltvm cluster create co2 --kernel 5.14-rhel9.3 mgs+mds:co2-mds:1 oss:co2-oss:2
```

`--variant` works the same way. `--wait SECONDS`, on `cluster create` and
`cluster start`, waits for room on the host (host-room.md), and `cluster
destroy` accepts `--force`/`--yes` though it never prompts.

`cluster create` and `cluster destroy` need `sudo` in front on a host
that is not set up for unprivileged VMs (`ltvm doctor` says).

Every node's `/etc/hosts` names every member of its cluster, written by
`cluster create` and again by each `cluster deploy`, so the nodes find
each other without the host's DNS. A cluster created by an older ltvm
gets it at its next `cluster deploy`.

With two or more clients, `cluster deploy` mounts the first client's NFS
share at `/mnt/shared` on every node and defaults `SHARED_DIRECTORY` to
it. Lustre's sanity-pcc and sanity-hsm suites need this shared path.

A cluster record whose VMs are all gone, because they were destroyed one
by one, is removed with the last of them, and `cluster create` replaces
one it finds.

## Is it healthy? Recovery state

`cluster status` and `cluster list` show a node whose power is cut as
`off` and one QEMU has paused by the reason (`io-error`: a full disk).
In `--json` both are `"state": "up"`, with the reason under `paused`.

`cluster status` also shows the Lustre targets of each server, with
their recovery state.  For each client, it lists the imports that are
not FULL or IDLE.  `--json` gives the same data under `lustre`.  To wait
until the cluster is ready, add `--wait-recovery SECS`: every target
mounted once and out of recovery, every client and MDT import FULL or
IDLE.  The command then exits 1 if it is not ready after SECS, and
prints what blocked it at each change.  A node that does not answer in
10 seconds shows as unreachable.

## Which MDT is on which host

With more than one MDS node, `cluster deploy` places the MDTs
round-robin across them, as Autotest does: with `mgs+mds:co4-mds1:2
mds:co4-mds2:2`, mds1 and mds3 (MDT0, MDT2) are on co4-mds1 and mds2
and mds4 on co4-mds2.  So MDT0 and MDT1 are on different hosts, which
DNE tests such as sanity 48f need.  `cluster status` shows each node's
facets.  `cluster deploy --mdt-placement consecutive` gives the old
layout, each node's MDTs in a run (mds1 and mds2 on the first), and
later deploys keep it until `--mdt-placement round-robin`.

## The images' own Lustre, with no tree or build

`--image-lustre` runs the Lustre each node's image was built with (a
fetched image's packaged Lustre, `lustre_version` in the image's
`meta.json`), for a reference run or to check whether a failure happens
without your patch.  It installs nothing; it only makes the nodes one
cluster (hosts, pdsh, the helpers, the cluster block in cfg/local.sh).
It checks first that each node's image has the Lustre its roles need
and that no deploy has replaced it, and prints each node's version.
ldiskfs only: the published images have no ZFS.

```bash
ltvm cluster create co2 rocky9 mgs+mds:co2-mds:1 oss:co2-oss:2 \
    client:co2-c --image-lustre --mount        # one command, mounted
ltvm cluster deploy co2 --image-lustre --mount  # an existing cluster
ltvm suite run co2 sanity --wait
```

Afterwards `cluster deploy --build <tree> --client-only` puts a tree's
client on the image's servers.  A suite's summary says which Lustre it
ran ("Lustre 2.17.63_173_gbf782e1, the image's on every node"), and its
inputs.json records `lustre_from` (`image`, `deploy` or `mixed`) for
the run and for each node, beside each node's `lustre_version`.

## A node on its own target, kernel or variant

`--node-target VM=TARGET` (repeatable) boots one node on its own
target, so one cluster can mix targets.  That node boots its target's
default kernel and base variant (`--kernel` and `--variant` name things
in the cluster-wide target); `--node-kernel VM=KERNEL` gives it another
of its own target's kernels, and `--node-variant VM=VARIANT` one of its
variants (`--node-variant co9-c1=selinux` for an SELinux client).
`cluster deploy` builds Lustre once per distinct target and kernel.  In
a directory that is no Lustre tree, and with no `--build`, it deploys the
Lustre that `ltvm target fetch` brought for each node's kernel.
Targets that install Lustre in different places (Debian and Ubuntu under
/usr/lib, the rest under /usr/lib64) mix too: deploy links each node's
directory under the other name.

```bash
ltvm cluster create co7 rocky9 mgs+mds+oss:co7-srv:4 client:co7-c16k \
    --node-target co7-c16k=rocky10-16k
```

`--client-nvme 8G` adds a local drive to every node with the client
role. `--node-nvme co2-client=2G` adds a drive to one node. Repeat
either flag for more drives. `cluster status` shows each node's drives.

## Two Lustre trees on one cluster (interop)

`cluster deploy --server-only` builds for and deploys to the server
nodes alone, and `--client-only` to the pure clients alone; the other
nodes keep the Lustre they have, and every node still gets the
cluster's local.sh.  So older servers under a master client is two
deploys, with each tree built only for its own nodes' target:

```bash
ltvm cluster create co8 rocky8 mgs+mds:co8-mds:2 oss:co8-oss:4 client:co8-c1 \
    --node-target co8-c1=rocky9
ltvm cluster deploy co8 --build ~/worktrees/v2_15_8 --server-only
ltvm cluster deploy co8 --build $CO/1 --client-only --mount
```

`--server-only --mount` mounts the servers only, from the MGS node with
the servers' own scripts; a 2.15.x llmount.sh lacks `--server-only`,
and ltvm does what it does instead.  A node that is both a server and a
client counts as a server.  `--node VM` (repeatable) deploys to the nodes
you name.  To run whole suites on two versions, use a queue
(queue-shapes.md, "Interop").

## Page sizes larger than 4 KiB

`rocky10-16k` (aarch64, 6.12-rhel10.2) is rocky10 with
`CONFIG_ARM64_16K_PAGES`, for finding Lustre `PAGE_SIZE > 4096` bugs. It
runs at full speed under Apple Silicon HVF, whose CPUs have only the 4K
and 16K translation granules; `rocky9-64k` cannot boot there except under
`LTVM_FORCE_TCG=1` (emulated, very slow).  Neither has a published
release: `ltvm build all rocky10-16k --lustre-tree <tree>`. Start with a
16K client against 4K servers (`cluster create co7` above); move the
servers to 16K once that passes.  Distro userspace needs nothing special:
EL aarch64 binaries are built with 64K segment alignment.

## SLES clients

`opensuse156` (x86_64, client only) is a SLES 15 kernel on an openSUSE
Leap 15.6 userspace: `6.4-sles15sp7` (the default, Lustre's SLES client
primary kernel) and `6.4-sles15sp6`, built from SUSE's release tags.
Both are published (`ltvm target fetch opensuse156`).  It has no
server, so put it in a cluster with rocky servers; `--node-kernel`
picks SP6:

```bash
ltvm cluster create co8 rocky9 mgs+mds+oss:co8-srv:4 client:co8-sles \
    --node-target co8-sles=opensuse156 --node-kernel co8-sles=6.4-sles15sp6
```

`opensuse160` (x86_64, client only) is SLES 16's kernel,
`6.12-sles16.0`, on a Leap 16.0 userspace.

## Shared keys (SSK) and Kerberos

Security suites need a cluster, not one VM: on a single node every
connection is over `0@lo`, which Lustre never gives a security flavor
(LU-13343), so sanity-krb5 and sanity-sec's SSK runs (`SHARED_KEY=true`)
cannot pass there.  SSK needs nothing more.  sanity-krb5 needs a KDC and
keytabs, which one command sets up after `cluster deploy` (KDC on the
first MDS, realm LTVM.TEST; rerunning keeps the keys, recreating the
cluster loses them).  The lgss_keyring request-key rule comes with the
deployed Lustre, not from this command.  Nodes may be Rocky (EL) or
Ubuntu/Debian in any role, the KDC included; Ubuntu servers use the
`ubuntu2604-server` target.  test_151 needs the MGS and the OSS on
different nodes: on one host their connection is `0@lo`.

```bash
ltvm cluster deploy co2 --lustre-tree ~/lustre-release
ltvm cluster krb5 co2
```
