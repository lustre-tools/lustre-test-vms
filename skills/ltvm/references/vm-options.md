# Options for one VM: disks, timewarp, NUMA, NICs, kernel arguments, timing

## Disks

`--disk-size` sizes the MDT/OST scratch disks; `--root-size` sizes the
VM's own OS disk (default 8G). Both are fixed at create time, so a VM
that needs room for a debug build or a vmcore wants `--root-size 20G`
when it is created, not after.

Use `ltvm create co1-pcc --mdt-disks 0 --ost-disks 0 --nvme 8G` to
give the guest `/dev/nvme0n1` for a client-side cache such as PCC.
Repeat `--nvme SIZE` for more local drives. `--disk-dir`,
`--disk-cache` and `--disk-prealloc` apply to NVMe drives too.

The MDT/OST disks are sparse files in the VM directory, which QEMU
opens through the host page cache. To measure a real host device (an
HDD, say), put them on it and take the cache out:

```bash
ltvm create co1-hdd --disk-dir /mnt/hdd/ltvm --disk-cache none --disk-prealloc
```

`--disk-dir` must be an absolute directory that already exists;
`--disk-cache` is passed to QEMU as `cache=` on the root overlay and the
data and NVMe disks (none, writeback, writethrough, directsync, unsafe).
Unset is `unsafe`, or `[storage] disk_cache` in /etc/ltvm.conf: guest
flushes then cost no host fsync, and only a host crash can lose data,
which a disposable VM can afford. A failover pair's shared disks are
always `none`. `--disk-prealloc` allocates the files up front (falloc, or
`--disk-prealloc=full` to write them out) and stops the guest's discards
from punching holes back in them. `cluster create` takes all three for
every node. `--disk-cache` alone can change later, with `ltvm vm set
<name> --disk-cache MODE` (or `default`) on the stopped VM. A VM made
with these needs an ltvm that knows them to start it: an older one looks
for the disks in the wrong place.

## vCPUs and memory

vCPUs and memory can change later without recreating the VM: stop it,
then `ltvm vm set <name> --vcpus 2 --mem 4096`, and the new size applies
at the next start. Use it to shrink idle VMs on a crowded host rather
than destroying them. How big a VM the host has room for:
host-room.md.

## Timewarp

Timewarp skips a guest's idle time, so a mount, a `sleep` or a suite that
mostly waits for timers ends much sooner (recovery-small is 94% idle).
Turn it on when you create the VM, and use the VM as usual:

```bash
ltvm create co1-clock rocky9 --timewarp --mdt-disks 2 --ost-disks 3
ltvm deploy-lustre co1-clock --lustre-tree <tree> --mount
ltvm suite run co1-clock recovery-small --wait
ltvm vm exec co1-clock 'sleep 60; lctl dl'          # about 2 seconds
ltvm vm timewarp co1-clock off                      # or on, at any time
ltvm vm exec --no-timewarp co1-clock 'fio ...'      # for one command
```

- `deploy-lustre --mount`, `llmount`, `llumount`, `vm exec` and `suite run`
  follow the VM's setting. `--timewarp` and `--no-timewarp` on one of them
  win over it. Put them before the VM's name in `vm exec`.
- `suite queue`, `suite flake` and `bisect` make VMs of their own and need
  `--timewarp` themselves.
- Any single VM can be turned on later (`ltvm vm timewarp NAME on`), unless
  it was created with `--no-timewarp`, by an older ltvm, or where the target
  or the host does not allow it. The command says why: create it again.
- **One VM only.** Each node's clock would be skipped by itself, and Lustre
  between them sees timeouts and evictions. Clusters, their nodes, shared
  disks and NVMe PI are refused. Mind the warning that Lustre talks to
  another machine.
- **Times taken in the guest are not real.** Turn it off for dd, fio and
  every timing run. The line `timewarp: ... skipped` on stderr says that
  a command used it.
- The guest's date stays ahead until Lustre is unloaded (`llumount`, or the
  next deploy or mount).
- An open ssh session to the VM stops the speedup.
- Something piped into `vm exec` runs on ordinary time.
- A command that keeps the guest busy gains nothing.

Supported targets, and how a hung test is kept from skipping for ever:
suite-queue.md, "Skipping idle time". How it works: docs/TIMEWARP.md.

## Timing runs

`--no-ksm` keeps one VM's memory out of the host's page merging (KSM).
Use it for timing runs: on a host with KSM on, a guest that writes a
merged page waits for a host page fault, and a test that fills a lot of
fresh memory takes several times longer at random (a 0.3 s read became
2.6 s). It is per VM, so nobody needs to pause KSM on the host, which
other sessions and `[memory] overcommit` rely on. It costs host memory:
the VM needs room for its full `--mem` to start and after five minutes
counts at the average without KSM, 0.72 of it (under `reserved` packing,
at overcommit times its size, as if overcommit were off for it), so use
it only on the VMs being timed. It works on `create` and `cluster create`
(every node), `ltvm list` marks the VM `no-ksm`, and `ltvm vm set <name>
--ksm on|off` changes it on the stopped VM:

```bash
ltvm create co1-timing --no-ksm
ltvm cluster create co1 mgs+mds:co1-mds:1 oss:co1-oss:2 client:co1-c --no-ksm
ltvm stop co1-timing && ltvm vm set co1-timing --ksm on && ltvm start co1-timing
```

