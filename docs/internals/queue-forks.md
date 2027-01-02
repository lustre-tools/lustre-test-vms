# The suite queue: forking workers from templates

Read this before changing `queue_forks.py`, `suite_fork.py`,
`vm_fork.py`, `fork_net.py`, `fork_cache.py`, `fork_idle.py`, or
`--no-fork`.  How `ltvm create` and `cluster create` start VMs from a saved
boot is in [saved-boots.md](saved-boots.md).

## When a queue forks

A new queue forks eligible jobs from mounted templates. On a cold cache,
a job waits for its template. Template builders count against the same
VM and cluster limits as workers. The queue probes QEMU once and reports
which jobs skip mounted templates in one note. Those clusters use the
same boot sharing rules as `cluster create`, including for ZFS. Template
builders and snapshot jobs boot independently. `--no-fork` disables
both mounted templates and boot sharing. The queue still accepts
`--fork` for compatibility. Resume uses the saved
setting, so queues written before this default keep their original
behavior. An explicit `--no-fork` on resume turns off forking for
pending jobs. Timewarp jobs fork as well: the template is mounted in
ordinary time and each worker loads its own clock module. Both kinds of
job use the same templates, except on a host with `[host] tick = periodic`,
where the create options in the template key keep them apart.

## What removes a template

- A queue removes stale ones as it plans its forks, and the least
  recently used idle ones when the cache is over its limit or a machine
  needs the disk.
- That stops with the last queue, which left 64 GB on one host and 29 GB
  on it two days later.  So each queue starts a waiter as it ends
  (`python -m ltvm_pkg.fork_idle CACHE`, detached).  It removes a
  template `LTVM_FORK_CACHE_IDLE` minutes (15) after its last fork and
  exits when none are left.  One waiter serves all of a user's queues.
- Not as soon as the queue ends: the next queue on the same build would
  make them again, at about 100 s each (the median of 63).
- A template that a queue holds or a VM runs from stays; the waiter looks
  again every 2 minutes.  A queue whose next job of a shape comes more
  than 15 minutes after the last one can have to build that template
  again.

## Hosts and macOS

A host forks guests of its own arch (`suite_fork.host_arch`): x86_64 or
aarch64 under KVM on Linux, aarch64 on an Apple silicon Mac, for
clusters as for single VMs. On macOS:

- HVF maps the template's RAM file copy-on-write, so ltvm's QEMU needs
  no patch for it and `host_problem` checks only that a machine starts.
- A guest with `virtualization=on` hung in 5 of 9 restores, so
  `accel_options` leaves it out when the VM has `fork_ram`.
- Saving the GIC's state calls Objective-C in the process `-daemonize`
  forked, which macOS aborts, so `qemu_run._qemu_env` sets
  `OBJC_DISABLE_INITIALIZE_FORK_SAFETY`, for every QEMU there since any
  may be snapshotted.
- There is no PSS, so every budget is the guest's whole `-m`. That is
  also what a fork comes to hold: 1.8 GB of 1792 MiB a minute into
  recovery-small.
- Disks are copied with `cp -c`, an APFS clone.
- Shared RAM is a POSIX shared memory object that QEMU makes and no
  path names, so ltvm cannot copy the template's RAM into it (below).
  Template and forks both have such RAM, and it goes through the saved
  device state: `x-ignore-shared` leaves out only the RAM in a file.
  The template has no RAM file, and `devices.state` holds what the guest
  had touched.

## Which jobs can fork

A job's VMs decide whether it can fork (`suite_fork.job_problem`), not
what its suite does: in an ordinary run auster also mounts Lustre
before the suite starts, and a suite that formats, reboots or power
cycles nodes (conf-sanity, `FAILURE_MODE=HARD`) does so on the fork's
own disks, inside the same QEMU. `_ORDINARY_TESTS` lists the subtests
that a fork's timing breaks, with why.

A template with simulated NUMA nodes (`numa=N`) has one RAM file too.
Each node's backend maps its part of it, at an `offset`. `ltvm create`
makes the file, since QEMU would make it as big as the first node.

## The network of a cluster fork

The nodes of a cluster fork talk through a network of their own
([ltvm_pkg/fork_net.py](../../ltvm_pkg/fork_net.py)): a socket in
`sockets/.fn-*/` that each QEMU's stream netdev connects to, and
forknet, the switch behind it: a `shmrdmad -f SOCKET` of the network's
own, which runs nothing else unless the nodes share their RAM (below).
Without a C compiler or a cached build, clusters get ordinary VMs
(`fork_net.problem`); single VMs fork without it, unless their RAM is
shared.  `forknet.c` is one of shmrdmad's sources, so a change to it
moves the key of every shared RAM template.

- The network lasts while the launcher or a node holds a connection.  It
  is two processes, one of which only waits for the other to end, however
  it does, and removes the directory.  Its pid is the one in the pid
  file.  The directory stays locked until then.
- The switch
  ([shmrdma/daemon/forknet.c](../../shmrdma/daemon/forknet.c)) has one
  thread and shares its address table (`ether.h`) with shmnet's, not its
  forwarding: shmnet copies from guest to guest, forknet from socket to
  socket.  The two are separate segments.
