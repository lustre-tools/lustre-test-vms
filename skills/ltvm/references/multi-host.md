# VMs and clusters on other hosts

`--host HOST` makes a VM on another host, an ssh destination (`host`,
`user@host`, `user@host:port`) that this user reaches with a key and
where the same ltvm is on PATH:

```bash
ltvm create co3-single rocky9 --host big1            # one VM there
ltvm deploy-lustre co3-single --build <tree> --mount # as if it were here
ltvm cluster create co3 mgs+mds:co3-mds1:2 oss:co3-oss1:4 client:co3-c1 \
    --host big1                                      # a whole cluster there
```

Every command about the VM works from here, `vm reimage` too.  A cluster
that is whole on one host needs no NIC on a shared network: its nodes
meet on that host's own VM network.  `--host` with `--node-host
NODE=OTHER` (or `=local`) puts some nodes elsewhere, and then the rules
for a cluster across hosts apply.  A suite queue spreads over hosts with
its own `--host` (suite-queue.md).

An interrupted create, by Ctrl-C, a kill or a lost terminal, destroys
what it had made, on every host.  `kill -9` cannot be caught: `ltvm
list` here and on the host shows what it left.

## One cluster across several hosts

One cluster can span hosts: some nodes run on this host, others on
hosts reached over ssh, where the same ltvm is installed.  This host
builds, deploys and runs the cluster.  Each host's VMs sit on its own
NAT'd network, so every node needs one NIC on a network the hosts
share: an InfiniBand VF (LNet o2ib), or a NIC on the hosts' own
Ethernet (LNet tcp).  A cluster can mix the two: then every node has
the Ethernet NIC, and the servers and InfiniBand clients a VF as well.

```bash
# InfiniBand: one VF of its own host's HCA per node
ltvm cluster create mh rocky9 --kernel 5.14-rhel9.7 --mem 4096 \
    mgs+mds:mh-mds1:2 oss:mh-oss1:4 client:mh-c1 client:mh-c2 \
    --node-host mh-mds1=cluster1.local --node-host mh-oss1=cluster1.local \
    --node-nic mh-mds1=passthrough:0000:02:00.1 \
    --node-nic mh-oss1=passthrough:0000:02:00.2 \
    --node-nic mh-c1=passthrough:0000:02:00.1 \
    --node-nic mh-c2=passthrough:0000:02:00.2

# Ethernet: every host on one wired L2 network, its port named here
ltvm cluster create mt rocky9 mgs+mds:mt-mds1:2 oss:mt-oss1:4 client:mt-c1 \
    --node-host mt-mds1=cluster1.local --node-host mt-oss1=cluster1.local \
    --nic tcp:lan=eno1

# Mixed: servers on both, mx-c1 an InfiniBand client, mx-c2 a tcp one
ltvm cluster create mx rocky9 mgs+mds:mx-mds1:2 oss:mx-oss1:2 \
    client:mx-c1 client:mx-c2 \
    --node-host mx-c1=cluster4.local --node-host mx-c2=cluster4.local \
    --nic tcp:lan=eno2 \
    --node-nic mx-mds1=passthrough:0000:02:00.5 \
    --node-nic mx-oss1=passthrough:0000:02:00.6 \
    --node-nic mx-c1=passthrough:0000:02:00.3

ltvm cluster deploy mh --build <tree>
ltvm suite run mh sanity --wait
```

Creating them needs no sudo on any host.  An admin names the devices
VMs may use once per host, and that lasts across reboots:

```bash
sudo ltvm install --allow-nic tcp:lan=eno1 \
    --allow-nic passthrough:0000:02:00.1    # repeat for more