On a bare-metal Linux host with more than one L3 cache (an AMD EPYC,
for one), each VM's QEMU runs on the CPUs of one L3 group, the one with
the fewest bound vCPUs, so the vCPUs keep their cache: on Sookie it cut
host CPU 9%. Nothing to do; the start prints the group and `ltvm list`
shows `l3=<cpus>`. A VM with more vCPUs than a group has CPUs, a `--pin`
VM (each vCPU on a host core of its own), and any VM on macOS, a cloud VM
or WSL2's native backend are left alone.
`--no-l3-bind` (or `ltvm vm set <name> --l3-bind off` on the stopped
VM) turns it off for one VM, for example to compare a race with and
without it; `[host] l3_bind = off` in /etc/ltvm.conf is the admin's
switch for the host.

Every VM has a virtio-balloon with free page reporting (on a Mac, with
ltvm's own QEMU only), so memory the guest frees goes back to the host
within seconds instead of staying with the VM. The guest keeps all of its `--mem`; nothing to do. A guest
running tests frees little (it keeps its page cache), so on a host with
KSM on it makes no room for more VMs; with KSM off it saves about a
tenth. It can be turned off per VM with `--no-page-reporting` (`ltvm vm
set <name> --page-reporting off` on a stopped VM), or for the host with
`[memory] page_reporting = off` in `/etc/ltvm.conf`.

Guest reclaim, also on by default, has the guest report smaller free
blocks and zero the pages it frees (`init_on_free=1`), which cuts what a
test guest holds on a KSM host by about 40% (a 2 GiB VM held 27% of
`--mem` against 47%). Turn it off with `--no-guest-reclaim` (`ltvm vm
set <name> --guest-reclaim off`) or `[memory] guest_reclaim = off`, for
timing work that must not pay for zeroing freed pages.

`--no-init-on-free` (`ltvm vm set <name> --init-on-free off`, on a stopped
VM) leaves out the zeroing alone. On a host with KSM a 4 GiB VM then boots
in about 4 s instead of 11 to 13, so it helps when you expect to reboot it
over and over. Do not use it otherwise: the VM holds more of the host's
memory for as long as it runs. Without KSM, or with `--no-ksm`, the VM
boots without the zeroing anyway.

## NUMA nodes

`--numa-nodes N` gives the guest N simulated NUMA nodes, for testing
Lustre CPTs (`cpu_npartitions`, `cpu_pattern`): the vCPUs, which N must
divide, and the memory are split evenly, one socket per node. Unlike the
disks it can change later, with `ltvm vm set <name> --numa-nodes N` on
the stopped VM (0 for none):

```bash
ltvm create co1-numa --vcpus 4 --mem 4096 --numa-nodes 4
ssh co1-numa numactl -H
```

The distances between nodes default to QEMU's 10 local, 20 remote.
`--numa-dist` sets a real table (rows split by `;`, may be asymmetric),
and `--numa-dist-file` reads one from saved `numactl -H` output, so a
customer's machine pastes straight in. `vm set` changes it later, and
`--numa-dist default` goes back to 10/20:

```bash
ltvm create co1-numa --vcpus 4 --mem 4096 --numa-nodes 2 \
    --numa-dist '10,21;21,10'
ltvm create co1-six --vcpus 6 --mem 6144 --numa-nodes 6 \
    --numa-dist-file customer-numactl.txt
```

An extra NIC can sit on one of those nodes, so LNet sees device NUMA
locality (`dev cpt` in `lnetctl net show -v`) the way it does on a
multi-socket server. `node=N` goes after the NIC type; it needs an image
built after the option was added, and `create` warns when the node did
not take:

```bash
ltvm create co1-numa --vcpus 4 --mem 4096 --numa-nodes 2 \
    --nic tcp:node=0 --nic tcp:node=1
ssh co1-numa cat /sys/class/net/eth1/device/../numa_node
```

The guest kernel logs "[Firmware Bug]: Overriding NUMA node" and is
tainted (W) when the node is set; that is expected.

## NIC speed

Every virtio NIC advertises 100 Gb/s (`ethtool eth0`), so socklnd
auto-tunes `conns_per_peer` to 4 as on a real 100G node rather than the
1 it uses for a NIC with no speed. `--nic tcp:speed=MBPS` and
`--eth0-speed MBPS` change it; `0` or `none` advertises nothing, which
is what upstream CI's VMs do (sanity-lnet test_291 expects that).
Other NIC types (RDMA, shared memory, IPv6, the host's own network) are
in networks.md and multi-host.md.

## Kernel arguments and debugging

`--kernel-args` adds kernel boot parameters, also fixed at create time.
Only the `rocky10-kasan` target's kernel has KASAN (and UBSAN); it is
slower, and its VMs default to 6 GB. The other kernels build in SLUB
debugging (and the Rocky ones page owner tracking), off until booted
with them:

```bash
ltvm create co1-single --kernel-args 'slub_debug=FZPU page_owner=on'
```

`slub_debug=FZPU` turns on sanity checks, red zones, poisoning and
allocation tracking in every slab cache. A use-after-free or overrun in
Lustre code is then reported when the object is freed or reused, with
its allocation and free stacks, rather than surfacing as unrelated
corruption.

Kernels built with the shared overlay also carry more debug facilities
that stay off until enabled: fault injection (failslab,
fail_page_alloc, fail_make_request, fail_function via debugfs),
`kmemleak=on`, `debug_pagealloc=on`, the `jbd2_debug` parameter, and the
dm-dust/dm-delay targets (`targets/common/kernel-config.overlay`). They
also have BTF, so bpftrace scripts can dereference kernel and Lustre
structs with no headers; the multi-gen LRU, on at boot as in the
distro kernels (`/sys/kernel/mm/lru_gen/enabled` switches it); the
function tracers, hung task and lockup reports, and netem. Rocky 8's
4.18 has no multi-gen LRU, and its modules (Lustre's included) carry
no BTF.

ltvm refuses `root=`, `console=` and `fc_*`, which it sets itself.
`cluster create` takes the same flag for every node.
