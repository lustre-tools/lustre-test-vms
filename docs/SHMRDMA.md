# shmrdma: RDMA and a switch between VMs through host memory

ltvm VMs on one host normally talk through a virtio-net NIC on a Linux
bridge, with QEMU moving every packet in userspace. shmrdma replaces
the wire with the host's memory: one daemon, `shmrdmad`, maps the RAM
of every VM attached to it and moves data between guests with a single
memcpy. On Sookie (dual EPYC 7551) LNet selftest moves 25 GB/s between
two VMs over it, against 1 GB/s over the bridge.

There are two ways in:

- **`--shmrdma`**, an RDMA device that looks like a RoCEv2 HCA.
  o2iblnd, rdma_cm and the kernel verbs run on it unchanged, and LNet
  comes up on `o2ib` over it. Processes use it through libibverbs too,
  so perftest, `rping` and `ibv_rc_pingpong` run on it. An RDMA WRITE
  is one memcpy from the sender's pages straight into the receiver's
  registered pages.
- **`--nic shmrdma`**, both at once: a NIC on the switch with an RDMA
  device bound to it, so a VM can have several RDMA ports, each with
  its own address, the way a multi-rail o2ib node does.
- **`--nic shmnet`**, a virtio-net NIC on a switch inside the daemon
  instead of the bridge. socklnd, TCP and ssh run unchanged; the guest
  configures it as a `tcp` NIC. TSO and checksum offload pass through,
  so 64 KB segments are never cut up or summed (unless the receiving
  NIC has `tso=off`, below), but the guest's own TCP
  receive copy remains, so it is two copies per byte against RDMA's one.

Sources: `shmrdma/` (`daemon/`, `kmod/`, `include/`, the libibverbs
provider in `provider/`, `tools/`, and the benchmark scripts in
`bench/`).
`shmrdmad -f` is also the network of a suite queue's forked cluster
(`daemon/forknet.c`), a switch between the nodes' QEMU stream sockets
that needs no guest memory
([internals/queue-forks.md](internals/queue-forks.md)).

## Using it

```bash
ltvm create co1-a --shmrdma
ltvm cluster create co2 mgs+mds+oss:co2-srv:3 client:co2-c1 --shmrdma
ltvm cluster deploy co2 --build <tree> --mount     # Lustre over o2ib
ltvm create co1-b --nic shmnet                      # a NIC on the switch
ltvm vm set co1-a --shmrdma none                    # drop it (stopped VM)
ltvm create co1-c --shmrdma --host-node 2           # on host NUMA node 2
ltvm vm shmrdmad [status|start|stop]
ltvm create co1-d --nic shmrdma:net=o2ib0 --nic shmrdma:net=o2ib0
ltvm vm link co1-d eth2 down                        # its switch port dies
ltvm vm link co1-d eth1 set --delay 2 --rate 10000  # 2 ms, 10 Gbit/s
ltvm vm link co1-d                                  # what each link has
ltvm vm link co1-d eth2 up
```

- **The daemon.** ltvm builds `shmrdmad` with the host's C compiler
  (cached under `~/.cache/ltvm/shmrdmad/<hash>/`, the hash of its
  sources, flags and the host's arch and libc, and rebuilt when the
  compiler found differs) and runs one
  per user, started when a VM that needs it starts. Its sockets, pid
  file and log are in `/opt/qemu-vms/shmrdma-<uid>/`, a 0700 directory
  of the user's (or `~/.local/state/ltvm/shmrdma-<host>/` when that
  cannot be used, as with `LTVM_VM_DIR` below a directory a group
  shares), so it survives logout, and a QEMU running as the user or as
  root can reach it. The sockets are 0600: they hand over guest RAM,
  so no other user may connect, and ltvm only trusts a daemon that runs
  as the user from the binary its pid file names. A QEMU run through
  sudo is not held back by the mode, so ltvm also refuses a socket that
  is not the VM owner's (root's only for a VM root owns), and on a
  classic host, where QEMU
  runs as root, a socket root cannot reach (a root-squashed NFS home
  holding the fallback directory). It runs in a systemd
  user scope of its own, like the guests. Under `sudo ltvm` it uses the
  user's running daemon but never starts one as root.
  `LTVM_SHMRDMAD_ARGS` passes options (`-w` workers, `-c` copiers, `-p`
  idle spin in us).
- **Placement.** On a host with several NUMA nodes, where the VMs and
  the daemon run matters more than anything else: on Sookie (8 nodes),
  two VMs and the daemon on one node took a single shmnet TCP stream
  from 9 to 27-39 Gbit/s (vhost-net from 15 to 26).  `--host-node N`
  (create, cluster create, vm set) binds a VM's memory to host node N
  and runs its QEMU on that node's CPUs (the memory through QEMU's
  host-nodes= when its QEMU has libnuma, else through numactl, else by
  the pinned vCPUs touching it first); `[shmrdma] nodes = N[,M]` in
  /etc/ltvm.conf, or `LTVM_SHMRDMAD_NODES`, pins the daemon to those
  nodes' CPUs when ltvm starts it.  Nothing is placed automatically.
- **shmnet queues.** A shmnet NIC has one queue pair unless given
  `queues=N` (up to 8): `--nic shmnet:queues=4`.  More queues spread
  many TCP streams over the guest's vCPUs (the daemon picks a frame's
  RX queue by flow hash) and help multi-stream iperf3, but on Sookie
  they slowed socklnd with conns_per_peer=4 from 2.7-3.3 to 2.0-2.4
  GB/s, so the default stays one.
- **Normal-sized packets.** By default a TSO frame crosses the switch
  whole and the receiving guest takes up to 64 KB as one frame, as if
  its NIC did perfect receive offload.  `--nic shmnet:tso=off` turns
  receive TSO off for that NIC (`guest_tso4`, `guest_tso6` and
  `guest_ecn` off on its virtio-net device), and the switch then cuts
  each TCP frame for it into MSS-sized segments, as a NIC without LRO
  delivers them; GRO in the guest merges them again unless `ethtool -K
  eth1 gro off`.  Use it to check that a socklnd change does not win
  only with 64 KB frames.  It costs throughput: on Sookie a TSO-off
  receiver took one iperf3 stream from 15-39 to 12-13 Gbit/s (7 with
  GRO off), and LNet bulk writes into it (1 MB, 8 in flight) from
  1.5-2.2 to 1.1 GB/s (0.5 GB/s with GRO off).