- On shmnet a port that uses a MAC keeps it from others for 3 s.  Here a
  MAC moves at once: only the nodes of one cluster are on the network,
  and a test may move an address between two that run.
- The socket's name says what each frame starts with: `s`, the Ethernet
  header; `v`, a `struct virtio_net_hdr_v1` (`fork_net.has_vnet_hdr`).
  The header lets the guests use TSO and leave checksums out.  The nodes
  get it where the installed QEMU has ltvm's `vnet-hdr` option
  (`scripts/qemu/0002-*.patch`; `suite_fork._has_vnet_hdr` looks for its
  name in the binary).
- A template's saved device state has the negotiated offloads, so its
  forks' networks must be of the same kind, and the option is in the
  template's key.
- QEMU drops a segment over the MTU for a NIC that does not accept TSO
  (`ethtool -K eth1 rx-gro-hw off`, XDP) and warns once in the VM's log.
- A node that does not read loses whole frames once 4 MiB wait for it,
  and holds up no other.  A frame may be as long as QEMU's
  `NET_BUFSIZE`; QEMU closes its socket on a longer one.
- The network of an ltvm from before the two were one program runs
  `python -m ltvm_pkg.fork_net DIR` at its end when it has a shmrdmad.
  Networks keep running across an `ltvm update`, so that command line
  must stay valid.

## Shared RAM: shmrdma and shmnet

A VM created with `--shmrdma`, `--nic shmrdma` or `--nic shmnet` forks
with shared RAM, which shmrdmad needs. The network's own shmrdmad serves
those devices too, with its sockets in the `.fn-*` directory
(`shmrdma.fork_daemon`), since all forks of a template have the same
addresses. So they end with the network, and a crash of that process
takes the nodes' private segment with it. On Linux QEMU starts paused on
an empty memfd, and the template's RAM is copied into it after memory
admission, before the device state loads. Such a VM counts at its whole
`mem`, not the measured PSS. NICs off the daemon's switch, or with a
subnet, node or socket of their own, still use ordinary VMs.

- In a cluster fork the private segment is eth1 and extra NICs start at
  eth2 (`VMInfo.first_extra_nic`).
- A single fork has no private segment, and a NIC on one would move the
  PCI addresses of the devices after it. Its network, `.fn-NAME`, is
  there for the shmrdmad alone, and its QEMU inherits the lease that
  keeps it up (`fork_net.own`). The template's QEMU does the same.
- A single fork keeps the MAC addresses of its template, since the saved
  RDMA device has GIDs made of them.

## What shares a template

Jobs of every suite share a template when their shape, mount environment
and `--short-timeouts` agree (`suite_fork.group`, `inputs`): the
template's mount is auster's own, made before any suite runs, and the
suite's setup, `MOUNT_2` and SLOW come from the forked job.
A run on a forked or kept mount also gets the variables auster's setup
exported when it mounted (`suite_run.MOUNT_EXPORTS`), since a suite
inherits them: without `ost2_FSTRIM` its first start of ost2 trims it,
which hid a race in conf-sanity 71a.

### Base templates

Single VM shapes with one to three jobs each (`BASE_MAX_JOBS`) fork an
unmounted base template instead (`suite_fork.use_bases`), when at least
two such shapes have the same node. It has the disks of every shape
(`suite_shape.base_spec`). They are blank and of one size, so a shape
takes the first of them and its targets have the device names of an
ordinary VM. The rest are the fork's `spare_disks`; a shape with bigger
disks grows them all. Each job writes its own `cfg/local.sh` and
mounts, as on a new VM, which takes about 20 s longer than a mounted
fork, where a mounted template takes about a minute to build.

## Clusters

The nodes of a cluster fork are let through as one, all of them or none
(`vm_launch.launch_together`), so clusters come up side by side and none
waits for memory with half of its nodes up.
Admission wants the PSS of every running fork, about 30 ms each on a
busy host, so `launch_together` reads them before it takes the lock
(`mem_packing.recent_pss_mb`).

### Failover pairs

A failover pair forks too.  Two QEMUs cannot write one qcow2, so its
disks are sparse raw copies of the frozen ones, a few MiB each, not
overlays; both nodes attach the same files.  The test framework makes
failover NIDs of `hostname -I`, whose first address on a cluster fork is
the management one, where LNet does not listen, so the template of a
failover shape hides it (`vm_fork.hide_management_address`).  mmp 1 and
5 passed on such a fork 2026-12-22, each node's kernel naming the other
in its MMP failure, and conf-sanity 124 failed mds2 over to the partner.
Shapes with extra LNet NICs still get ordinary VMs.

## Stale templates

A template is used only while a deploy would neither rebuild nor
refresh its staging (`suite_fork._staging`, on deploy's own
`staging_is_fresh` and `needs_refresh`). Otherwise the key is stale and
matches no template, and the template builder's deploy brings the staging
up to date. The check runs once per tree in a planning pass and again
before each fork. A job whose tree was edited after the plan gets an
ordinary VM, as does a group whose staging is still stale after one
template build.