```

An interface gets 8 macvtap ports, one per running VM (`--nic-ports N`
for more); a bridge gets a line in the bridge helper's ACL and has no
limit; a PCI device is bound to vfio-pci from then on, so name a VF the
host itself does not use.  `ltvm doctor` lists them and what is wrong
with them, and `cluster create` asks every host before it creates any
node, and says which command is missing where.

- `--node-host NODE=HOST`: HOST is an ssh destination (`host`,
  `user@host` or `user@host:port`) that this user reaches with a key
  (BatchMode), and whose user is in the `ltvm` group there.  ltvm on
  HOST creates, starts, stops and destroys the node.
- `--node-nic NODE=SPEC`: an extra NIC for one node, in `--nic`'s
  syntax: a node's own VF, or `tcp:lan=IFACE` where a host names its
  port differently.  One VF goes to one node.  A VF that a stopped VM
  holds is still taken: `ltvm create` refuses it.
- `tcp:lan=IFACE`: the NIC's TAP joins IFACE if it is a bridge (br0),
  else the NIC is a macvtap port on IFACE, which leaves the host's own
  use of it alone.  Wired Ethernet only: Wi-Fi, and switches or clouds
  that allow one MAC per port, drop the VMs' frames.  A macvtap VM cannot
  reach its own host through that NIC (it does not need to).
- One port per host is enough: the port the host itself uses works,
  and the host keeps its address.  When that port is in a bridge or a
  bond, name the bridge or bond (`lan=br0`); ltvm refuses the member
  port.  A spare port (`lan=eno2`) keeps the cluster's traffic off
  the host's own.  The nodes' addresses travel on that wire like any
  other's: on a shared LAN pick a `--cluster-subnet` nobody uses
  there, and remember the nodes are test images that let root in
  over ssh; on a LAN you do not trust, use a port or VLAN of their
  own.  If the host filters bridged traffic (bridge-nf-call-iptables
  on, as Docker sets it), its firewall applies to a bridge's VMs; a
  macvtap's traffic bypasses the host's firewall.
- `--cluster-subnet CIDR` (default 10.199.0.0/24): each node's link
  gets an address from it, in node order; on a shared Ethernet pick
  one no other machine uses.  `/etc/hosts` on every node names the
  nodes by these addresses, and LNet runs on the link (`o2ib0` or
  `tcp0`), so the MGS NID is there.  InfiniBand needs a subnet manager
  on the fabric (opensm on one host).
- A mixed cluster meets on Ethernet: names, ssh and NFS use the
  `--cluster-subnet` addresses, and a node with a VF also gets one on
  InfiniBand from the next subnet (10.199.1.0/24).  Servers run LNet
  `o2ib0,tcp0`, a client with a VF `o2ib0`, one without `tcp0`, and
  MGSNID lists the MGS on both (`10.199.1.1@o2ib,10.199.0.1@tcp`).
  Without an LNet router an InfiniBand-only node cannot reach an
  Ethernet-only one, so ltvm refuses a node with no `lan=` NIC or a
  server with no VF there.
- This host reaches a remote node through its host: its record here
  (`/opt/qemu-vms/sockets/remote/NODE.info`, copied with `ltvm vm
  record NODE` on that host) spells its IP as `IP~HOST`, and ssh to it
  goes through HOST.  `cluster exec`, `vm exec`, `cluster deploy`,
  `llmount` and `suite run` work on it.
- `start`, `stop`, `destroy`, `vm console-log`, `nmi`, `snapshot`,
  `restore`, `set` and `link` on a remote node run on its host, and `vm
  crash-collect` collects there and copies the dump here.  `ltvm list`
  names the remote nodes and their hosts.  Destroy or start a node from
  the host that created the cluster: its own host does not know the
  cluster.
- A claim made here is made on the node's host too, for 12 hours from
  the last claim or deploy (that host cannot see this session end);
  `ltvm release` ends both.
- Not for a cluster that spans hosts: `ltvm vm reimage` of a node (its
  address and keys for the other nodes are on the root disk), and
  memory snapshots and forks of the cluster, which stop all nodes
  together on one host.
- Refused across hosts, as they cannot cross: `--failover` (the pair
  shares disks), shmnet/shmrdma NICs and `--shmrdma` (shared host
  memory), plain tcp/softroce NICs (each host's NAT'd network), a
  cluster-wide `--nic passthrough`, a node with no link, or with two
  VFs or two `lan=` NICs.  `cluster create --dry-run` shows where each
  node goes and its addresses.
