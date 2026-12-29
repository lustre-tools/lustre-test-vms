# LNet routers, multi-fabric clusters and multi-rail

`ltvm cluster create` can put a cluster's nodes on different LNet
networks, add LNet routers between them, and give a node several NICs
on one network (multi-rail).  This page is the design and the user
reference.

## Spec syntax

A node spec takes an optional network list after `@`:

```
ROLES:VM[:DISKS[:OSTS]][@NET[/TYPE][,NET[/TYPE]...]]
```

- Each item is one extra NIC, in order: the first is eth1, the next
  eth2, and so on.  eth0 stays the management NIC (ssh, /etc/hosts,
  pdsh) and carries no LNet traffic.
- `NET` is an LNet network name, `tcpN` or `o2ibN` (N from 0 to 255,
  which the address plan below allows).  At most eight NICs per node.
- `TYPE` is the NIC behind it, as `--nic` names them.  It defaults to
  `tcp` (virtio-net on the host bridge) for a tcp net and `shmrdma`
  (an RDMA NIC on shmrdmad's switch, docs/SHMRDMA.md) for an o2ib net.
  `shmnet` (tcp on the switch) and `softroce` (o2ib on the bridge) are
  the other choices.  All NICs of one net must be on the same wire:
  every one on the bridge, or every one on the switch.
- Naming a net twice gives the node two NICs on it, which LNet runs as
  multi-rail: `@tcp1,tcp1` becomes `networks="tcp1(eth1,eth2)"`, and
  the peers find both NIDs by discovery.
- `router` is a role of its own and takes no other role: a router node
  has no disks, mounts nothing, and is not in local.sh's node lists, so
  the test framework never unloads its modules.  It needs at least two
  different nets.

Either every node of a cluster has a network list or none has.
`--nic` (the same NICs on every node) and `--shmrdma` (o2ib on eth0)
cannot be given with network lists: a mixed cluster would have nets
of the same name on different wires.  `--failover` is refused with
network lists too: the test framework builds a target's `--failnode`
NID from the partner's hostname and NETTYPE, which names an address on
the management network rather than one on the partner's nets.
`--node-nic` (one node's own `--nic`) is refused as `--nic` is.  A net is
a wire on one host, so nodes on different hosts (`--node-host`) are
refused; `--host` puts the whole cluster on another one.

### Examples

Servers on tcp1, clients on tcp2, one router between them:

```bash
sudo ltvm cluster create co43 \
    mgs+mds+oss:co43-srv:1:2@tcp1 \
    router:co43-rtr@tcp1,tcp2 \
    client:co43-c1@tcp2
```

Servers on o2ib1 (shmrdma), the OSS also on tcp1, a router between
o2ib1 and tcp1, and a multi-rail client on tcp1 only.  The client
reaches the MDS through the router and the OSS directly on tcp1; put
the OSS on o2ib1 alone to route the bulk I/O as well:

```bash
sudo ltvm cluster create co44 \
    mgs+mds:co44-mds:1@o2ib1 oss:co44-oss:2@o2ib1,tcp1 \
    router:co44-rtr@o2ib1,tcp1 \
    client:co44-c1@tcp1,tcp1
```

The reverse, o2ib clients reaching tcp servers, is the same with the
nets swapped.

## Addresses

Each net gets one IPv4 /24 of its own, the same in every cluster on
the host: `tcpN` is `10.210.N.0/24` and `o2ibN` is `10.211.N.0/24`
(the NIC's `subnet=` key, allocated as for any `--nic`).  Nodes on
different nets share no IP subnet, so LNet has no path between them
but the routes ltvm configures.  This separates the nets for LNet, not
at the link layer: every tcp NIC is on the one host bridge, two
clusters that both use tcp1 share its subnet, and a guest's default
route (eth0) still reaches other subnets through the host.  Tests that
need separate wires or failure domains need more than this.

The IPv6 addresses stay on the one extra-NIC /64 that every NIC uses,
so the nets are not separate there: `cluster deploy --ip-family ipv6`
refuses a cluster with network lists.

## LNet configuration

Three pieces, of which two are new:

1. **Networks**: unchanged.  Each NIC carries its `net=`, and the
   guest's rc.local writes `options lnet networks="..."` into
   `/etc/modprobe.d/lnet.conf` at boot (setup-lnet-config.sh).  This
   stays a module option on purpose: the test framework loads LNet with
   `modprobe lnet`, and tests that run `lnetctl lnet unconfigure` and
   then `lctl network up` bring the NIs back from the module options.
2. **Routes and forwarding**: a YAML file, `/etc/ltvm/lnet.yaml`, that
   `cluster deploy` writes on each node and `lnetctl import` loads:
   a `route:` list (net, gateway NID, hop count) on every node that
   needs one, and `routing: enable: 1` on a router.  The `routes=`
   module option is deprecated (LU-19485), and from 2.19.53 LNet no
   longer reads it, nor sets up forwarding from `forwarding=`, when it
   starts from module options, so neither is used.
3. **When the YAML is applied**: `/usr/sbin/ltvm-lnet-up` runs
   `lnetctl lnet configure --all` (NIs from the module options; with
   `--large` on an IPv6 cluster) and then imports the YAML.  It runs
   - from a modprobe `install lnet` rule in
     `/etc/modprobe.d/ltvm-lnet.conf`, so every cold load of LNet,
     by the test framework's `modprobe lnet`, by mount.lustre loading
     it as a dependency, or by hand, comes up with its routes: an
     `llmountcleanup`/`llmount` cycle and a node restart both keep
     them.  kmod runs a dependency's install rule too, and the inner
     `--ignore-install` stops the rule calling itself;
   - from `ltvm-lnet.service` on a router, enabled at boot (after
     rc.local has addressed the NICs), so a router routes without
     Lustre being mounted anywhere.  `cluster deploy` restarts it once
     the new modules are in, and `cluster llmount` and `suite run`
     start it when its LNet is down.

   The helper checks that every route in the YAML is there afterwards,
   and on a router that forwarding is on, rather than trusting the
   import: a netlink import stops a route block at the first route
   that already exists.  Under modprobe a failure unloads LNet again,
   so the load fails and the next one retries, rather than leaving
   LNet up without its routes.

   With the YAML applied at load, `lnetctl lnet configure --all`
   chooses the NI family before the framework does: on an IPv6 cluster
   it would need `--large` (written into `/etc/ltvm/lnet-up.conf`), but
   routed IPv6 is refused for now (see Addresses).  The LNDs are loaded
   by that configure, so `MODOPTS_KSOCKLND` and the like from the test
   environment do not reach them; options in /etc/modprobe.d do.

A node that needs neither routes nor forwarding gets none of these
files, and a redeploy removes them.  A cluster made without network
lists is not touched at all, so it is configured exactly as before.

A router also gets `options lnet tiny_router_buffers=512
small_router_buffers=4096 large_router_buffers=256`, LNet's per-CPT
minimums.  The default pools take about 1 GiB of pages, half of a
2 GiB VM, and a size set after forwarding is enabled only resizes
pools already allocated, so it has to be a module option.

### Routes

ltvm computes the routes from the cluster's nets and routers: nets are
the vertices of a graph and each router joins its nets.  Every node,
routers included, gets a route to each net it is not on, through every
router on one of its own nets that starts a shortest path there, with
`hop` set to the number of routers on that path.  Each router is one
gateway per destination, named by its first NID on the first net it
shares with the node: LNet treats a router's NIDs as one peer, and a
second route through another of them is a duplicate.  Only shortest
paths get routes, so a longer path through a router that is up is not
used when the shorter one's router is down.

`cluster create` refuses a cluster in which a node other than a router
cannot reach the MGS's first net (MGSNID names it) or some net of every
other server.  `cluster deploy` refuses a node whose VM no longer has
the NICs its cluster record names.

The net names in the YAML are as Lustre prints them, so net number 0
is `tcp` and `o2ib`, not `tcp0` and `o2ib0`; the helper compares each
route's net, gateway and hop with `lnetctl route show -v`.

## What the test framework sees

local.sh is generated as before.  MGSNID is the MGS's NID on its first
net (for example `10.210.1.17@tcp1`), which a client on another net
reaches through the router.  NETTYPE is the MGS's net type; it only
picks the LND module that the framework loads first, and LNet loads the
others on demand.  Routers are not in local.sh.

`ltvm cluster llmount`, `cluster deploy --mount` and `ltvm suite run`
work as on a flat cluster.  These do not:

- Suites that build their own LNet topology with `lnetctl net add`
  (sanity-lnet, the conf-sanity tests that run `lnetctl lnet
  configure`) assume one shared net.
- A test that takes LNet down in place (`lnetctl lnet unconfigure`,
  then `lctl network up`) gets its NIs back from the module options
  but loses the routes until LNet is next loaded.
  `/usr/sbin/ltvm-lnet-up` puts them back by hand.
- lnet-selftest finds each node's NID with `host_nids_address`, which
  keeps only NIDs whose net is exactly NETTYPE.  NETTYPE is the MGS's
  LND (`tcp`), which matches no `@tcp1` NID, so on any cluster with
  network lists other than `tcp0`/`o2ib0` its groups come out empty
  (seen on the tcp1/tcp2 test cluster: `lst add_group c` with no
  NIDs, every subtest failing).
- NETTYPE picks the LND the framework loads first; LNet loads the LND
  of each configured net itself, so every node needs the modules of
  its own nets (rocky9 images ship both).

## Checking it

```bash
ltvm cluster exec co43 client 'lnetctl route show -v'
ltvm cluster exec co43 router 'lnetctl routing show; lnetctl stats show'
ltvm cluster exec co43 client 'lnetctl peer show'
```

A router's `lnetctl stats show` counts forwarded messages
(`route_count`, `route_length`).

## Limits

- One cluster's routers are its own; a route to another cluster's net
  is not computed.
- Routed IPv6 is refused (see Addresses).
- `cluster llmount`, `llumount` and `suite run` need every node up,
  routers included, even when an equal-cost router would carry the
  traffic.
- `cluster deploy --server-only` and `--client-only` leave the routers
  on the Lustre they have; `--node <router>` deploys to one.  A router
  needs a deploy (or an image that carries Lustre) before it can route,
  so a new cluster's first deploy should be to every node.
- `ltvm export` refuses a cluster that has a router.
- A deploy that fails after unloading a router leaves it down; the
  next `cluster llmount` or `suite run` starts it again.
- Multi-hop routes (a net two routers away) and equal-cost routers are
  computed and unit-tested; the end-to-end tests used one router.