- **Switch counters.** The daemon rewrites `<net socket>.stats` about
  once a second: one line per port, `key=value`, with its MAC and
  negotiated offloads, packets and bytes each way, drops, and the RX
  starvation counters: `rx_holds` (sends that found no RX buffers on
  this port and held the sender), `rx_hold_ns` (time held),
  `rx_hold_drops` (frames dropped when a hold ran out), `tx_holds` and
  `tx_hold_ns` (this port as the held sender), `rx_segs` (segments cut
  for it), `rx_seg_drops` (GSO frames it could not be given) and
  `rx_drops` (frames for it that it was not given, flooded copies
  included).  A
  sender that looks idle in a profile while its peer's `rx_hold_ns`
  climbs is waiting for the peer to post RX buffers.
- **Test suites.** `ltvm suite queue sanity@o2ib ...` runs a suite on
  the `o2ib` shape: one server, one client, LNet on o2ib.  `rdma=1` does
  it for any other shape.  On a single VM LNet carries all of Lustre's
  own traffic over 0@lo, so `single:rdma=1` has o2ib NIDs but does not
  exercise o2iblnd.
- **Forks.** `ltvm suite queue` forks clusters and single VMs that use
  the daemon (README.md, "Forked suite workers"). Each fork has its own
  daemon, which is also a cluster fork's network, in a
  `/opt/qemu-vms/sockets/.fn-*/` directory.
  `ltvm vm link` works on a fork's VMs; `ltvm vm shmrdmad status`
  shows only the daemon of the ordinary VMs.
- **It is never restarted behind a VM's back.** QEMU's vhost-user
  devices do not reconnect, so a daemon restart breaks every attached
  guest's device until that VM restarts. `ltvm vm shmrdmad stop`
  refuses while running VMs use it (`--force` overrides), and a daemon
  built from other sources than ltvm's keeps running until stopped.
  `status` and `ltvm doctor` say so, and `ltvm install` and `ltvm doctor
  --fix` replace it when no running VM uses it. `ltvm doctor` also
  reports running VMs whose daemon is gone or was replaced since they
  started.
