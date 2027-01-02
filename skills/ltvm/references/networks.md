# Networks for LNet: RDMA, fast TCP, broken links, IPv6

## Fast networking between VMs: shmrdma and shmnet

When a test needs network speed between VMs (bulk I/O, many clients,
LNet performance work), give them a fast path through host memory.
Ordinary functional testing does not need it.  Two options, both
served by a host daemon that copies straight between the guests'
memory:

- `--shmrdma` (on `create` and `cluster create`) gives each node an
  RDMA device, and LNet comes up on o2ib over it: about 10 to 25 GB/s
  of LNet between two VMs, against about 1 GB/s on the default NIC.
  LNet then runs o2iblnd, not socklnd, so it is not the TCP path CI
  mostly tests.  Processes can use the device too (perftest, `rping`,
  `ibv_rc_pingpong`) on images built since the provider was added.
- `--nic shmnet` adds a TCP NIC on the daemon's switch, so LNet stays
  on socklnd.  It gains less: about 1.5 times the default NIC on slow
  cores, where the guests' own TCP is the limit, and close to o2ib on
  fast ones (9 GB/s on an Apple M5).

On a `--shmrdma` VM an extra NIC joins LNet only when its spec names
a net (`--nic shmnet:net=tcp1`); otherwise LNet would send its traffic
over o2ib anyway.  `ltvm suite queue` takes both through
`--cluster-create-opt=--shmrdma` or `--cluster-create-opt=--nic=shmnet`
and forks such clusters as it does others, each with a daemon of its
own.  ltvm builds and starts the daemon (`ltvm vm shmrdmad
status`); never stop it while VMs use it, since their devices die until
they restart.  On a multi-NUMA host, placing the VMs that talk to each
other on one node (`--host-node N`, and the daemon with `[shmrdma]
nodes = N` in /etc/ltvm.conf) made TCP paths 2 to 3 times faster on
Sookie; o2ib bulk is faster spread over nodes, since one node's memory
channels cap the copies.  Shared-memory VMs cannot be merged by KSM,
so they cost their full RAM on the host.  It works on macOS too, on
ltvm's own QEMU.  When something it needs is missing (an old image
may have no guest module, say), create refuses and says to run
`ltvm doctor --fix --shmrdma <target>`, which installs and builds it.
docs/SHMRDMA.md has the detail.

```bash
ltvm cluster create co2 mgs+mds+oss:co2-srv:3 client:co2-c1 --shmrdma
ltvm cluster deploy co2 --build <tree> --mount
```

## Multi-rail o2ib and link failures

For multi-rail o2ib, or for breaking a link under Lustre (a switch
port that dies, a congested or lossy rail), `--nic shmrdma` adds a
NIC with its own RDMA device on the same daemon, one per rail, and
`ltvm vm link` breaks it.  softroce cannot stand in for this: it fails
its live connection under a backlog or packet loss.

```bash
ltvm cluster create co3 mgs+mds+oss:co3-srv:2 client:co3-c1 \
    --nic shmrdma:net=o2ib0 --nic shmrdma:net=o2ib0
ltvm vm link co3-srv eth2 down        # silent to peers; carrier off
ltvm vm link co3-srv eth1 set --rate 2000 --delay 1
ltvm vm link co3-srv                  # faults and their counts
ltvm vm link co3-srv eth2 up
```

`down` behaves as a dead port does: an RDMA send over it waits until
the QP's retries run out (`--retry MS` sets that time, 13000 for what
a ConnectX HCA was seen to take), connects time out, and frames are
dropped. `--silent` keeps the VM's own carrier up.  docs/SHMRDMA.md has the
detail.

## IPv6 NIDs

eth0 has no IPv6 address, so a cluster or VM on IPv6 runs LNet on an extra
tcp NIC, which holds both families.  `--ip-family ipv6` writes
`FORCE_LARGE_NID=true` and the MGS's IPv6 NID into local.sh, and every
node then comes up with an IPv6 NID:

```bash
ltvm cluster create co6 rocky9 mgs+mds:co6-mds:2 oss:co6-oss:4 \
    client:co6-c1 --nic tcp:net=tcp0
ltvm cluster deploy co6 --build <tree> --ip-family ipv6 --mount
for n in co6-mds co6-oss co6-c1; do ssh $n lctl list_nids; done
```

`deploy-lustre --ip-family ipv6` does it for one VM that has such a NIC.
Mounting needs Lustre 2.17.60 or later (LU-18041); older trees fail
the mount with "target UUID must be 40 characters or less".  For
Autotest's review-dne-ipv6 group, use the suite queue's `ipv6` shape
(queue-shapes.md).  docs/IPV6.md in the ltvm checkout has the rest.
