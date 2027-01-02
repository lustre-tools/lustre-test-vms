# IPv6 on ltvm clusters and VMs

Every extra (`--nic`) NIC holds an IPv4 address and an IPv6 address.
The management NIC (`eth0`) holds IPv4 only. The NIDs of a cluster or a
single VM use one family at a time, and `--ip-family` of `cluster deploy`
and `deploy-lustre` picks it.

## Run Autotest's IPv6 tests

Autotest's review-dne-ipv6 group runs sanity and sanity-lnet on a
cluster whose NIDs are IPv6.  `ltvm suite queue` has a shape for it,
`ipv6`, that needs no `--shape`:

```bash
ltvm suite queue sanity@ipv6 sanity-lnet@ipv6 \
    --lustre-tree ~/lustre-release --max-clusters 1
```

The shape is Autotest's layout: two MDS hosts with two MDTs each, an
OSS with eight OSTs and two clients, 4 vCPUs and 1536 MB a node.  Each node
gets one tcp NIC beside eth0, and the cluster is deployed with
`--ip-family ipv6`.  `ipv6=1` does the same for any cluster shape:
`--shape v6c3=cluster:clients=3,ipv6=1`.

## Run a cluster on IPv6

IPv6 needs tcp on an extra NIC:

```bash
sudo ltvm cluster create co6 rocky9 mgs+mds:co6-mds:1 oss:co6-oss:2 \
    client:co6-cli --nic tcp
ltvm cluster deploy co6 --build ~/lustre-release --ip-family ipv6
```

`--ip-family ipv6` writes these lines into each node's `cfg/local.sh`:

```bash
NETTYPE=tcp
FORCE_LARGE_NID=true
MGSNID=fd17:2016:1000:f100:f172:f016:f100:f023@tcp
LOAD_MODULES_REMOTE=true
```

`LOAD_MODULES_REMOTE=true` makes the test framework load the modules
on every node, with `lnetctl lnet configure --all --large`.  A server
that loads them itself when a target mounts configures LNet without
`--large`, and its NID is IPv4.

One VM works the same way: create it with `--nic tcp`, then
`ltvm deploy-lustre co6-one --lustre-tree ~/lustre-release --ip-family
ipv6`.

The cluster or VM records the family, so a bare deploy keeps it.
`--ip-family ipv4` writes `FORCE_LARGE_NID=false` and returns to IPv4.
`ltvm cluster status` shows the family.

The deploy reads the MGS NID from the MGS itself. It takes the first
net in the MGS's `/etc/modprobe.d/lnet.conf` and the first interface of
that net. It refuses `--ip-family ipv6` before the build in two cases:

- The net is not tcp. `test-framework.sh` stops with
  `FORCE_LARGE_NID only supported by tcp`.
- The interface has no global IPv6 address. `eth0` has none, so a
  cluster with no `--nic` cannot run IPv6.

## Why lnet.conf does not change

`lnet.conf` is the same for both families, for example
`options lnet networks="tcp0(eth1)"`. It names interfaces, not
addresses. LNet selects the family when the node configures it.
`lnetctl lnet configure --large` puts each interface's IPv6 address
first. `FORCE_LARGE_NID=true` makes the test framework use `--large`.

## How ltvm derives the addresses

The default prefix is `fd17:2016:1000:f100::/64`. The interface ID
holds the four IPv4 octets. Each octet is `f` and then the octet in
three decimal digits:

```
172.16.100.203  ->  fd17:2016:1000:f100:f172:f016:f100:f203
```

Every hextet is `0x1000` or more, so the address always prints at full
width: 39 characters with no `::`. The resulting 43-character NID tests
the string sizes that a short address does not reach. Set another
prefix with `$LTVM_EXTRA_SUBNET6` or `VM_DIR/extra-subnet6`. ltvm
checks only that it is four hextets: one below `0x1000` is accepted and
gives shorter addresses, which no longer test the full width.

`eth0` has no IPv6 address, on purpose. `test-framework.sh` makes NIDs
from the output of `hostname -I`. An IPv6 address on `eth0` could then
become a NID.

## Check that a node is on IPv6

```bash
ssh co6-mds 'modprobe lnet; lnetctl lnet configure --all --large; lctl list_nids'
ssh co6-cli 'modprobe lnet; lnetctl lnet configure --all --large; \
    lctl ping fd17:2016:1000:f100:f172:f016:f100:f023@tcp'
```

`lctl list_nids` on the MGS must print the `MGSNID` from `cfg/local.sh`,
character for character. An IPv4 NID means that LNet did not take the
IPv6 address. A compressed IPv6 NID means that the prefix breaks the
width rule.

## Mounting needs Lustre 2.17.60 or later

A full-width IPv6 NID is longer than a UUID can hold (`UUID_MAX` is
40), so older Lustre fails the MGC setup and the mount:

```
LustreError: (ldlm_lib.c:369:client_obd_setup()) target UUID must be 40 characters or less
```

LU-18041 (Gerrit change 65491, in 2.17.60) builds a shorter UUID from
such a NID.  On an older tree LNet still runs over IPv6, and an LNet
suite runs if auster skips its own format and mount:

```bash
ssh co6-cli 'cd /usr/lib64/lustre/tests && ./auster -N -v sanity-lnet'
```

## How this compares with Autotest

Autotest's review-dne-ipv6 nodes have one interface, eth0, with an
IPv4 address and an IPv6 address from a ULA prefix, and its config sets
`NETTYPE=tcp`, `FORCE_LARGE_NID=true` and `LOAD_MODULES_REMOTE=true`.
The MGS NID comes from `h2nettype`, which takes the IPv6 address under
`FORCE_LARGE_NID`.  ltvm keeps eth0 IPv4 only and puts LNet on a second
NIC, so the NIDs differ in form and the guests' network is otherwise
the one every ltvm cluster has: the extra NICs are on the host bridge
already, and the addresses are static, so the host needs no IPv6
address, router advertisements or DHCPv6.

Autotest's addresses are compressed (`fd33:3981:3213:f020:0:5254:6c:9d5e`,
30 characters).  ltvm's are 39 characters, the longest an IPv6 address
prints, so they also test the UUID fix above.

Both place MDT indexes on the two MDS hosts in turn (MDT0 and MDT2 on
the first, MDT1 and MDT3 on the second), so a sanity test working
across MDT0 and MDT1 crosses the network in both, and sanity 48f runs.
`cluster deploy --mdt-placement consecutive` puts MDT0 and MDT1 on the
first host instead, and 48f then skips.