- **A daemon of your own.** `--shmrdma SOCKET` and `--nic
  shmnet:SOCKET` connect to a daemon you run yourself
  (`shmrdmad -s RDMA_SOCKET -n NET_SOCKET`, with its link fault
  control socket at `RDMA_SOCKET.ctl` unless `-C` names another or
  `-C ''` turns it off); ltvm does not start it,
  and a start refuses while nothing listens there.  A socket path must
  be shorter than 108 bytes (104 on macOS) and hold no `,`, `|`, `:`,
  `=` or blanks.
  A start also refuses a socket another user could replace before QEMU
  connects: every directory on its path, symlinks followed, must be
  root's or the VM owner's and not writable by others unless sticky
  (`/tmp` itself is fine, a shared group-writable directory is not,
  one writable by its owner's private group alone is),
  and so must every symlink on it, since its owner can repoint it.
- **The guest module** is built per kernel in the target's build
  container and baked into the image (`/lib/modules/<kver>/extra/`,
  with `softdep virtiofs pre: shmrdma` in modprobe.d), so it is there
  at boot. It builds for every target's kernel, EL8's 4.18 through
  mainline. A kernel with virtiofs built in (Debian's) binds the device
  first, which the softdep cannot prevent, so the boot hook moves it
  to shmrdma. Where the module does not build, the image build warns
  and goes on, and `create --shmrdma` refuses that image. An image
  built or released before the module has none: fetch a newer one, or
  rebuild it with `ltvm build image <target>`.  An
  image cross-built for another arch (`--arch aarch64` on an x86_64
  host) has it too: the module is cross-compiled in the host-arch build
  container, as Lustre is. One cross-built by an older ltvm does not,
  and its inputs look unchanged, so rebuild it with `--force`.
- **LNet.** `--shmrdma` adds `fc_shmrdma=1` to the guest's command
  line, and the boot-time lnet.conf emitter then puts eth0 on `o2ib`
  (the device takes its GIDs from eth0's addresses). An extra tcp or
  softroce NIC (a shmnet NIC included) joins LNet only when its spec
  names a net (`--nic shmnet:net=tcp1`): unnamed, it would reach the
  same peers as a second rail, and LNet then sends the traffic
  addressed to it over o2ib. `cluster deploy` reads the MGS's
  lnet.conf, so NETTYPE and the MGS NID follow; for a single VM,
  `deploy-lustre` and `ltvm llmount` read its own and write them in an
  LNet block of cfg/local.sh (the stock file says tcp; without
  `--mount`, a deploy that cannot work the net out keeps the stock file
  and warns). lnet.conf is
  written at first boot only, so after `vm set --shmrdma` on an
  existing VM, remove `/etc/modprobe.d/lnet.conf` in the guest and
  reboot it.
- **Memory.** Guest RAM is a shared memfd, which KSM cannot merge, so
  where `/etc/ltvm.conf` sets `[memory] overcommit`, a shmrdma or
  shmnet VM counts against the limit at overcommit times its size.
  Shared memfd memory also gets no transparent huge pages unless the
  host's `shmem_enabled` allows them.

## Several RDMA ports, and breaking links

### `--nic shmrdma`

Each `--nic shmrdma` adds a shmnet NIC (ethN) and an RDMA device
bound to it: the device is a vhost-user-fs with the tag
`shmrdma@ethN`, and the guest driver takes its GIDs from ethN rather
than eth0.  IP traffic to that address (ARP, ping, ssh) goes through
the daemon's switch and RDMA through the device, so both share the
link's faults below.  The guest puts each on o2ib; name one net for
all of a node's NICs (`net=o2ib0`) to make them rails of one LNet
network, as `--nic softroce` NICs are.  They can be mixed with
`--shmrdma`, which keeps eth0's device.  The switch and the host bridge
(`tcp` and `softroce` NICs) are separate wires, though all extra NICs
share one subnet, so create and cluster create refuse a net that joins
NICs from both: LNet would pair NIs that cannot reach each other.

### Per-device adapter limits

Use different queue sizes on two rails to test how o2iblnd sizes each
connection. This leaves eth1 at its defaults and limits eth2.

```bash
ltvm create co1-a --nic shmrdma:net=o2ib0 \
    --nic shmrdma:net=o2ib0,max_qp_wr=1025,max_send_sge=4
ltvm vm exec co1-a 'rdma link show; ibv_devinfo -v'
```

Each option takes a positive decimal number up to the default.

| Option | Default | What the guest driver limits |
|---|---:|---|
| `max_qp_wr` | 16384 | Work requests on each send or receive queue |
| `max_send_sge` | 16 | Scatter/gather entries per send work request |
| `max_recv_sge` | 16 | Scatter/gather entries per receive work request |
| `max_cqe` | 1048575 | Entries requested per completion queue |
| `max_fast_reg_page_list_len` | 4096 | Pages per FastReg allocation |

The guest advertises the limits and rejects oversized QP, CQ and
FastReg allocations with `EINVAL`. The driver and verbs provider keep
the rounded ring storage private. With 1025 receives outstanding on a
queue limited to 1025, posting another receive returns `ENOMEM`.
The CQ limit controls creation and the capacity returned to the
caller. It does not inject a CQ overrun at a particular entry.

Use a new guest image with the matching driver and provider. Plain
`--shmrdma` on eth0 keeps the defaults. Very small limits can prevent
the kernel from setting up management queues or o2iblnd from connecting.
For a queue depth test, leave the CQ and SGE limits alone and lower
`max_qp_wr` until the guest logs a reduced queue depth on connection.
Check with a remote peer because local traffic can use the loopback LND.

For a verbs check, use `rdma link show` to find the limited device
and `ibv_devinfo -v` to find the index of its IPv4 GID. For example,
with `max_qp_wr=1025` on shmrdma1 and GID index 1, run these in the
guest. The first should fail at QP creation. The second should wait
for a peer.

```bash
ibv_rc_pingpong -d shmrdma1 -g 1 -r 1026
ibv_rc_pingpong -d shmrdma1 -g 1 -r 1025 -n 3000
```

On a peer on the same switch, run the second command with its device
and GID index and append the first VM's IP address. The exchanges
should run through several wraps of the receive ring.

### `ltvm vm link`

shmrdmad is the wire between its VMs, so it can do to a link what a
switch port or a cable does.  `ltvm vm link VM NIC ACTION` sends a rule
to its control socket (`rdma.sock.ctl`, beside its other sockets):

| action | what it does |
|---|---|
| `down` | The link is gone.  RC sends over it wait as on a real HCA retrying and complete with `RETRY_EXC_ERR` once the QP's retries would have run out (4.096 us << `timeout`, `retry_cnt` + 1 times, the values the guest set on the QP; `--retry MS` overrides).  UD sends (the CM's MADs) and frames are dropped, so connects time out.  The VM's own NIC also loses carrier and its RDMA port goes down, as when its switch port is disabled, unless `--silent`: a fault further into the fabric leaves the carrier up. |
| `set` | Replace the link's faults with `--delay MS` (one way, added to each message), `--loss PCT` (frames and UD sends dropped; an RC message is sent again after the QP's ack timeout, and fails like a dead link once its retries run out), `--rate MBIT` (each way) and `--down`.  The carrier follows `--down`, as with `down` and `up`, unless `--silent`. |
| `up` | Clear every fault and raise the carrier. |
| `show` (no action) | The faults on each of the VM's links, with counts of what they dropped, lost and failed. |

A transfer sees the faults of both its ends: down at either, the
delays and losses added, and the sender's and receiver's rates.  A
flooded frame (broadcast, multicast, unknown unicast) is the
exception: each copy is dropped for its receiver's down, loss or rate,
but not held for the receiver's delay.  A shmnet frame held for its
receiver's delay or rate holds the sender's frames behind it in that
queue, to every receiver.  A shmnet port is known by its MAC once it
has sent a frame, so a rule by MAC reaches frames for it only after
that.  A rule names a link by IP,
MAC or both, and replaces any rule naming the same IP or MAC.  A
link is the VM's NIC: an `--nic shmrdma` or shmnet NIC by its MAC (the
RDMA device by its link-local GID too), eth0's `--shmrdma` device by
its address.  eth0's carrier never changes, since ssh runs over it.
`--carrier-only` drops just the carrier of any extra NIC, bridge NICs
included, where the daemon carries nothing; passthrough NICs have no
carrier QEMU controls.

Rules live in the daemon: they survive a guest reboot and go when the
daemon stops.  A daemon from before link faults has no control socket;
`ltvm vm shmrdmad status` says when it predates the sources.

The driver tells the daemon a QP's `timeout` and `retry_cnt` (a mask
bit older daemons ignore); with an older guest module the daemon
assumes rdma_cm's RoCE default, timeout 17 (0.54 s) and 7 retries.
Rate limits are token buckets refilled continuously, so a big message
may overdraw one and the next waits; at rates near the copy speed the
limit is loose.  Delay is per message, not per byte.

## PCI P2PDMA memory: `--p2pmem`

`--p2pmem SIZE[:near=NIC]` (create, cluster create for the clients,
`vm set`) gives the VM PCI peer-to-peer DMA memory: the memory a GPU or
an NVMe controller memory buffer offers, which a DMA-capable HCA reads
and writes directly.  It is for testing users of the kernel's P2PDMA
such as Lustre's direct I/O path (LU-20438) without that hardware.

```bash
ltvm create co1-c --shmrdma --p2pmem 64M          # under one switch with eth0's device
ltvm create co1-d --shmrdma --p2pmem 64M:near=none # on the root bus
ltvm vm set co1-c --p2pmem none                   # drop it (stopped VM)
```

**How.** QEMU's `ivshmem-plain` device maps a shared memfd into its BAR
2, and the guest's `ltvm_p2pmem.ko` (built and baked with `shmrdma.ko`,
from `kmod/ltvm_p2pmem.c`, on kernels with `CONFIG_PCI_P2PDMA`: not
EL8) registers that BAR with the P2PDMA core and publishes it.  A
process then mmaps it from `/sys/bus/pci/devices/<bdf>/p2pmem/allocate`,
as from an NVMe CMB.  ltvm boots such a VM with `nokaslr`: QEMU puts
the BAR at the top of the guest's 64-bit window (about 14 TiB), past the
direct map that KASLR sizes from RAM, and the P2PDMA core refuses memory
there ("exceeds maximum addressable range").  The BAR is fd-backed RAM, so QEMU sends it to
shmrdmad in `SET_MEM_TABLE` along with guest RAM (its log shows it as
one more region, at the BAR's address), and an RDMA transfer from or
into that memory is a real copy.  An emulated BAR such as QEMU's NVMe
CMB is not in that table, which is why ltvm does not use it.

**Topology.** The kernel lets two devices do P2P when they share a
PCIe switch, or through a host bridge it trusts: AMD Zen and later
(which a guest with `-cpu host` on an AMD host is), and a few Intel
Xeons.  q35's host bridge is not one of them, so on an Intel host the
memory and the RDMA device must share a switch.  `near=NIC` (default
`auto`: eth0's `--shmrdma` device, else the first `--nic shmrdma`) puts
both under an emulated x3130 switch, where the kernel maps the pages by
bus address.  `near=none` leaves the memory on the root bus: through
the host bridge on an AMD host, refused on an Intel one.  Both are
useful: they are the two mappings real machines take, and the refused
case is the misconfigured node.

**Images.** An image built before `--p2pmem` has no driver
(`p2pmem_kmod` in its meta.json); create and `vm set` refuse it, and a
start warns when the guest has no published P2P memory.

**QEMU.** The device is QEMU's ivshmem-plain, which QEMU builds only
where there is eventfd.  ltvm's macOS QEMU has it from 11.1.3-2
(`shmrdma/macos/qemu-ivshmem-non-linux.patch`); with an older one,
create refuses `--p2pmem` and `ltvm doctor --fix --shmrdma` installs
the current one.

`p2pdma_io` (lustre/tests, on the p2pdma-tests branch for now) does
O_DIRECT I/O through it and checks the data.

## Requirements

These requirements cover native Linux and macOS VMs. For Windows
QEMU, see [Windows (WHPX)](#windows-whpx).

`ltvm doctor --shmrdma [TARGET] [--kernel K]` checks everything these
features need and `--fix` sets up what it can.  `create` and `start`
refuse a VM whose features lack one, naming what is missing and that
command; they never build anything themselves.  The optional ones are
notes and do not change doctor's exit code.

| requirement | needed by | fixed by `doctor --fix` |
|---|---|---|
| a C compiler (shmrdmad is built on the host) | shmrdma, shmnet | installs gcc; no where `CC` names a program that is not there |
| QEMU with vhost-user-fs-pci | shmrdma | Linux: no, `sudo ltvm install --qemu --force`; macOS: installs ltvm's QEMU |
| QEMU with memory-backend-memfd (memory-backend-shm on macOS) | shmrdma, shmnet | as above |
| QEMU with the vhost-user netdev | shmnet | as above |
| a private runtime directory for the daemon | shmrdma, shmnet | creates it |
| taskset (Linux) | --host-node | installs util-linux |
| QEMU with libnuma, or numactl (Linux; optional: pinned vCPUs place most memory anyway) | --host-node | installs numactl |
| TARGET's image built with the guest module (an old one may not be) | shmrdma | `ltvm build image --force` |
| TARGET's kernel built with SMC (optional: without it SMC falls back to TCP) | SMC | `ltvm build kernel` with `--lustre-tree`, then the image; no where the kernel's config cannot be read |

`ltvm install` installs gcc and numactl with its other prerequisites.
The daemon's node list (`[shmrdma] nodes`), when set, is checked too.

### macOS (Apple Silicon)

Homebrew's QEMU has no vhost-user, so ltvm publishes its own
qemu-system-aarch64 for Apple Silicon (GitHub release
`qemu-macos-<version>`, built by `shmrdma/macos/build-qemu.sh`, which
lists the configure flags and the two QEMU patches).  `ltvm install` and
`ltvm doctor --fix --shmrdma` download it, check it against the sha256
pinned in `ltvm_pkg/host_setup.py` (`_QEMU_MACOS_SHA256`), unpack it
under `/opt/qemu/macos-<version>` and point
`/opt/qemu/bin/qemu-system-aarch64` at it; Homebrew's QEMU stays for
x86_64 guests and `qemu-img`.  A QEMU that you put there yourself is
replaced by `ltvm install --qemu` only, never by a full install, an
update or `doctor --fix`.  ltvm's carries the few Homebrew libraries
it loads, so it runs without them.  Guest RAM is POSIX shared memory
(`memory-backend-shm`) instead of a memfd, and the daemon runs on
kqueue and pipes (`shmrdma/daemon/plat_macos.h`).  `--host-node` does
not apply: macOS has no NUMA nodes.  Intel Macs keep Homebrew's QEMU
and cannot use these features.

### Windows (WHPX)

Use ltvm's Windows QEMU bundle and its
matching `shmrdmad.exe`. The WHPX launch path starts a daemon for the
user and bundle automatically. It logs under the WHPX store's `log/`
and exits on its next 30-second idle check after the VMs disconnect. Management NICs still connect to
`ltvm-vswitch`. Shared-memory switch ports and RDMA peers must use the
same Windows daemon. A native VM on the WSL side can reach a WHPX VM's
ordinary NICs but cannot join these shared-memory fabrics.

`--nic shmnet` exposes a virtio-net NIC on the daemon's switch.
`--nic shmrdma` adds the same NIC plus a `shmrdma@ethN` device.
`--shmrdma` adds an RDMA device bound to the ordinary eth0. Both RDMA
forms use the same guest module and verbs provider as native VMs.

WHPX shares guest RAM through a Windows pagefile-backed section.
QEMU gives the Windows daemon the section handle, the address ranges
within that section, and handles for kick and call events. The control
pipe accepts the current Windows user. The daemon maps the section in
its own process and uses the same ring, Ethernet switch and RDMA code
as the native daemon. RDMA copies go directly between registered guest
buffers.

The Windows bundle supports `shmnet:queues=N` up to eight pairs,
`tso=off`, guest NUMA, and P2P BAR memory next to an RDMA device.
These require the matching `shmnet-mq` or `shmrdma-regions` QEMU
feature. The daemon maps each section once per QEMU and knows where
its guest physical ranges, including the P2P BAR, appear. Windows
supports up to 24 guest NUMA nodes with shared RAM. The remaining
mapping slots cover the Q35 address splits and the P2P BAR.

With `shmrdma-control`, `ltvm vm link` controls faults and shared
Ethernet carrier. A custom daemon listens on a local named pipe, for
example `shmrdmad.exe \\.\pipe\vm-lab` from the QEMU bundle.
Use `--nic shmnet:socket=//./pipe/vm-lab` or
`--shmrdma=//./pipe/vm-lab` to connect to it. The process must come
from the same Windows QEMU bundle. ltvm starts its default daemon
automatically and looks up a custom daemon when the VM starts. Link
commands use the daemon client and pipe recorded at that start.

The `shmrdma-reclaim` feature discards pages in QEMU's view and tells
each daemon which ranges to trim from its working set. Reclaim reduces
resident memory. Windows keeps the section's commit reservation until
all handles and views close.

The daemon keeps the live RDMA queue, registration and switch state.
Restart the attached VMs if it exits unexpectedly. Unlike the native
daemon, it cannot save its devices, so memory snapshots of VMs attached
to it are refused.

The named pipe grants access to the Windows user who ran the daemon.
The default name includes the ltvm user and bundle, so distinct WSL
users normally get separate switches. WSL users who launch Windows
processes under the same account share the Windows permission
boundary. Different Windows accounts have separate pipe permissions.


## SMC sockets over shmrdma

SMC-R moves a TCP connection's data over RDMA once both ends agree on
it in the TCP handshake, and it runs over the shmrdma device unchanged,
as over any RoCE HCA.  So any TCP program can use shmrdma, with no
change to it.  ltvm kernels are built with `CONFIG_SMC`, images carry
smc-tools, and a `--shmrdma` VM's boot loads `smc`, adds the SMC user
EID `LTVM-SHMRDMA`, and sets `net.smc.wmem` and `net.smc.rmem` to 1 MB
(`shmrdma/guest/shmrdma-boot.sh`).  SMC v2 off s390 connects two peers
only when they share a user EID; without one every connection falls
back to TCP.

```bash
smc_run iperf3 -s                       # smc-tools: TCP sockets become SMC
LD_PRELOAD=./smc_preload.so iperf3 -c HOST
smcss                                   # SMC connections, and which fell back
smcr -d stats                           # counts, including fallbacks
```

`smc_preload.so` is built from `shmrdma/tools/smc_preload.c` (the
build line is in its header), for images without smc-tools (Debian
13 has none; the boot hook adds the EID with `tools/smc_ueid.py`
there).  Socket buffers stay at or below 16 MB, because SMC-R
registers each as one memory region and the device takes up to 4096
pages; 1 MB measured best for LNet bulk, 4 MB was slower.

On Sookie, between two VMs:

| | TCP (bridge) | SMC over shmrdma |
|---|---|---|
| iperf3, 1 stream | 18.5 Gbit/s | 34 to 56 Gbit/s |
| iperf3, 4 streams | 15.8 Gbit/s | 70 to 91 Gbit/s |
| LNet bulk, conns_per_peer=4 | 1.2 to 1.5 GB/s | 4.1 to 4.6 GB/s |
| LNet ping, 1 in flight | 1,100/s | 6,300 to 8,200/s |

No connection fell back to TCP.  Two caveats:

- **LNet over SMC needs a Lustre patch that is not in Lustre**: an
  lnet `socket_smc=1` parameter that makes socklnd open its sockets
  as SMC.  It is a local commit (branch socklnd-smc in the shmrdma
  Lustre worktree), not posted.  o2iblnd straight over the device is
  faster still (above), so this matters for testing socklnd.
- **A kernel bug.** When an SMC connection falls back to TCP, an
  in-kernel `kernel_accept()` of it dereferences NULL in
  `smc_accept_dequeue` (upstream too).  socklnd's acceptor hits it;
  userspace programs do not.  A fix exists but has not been sent
  anywhere, and ltvm kernels do not carry it, so make sure peers share
  the EID (the boot hook does) before running socklnd over SMC.

## Architecture

```
 guest A                          host                          guest B
 o2iblnd / rdma_cm                shmrdmad                      o2iblnd
 shmrdma.ko ---- vhost-user ----> maps A's RAM and B's RAM <--- shmrdma.ko
   SQ, RQ, CQ rings in A's RAM    worker threads poll rings      rings in B's RAM
   doorbell: virtqueue kick       copier threads split big copies
   interrupt: event virtqueue     memcpy A's pages -> B's pages
```

**Guest memory.** QEMU backs guest RAM with `memory-backend-memfd,
share=on` and passes the memfd to the daemon in vhost-user
`SET_MEM_TABLE`. The daemon translates guest physical addresses itself.

**The device.** A vhost-user virtio device with three virtqueues:
control commands (create QP, modify QP, ...), events (one interrupt per
batch of completion events), and doorbells (kicks only). QEMU 8.2 and
9.2 both have the generic `vhost-user-device-pci`, but refuse to create
it from the command line, so the device is a `vhost-user-fs-pci` with
the tag `shmrdma` (eth0's `--shmrdma` device) or `shmrdma@IFNAME` (an
`--nic shmrdma` device, bound to that NIC). The guest driver claims
only those tags, and loads before virtiofs so that it sees the device
first. A device whose NIC has not appeared yet defers its probe; if
virtiofs takes it meanwhile, the boot hook gives it back.

**Data path.** Send and receive queues and completion queues are rings
in guest memory, as on a real HCA. The guest writes a work request and
bumps a producer index. The daemon's worker threads poll those indices
while busy. When a worker has been idle for 200 us (`-p`) it sets
`need_kick` in each of its QPs and sleeps, and the guest then rings the
doorbell virtqueue after posting (the usual Dekker handshake with full
fences on both sides). Each worker has the doorbell eventfds of the VMs
it serves in its own epoll, edge-triggered, so a kick wakes it
directly. Completions are written straight into the CQ ring. When a CQ
is armed, the daemon appends the CQ number to an event queue in guest
memory and sends one interrupt through the event virtqueue.

A work request is retired in three stores, in this order: its consumer
index (`sq_cons` or `rq_cons` in the QP record) frees its slot, then
its completion, if it has one, becomes visible in the CQ, then the
record's `sq_done` or `rq_done` catches up.  So a ULP that refills
from its completion handler always finds the slot free.  Before the
first store the daemon writes the request's `wr_id`, its opcode and
the CQ index its completion goes to into the record as well, since the
slot may hold a new request once it is freed.  A guest whose daemon
died between those stores finds `done` one behind `cons`, and flushes
that request from the record unless the CQ's producer already covers
its completion.  The guest and the daemon must have the same
`SHMRDMA_ABI_VERSION`: the daemon refuses INIT from any other.

**Connection management is plain RoCEv2.** The device is bound to a
netdev (eth0 by default), so the RDMA core builds the GID table from
its IP addresses and reports each GID to the daemon through `add_gid`.
rdma_cm's MADs go over QP1 as UD sends. The daemon routes them by
destination GID and writes the 40-byte RoCEv2 network header (an IPv4
header with a valid checksum) in front of the payload, which is what
the CM needs to build its reply path. When rdma_cm moves an RC QP to
RTR it supplies the peer's GID and QPN, and that pair is the connection
from then on.

**Memory registration.** FastReg (`IB_WR_REG_MR`) is executed in send
queue order: the daemon copies the page list at that point. The local
DMA lkey is 0 and means "this address is a guest physical address".
o2iblnd only uses RDMA WRITE, SEND and FastReg, but RDMA READ, SEND
with immediate/invalidate and WRITE with immediate are implemented too.

**Copies.** A single 1 MB copy on one thread runs at that thread's
memcpy speed: about 10 GB/s on an i7-14700 and only 3 to 5 GB/s on an
EPYC 7551. Copies of 256 KB or more are therefore split into parts that
copier threads run in parallel. Copies of 64 KB or more use
non-temporal stores, since the destination is another guest's buffer
that will not be in cache.  shmnet copies frames of 16 KB or more the
same way, and a 64 KB frame with more queued behind it on its TX queue
is split between the worker and one copier, then published once both
halves are done, so a flow's frames stay in order.  On Sookie that
took socklnd with conns_per_peer=4 from 2.6-3.8 to 3.6-4.1 GB/s and
four iperf3 streams from 28 to 42 Gbit/s.

**Failure handling.** A send to a QP that is gone or not connected
completes with `RETRY_EXC_ERR` and moves the QP to error, which is how
o2iblnd notices a dead peer. A send that finds no receive posted waits
(RNR) and fails after 2 s unless the QP asked for infinite RNR retry.
Moving a QP to error flushes its outstanding work requests, which
o2iblnd waits for before destroying the connection. A guest reset or VM
exit tears down that VM's state in the daemon, with all worker threads
stopped.  Pausing the VM (QMP `stop`) only stops its device, and `cont`
resumes it with every QP, CQ and MR as it was; a peer sending to it
meanwhile waits as on a receiver not ready, so a pause longer than 2 s
fails the peer's QPs unless their `rnr_retry` is 7.  A CQ that
overflows raises a CQ error event and moves its QPs to error, and
every later completion it loses fails the QPs on it again.

**When the daemon stops answering.** A control command with no reply
after 30 s makes the guest reset its own device.  QEMU stops the
device in the daemon and waits for its reply, which comes only once the
daemon has stopped using that VM's memory, then forwards the reset, on
which the daemon drops every QP, CQ and MR of the VM.  So once the
reset returns the daemon no longer touches the guest's memory.  The
price is that the reset holds QEMU until the daemon answers: a daemon
that is stopped or stuck freezes the whole VM, every vCPU and its ssh
included, until it answers again, and on x86 a freeze that long trips
the guest's watchdog, which panics it (and the host dumps it) once the daemon comes
back.  A daemon that has died has closed its socket, and QEMU fails the
reset at once instead of waiting.  The guest then completes everything outstanding, and
anything posted later, with a flush error in software (as mlx5 does
after an internal error), reports the port down, and raises a fatal
device event, so ULP teardown such as `lnetctl net del` finishes.  The
device stays dead until the module is reloaded or the VM reboots.  A
daemon that is merely paused costs nothing until a control command
times out: data traffic needs none.

Nothing tells the guest that the daemon has gone: QEMU sends no notice
of a closed socket, so the guest finds out only at its next control
command.  Traffic in flight just stops, and with o2iblnd that command
usually comes when its transmit timeout (60 s) tears the connection
down, so the device is reported dead about 90 s after the daemon went.
While processes have QPs, which may only be polling, the driver sends
a no-op command every 10 s, so a dead daemon is found within about
40 s; the cost is that a daemon paused for longer than 30 s (in a
debugger, say) then freezes the VM as above.
Unload LNet before shmrdma, as `lustre_rmmod` does: o2iblnd cannot let
a device go under it, and removing shmrdma first leaves both stuck in
`cma_remove_one`.

**shmnet** is the same daemon on a second socket. QEMU uses `-netdev
vhost-user` with a standard `virtio-net-pci` (mergeable RX buffers,
TSO4/6, checksum offload). The daemon learns MACs from transmitted
frames, floods broadcasts and unknown destinations, and copies each
frame with its virtio-net header into the destination's RX buffers.
A GSO frame passed on whole must be TCP over the IP version its header
names, with a partial checksum at the TCP header, or it is dropped,
since the receiving kernel trusts that header.  RX buffers must be 256
bytes or more (Linux posts 1518 or more); a smaller one breaks the
queue.
A destination without receive TSO gets a TCP GSO frame as MSS-sized
segments instead: headers copied per segment, IPv4 length, id and
header checksum, IPv6 payload length and TCP sequence fixed up, FIN
and PSH on the last segment only, CWR on the first only, and the TCP
checksum left to the guest as a partial checksum when it took
`GUEST_CSUM`, computed in full otherwise.  Every segment's RX buffers
are taken before any is handed over, so a frame is delivered whole or
not at all.  Other GSO frames for such a port are dropped and counted.
When the destination has no RX buffers it holds the sender's TX queue
for up to 2 ms before dropping, which keeps TCP from losing segments to
a guest that is merely slow to refill.

**Processes.** A process's CQs and QPs are rings in its own memory.
The libibverbs provider (`provider/shmrdma.c`, `libshmrdma-rdmav*.so`)
allocates each as one buffer: the doorbell record in the first 4 KB,
then the rings. The driver pins the buffer and hands its pages to the
daemon, as it does for its own rings, so posting and polling are plain
memory accesses. The doorbell, needed only when the daemon has gone
idle on the QP, is a `post_send` command with no work requests, as
rxe's is. A process registers memory through the driver, which pins it
and sends the daemon its page list (`SHMRDMA_CMD_REG_MR`). The daemon
refuses the local DMA key and REG_MR work requests on a process's QPs,
so a process reaches only memory it registered. A driver asks the
daemon first (`SHMRDMA_CMD_QUERY`); against a daemon too old to
enforce that, it offers no userspace verbs at all.

The provider links against libibverbs' private ABI, which can change
with any rdma-core release, so it is built inside each image, in an
rdma-core source tree of the installed version fetched from the
upstream release (`provider/build-provider.sh`). A guest that updates
rdma-core rebuilds it with

```bash
bash /usr/local/share/shmrdma-provider/build-provider.sh /usr/local/share/shmrdma-provider
```

### Why these choices

- **RoCE, not iWARP or a new LND.** rdma_cm on RoCE needs a GSI QP and
  UD sends with a synthesized header, which is a few hundred lines, and
  in return o2iblnd, rdma_cm and ib_cm run exactly as they do on real
  RoCE hardware. A custom LND would be less code but would test nothing
  that runs in production.
- **Rings in guest memory, not virtqueues for work requests.**
  Virtqueues would cost a descriptor chain per work request and could
  not be polled by the daemon without the guest's cooperation. Rings
  the daemon polls make the busy path syscall-free and exit-free.
- **shmnet and SMC-R, not SMC-D, for sockets.** SMC-R needs no new
  device: it runs over shmrdma.  SMC-D would need a virtual ISM
  device, and in these kernels an ISM device can only register from
  the s390 driver.  shmnet needs no guest change at all and speeds up
  every protocol, at the cost of the guest TCP stack.

### Limits

- One host; no live migration.  Memory snapshots work
  (docs/CLUSTER_SNAPSHOTS.md, "shmrdma and shmnet").
- The daemon can read and write all guest memory of the VMs attached
  to it. That is acceptable only because every VM is the user's own.
- The VMs on one daemon trust each other as hosts on one Ethernet
  segment do.  A GID goes to the first device that adds it, so a guest
  can take another VM's address-based GID before that VM boots or
  while it resets; the other VM's add then fails, and RDMA CM traffic
  for that address reaches the first guest.  No memory is exposed by
  it: remote access still needs a QP the victim connected and an MR it
  registered.
- A worker copies one work request whole while holding its lock, and
  the control plane (every VM's start, stop, reset and memory table
  change) waits for every worker.  A single multi-GB SEND or RDMA
  WRITE/READ therefore stalls the control plane for all VMs on the
  daemon for the length of its copy, 0.1 to 0.7 s at 2 GB.
- No SRQ, atomics or memory windows.  A move to SQD (send queue
  drain) is refused; `ib_drain_qp` and the ULPs ltvm runs go through
  ERR.
- Processes get RC and UD QPs through the classic verbs
  (`ibv_post_send`, `ibv_poll_cq`).  The extended ones are not there:
  no `ibv_wr_*` send API and no `ibv_create_cq_ex`, and
  `ibv_create_qp_ex` takes only what `ibv_create_qp` does.  A perftest
  build that asks for the `ibv_wr` API (and so fails to create its
  QP) runs with `--use_old_post_send`.  An image
  built without network access to GitHub has no provider, and the
  device then serves kernel users only.
- The module claims virtio-fs devices and gives back every one whose
  tag is neither `shmrdma` nor `shmrdma@IFNAME` only after virtio has negotiated its features
  and marked the device failed, so virtiofs then starts on a failed
  device.  ltvm VMs have no real virtiofs share, so this does not
  arise in them.
- x86_64 hosts: the daemon uses AVX2 non-temporal stores when the CPU
  has them.  aarch64 hosts use memcpy: on an Apple M5 no NEON or
  non-temporal variant beat it (`tools/memcpy_bw.c`).

## Results

### LNet selftest between two VMs (Sookie)

Sookie is a dual EPYC 7551 (2.0 GHz Zen 1), nearly idle during the
runs. Two rocky10 VMs (6.12-rhel10.2), 4 vCPUs and 4 GB each. Bulk
tests are `brw` with 1 MB transfers and N RPCs in flight; small tests
are 4 KB `brw` and `ping` (RPCs per second).

| test | TCP today | soft-RoCE | shmnet (TCP) | shmrdma, 1 conn | shmrdma, 4 conns |
|---|---|---|---|---|---|
| write 1M, 1 in flight | 0.36 GB/s | 0.10 GB/s | 0.60 GB/s | 2.0 GB/s | 1.8 GB/s |
| write 1M, 8 in flight | 0.97 GB/s | 0.11 GB/s | 1.4 GB/s | 16.6 GB/s | 17.5 GB/s |
| write 1M, 32 in flight | 0.98 GB/s | 0.12 GB/s | 1.2 GB/s | 17.8 GB/s | **24.5 GB/s** |
| read 1M, 1 in flight | 0.31 GB/s | 0.10 GB/s | 0.48 GB/s | 1.7 GB/s | 1.6 GB/s |
| read 1M, 8 in flight | 1.0 GB/s | 0.11 GB/s | 1.9 GB/s | 10.9 GB/s | 15.9 GB/s |
| read 1M, 32 in flight | 1.1 GB/s | 0.11 GB/s | 1.5 GB/s | 12.2 GB/s | **21.2 GB/s** |
| write 4K, 1 in flight | 1,125/s | 1,301/s | 1,676/s | 9,293/s | 7,340/s |
| write 4K, 32 in flight | 33,223/s | 1,951/s | 40,047/s | 79,761/s | 65,660/s |
| ping, 1 in flight | 1,163/s | 1,299/s | 1,413/s | 8,058/s | 6,754/s |
| ping, 32 in flight | 26,904/s | 1,904/s | 36,490/s | 66,551/s | 72,492/s |

"4 conns" is o2iblnd `conns_per_peer=4`, which spreads a peer's RPCs
over four QPs and so over four daemon workers. Two clients into one
server (16 RPCs in flight each) move 23 GB/s over shmrdma against 1.3
to 1.7 GB/s over TCP. A single stream stays near 2 GB/s whatever the
copy speed, because it is bound by per-message latency: the device adds
about 35 us per one-way message.

The ceiling is how fast the host copies between two guests' memory:
with one worker plus four copiers the daemon has five copy threads,
which on Sookie copy 27 GB/s with non-temporal stores, so 24.5 GB/s is
91% of it. Per byte the daemon is far cheaper in host CPU than the
bridge: 1.6 GB/s per host core against 0.18 for TCP today.

### LNet selftest between two VMs (Mac, Apple M5)

Two rocky10-16k guests (2 vCPUs, 3 GB) under HVF, ltvm's macOS QEMU,
`lst-bench.sh`, 10 s per test, no errors:

| test | shmrdma (o2ib) | shmnet (tcp) |
|---|---|---|
| ping, 1 in flight | 11,100/s | 9,500/s |
| 4 KB write, 1 in flight | 11,900/s | 10,200/s |
| 1 MB write, 8 in flight | 36 GB/s; 13.9 with check=full | 9.3 GB/s (check=full) |
| 1 MB read, 8 in flight | | 11 GB/s (check=full) |

Per-message rates match Sookie's, and bulk is higher: the M5 copies
about 50 GB/s per thread, and with both of the daemon's workers busy
the o2ib run is bound by the daemon and the guests, not memory.  With
check=full the guests' checksums are the limit.  shmnet is several
times faster than on Sookie because the guests' TCP stack is not the
bottleneck on these cores.

### Lustre (Sookie)

One server (MGS, MDS and OSS) and two clients, a 768 MB file read from
the OSS cache with `dd bs=4M`:

| transport | 1 client | 2 clients at once |
|---|---|---|
| TCP today | 0.93 GB/s | 1.6 GB/s total |
| shmnet | 0.98 GB/s | 1.4 GB/s total |
| shmrdma (o2ib) | 1.55 GB/s | 2.9 GB/s total |

The limit there is the Lustre stack in small guests on 2 GHz cores,
not the transport.

### iperf3 (i7-14700KF, loaded host)

| path | 1 stream | 4 streams |
|---|---|---|
| bridge, as ltvm runs it today | 21 Gbit/s | - |
| bridge with vhost-net | 27 to 37 Gbit/s | 36 to 40 Gbit/s |
| shmnet | 51 to 56 Gbit/s | 61 to 81 Gbit/s |

### Through ltvm (i7-14700KF, loaded host)

`cluster create --shmrdma` with a server and a client (2 vCPUs each),
then `cluster deploy --mount`: the module took its device at boot,
lnet.conf came up as `o2ib0(eth0)`, the client mounted
`192.168.100.230@o2ib:/lustre`, and lnet_selftest wrote 15.7 GB/s (1 MB,
8 in flight) between the two.  Two 2-vCPU shmnet VMs on `--host-node 0`
with two queue pairs each ran iperf3 at 37.7 Gbit/s with two streams.

### Userspace verbs (i7-14700KF, two Rocky 10 VMs)

perftest and the libibverbs examples between two VMs on one host, with
other work on it (load average about 3 on 28 threads):

| Test | Result |
|---|---|
| `ib_send_lat`, 2 bytes | 1.2 us typical |
| `ib_read_lat`, 2 bytes | 2.2 us typical |
| `ibv_rc_pingpong`, 4 KB | 4.1 us per round trip |
| `ib_write_bw`, 64 KB (also over rdma_cm, `-R`) | 27 GB/s |
| `ib_write_bw`, 256 MB messages | 14 GB/s |
| `ib_send_bw -c UD`, 4 KB | 3.4 M messages/s, 13 GB/s |

`rping -V` verifies 1000 exchanges, and `ibv_ud_pingpong` and
`ibv_rc_pingpong -e` (completion events) pass.  A send from the local
DMA key fails with a local protection error.  Killing a process in the
middle of `ib_write_bw` leaves nothing behind, and Lustre over o2ib on
the same devices is unaffected.

### Correctness

- lnet_selftest with `check=full` in both directions: no errors.
- A 256 MB file written on one client and read on the other over o2ib:
  checksums match.
- Suites on the `o2ib` shape (Lustre 2.17.90, rocky9, Sookie, 2026-12-23):

  | Suite | Pass | Fail | Skip |
  |---|---|---|---|
  | sanity-lnet | 130 | 0 | 73 |
  | lnet-selftest | 7 | 0 | 0 |
  | sanity | 1127 | 2, and 51f | 52 |
  | recovery-small | 133 | 0 | 9 |
  | replay-single | 182 | 0 | 18 |
  | sanityn | 266 | 0 | 3 |
  | sanity-sec | 119 | 0 | 27 |
  | conf-sanity | 252 | 11 | 32 |

  sanity 0d and 255e fail on tcp too. 51f ran the 1536 MiB client out of
  memory; it passes with the memory floor clusters have since. conf-sanity
  153b needs tcp. 73c and 73e ran the server out of memory, and the other
  eight failures (73d, 73f, 73m, 74, 75, 76a to 76c) came after a panic in
  the same job, which did not finish 76d or reach 77 (SKIPPED_TESTS.md).
  The 16 replay-single subtests that need 3 or 4 MDTs passed on the same
  shape with `mdts=4`.
- `sanity` on a three-node o2ib cluster: 396 passed, 3 failed from the
  cluster's shape (small OSTs, too few MDTs), none from the transport.
- Guest reboot (the device is reset under a running QEMU) and VM
  restart: the daemon drops the old state and re-initializes, and o2ib
  connections come back.

### Benchmark scripts

`shmrdma/bench/bench-matrix.sh A B OUT LABEL TRANSPORT...` runs the
LNet selftest matrix between two VMs (`shm`, `rxe`, `tcp`, `lo`,
`snet`), `lustre-bench.sh` the Lustre reads, `tables.py` turns the CSVs
into the tables above, and `shmrdma/tools/memcpy_bw.c` measures the
host's copy ceiling.
