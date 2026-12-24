# The whpx backend: Windows QEMU from WSL2

On a Windows machine ltvm runs in WSL2, and its guests are normally
KVM guests nested inside the WSL virtual machine.  Nesting is slow at
what Lustre tests do most: process creation, page faults, small I/O.
With `--backend whpx` a guest runs instead as a Windows QEMU process
on the Windows Hypervisor Platform, one level down.  ltvm itself, the
build containers and every command stay in WSL.

This backend is experimental.  No CI job runs a Windows guest, so a
change to ltvm can break it without a test failing.  It is checked by
hand on one Windows 11 machine.  Report problems to Patrick.

On the machine it was developed on (i7-14700KF, rocky9 guests, 2 vCPUs
and 2 GB each), sanity tests 1 to 33 across a two node cluster took
559 s on whpx and 1312 s on nested KVM, and creating 20,000 files took
12 s and 31 s.  [Performance against nested KVM](#performance-against-nested-kvm)
has the rest, including where whpx is slower.

## When to use it

The backend is chosen per VM or cluster with `--backend whpx`.  The
default is nested KVM, and both kinds can run on one host at once.

Use whpx when the time one VM or one small cluster takes is what
matters:

- Developing on a Windows machine: one VM or a cluster of a few
  nodes, running sanity or a single test over and over.  This is
  where the twofold gain shows.
- A test run on a few machines where Windows has RAM to spare, about
  the VM's size plus 300 MiB for each.

Stay on nested KVM when:

- The goal is the most tests per hour from the whole host.  The suite
  queue forks nested KVM guests from a template and KSM shares their
  pages, so many more of them fit in the same RAM.  whpx guests are
  never forked and share no pages.  How the two compare in tests per
  hour on one host has not been measured.
- The work restores memory snapshots in a loop.  A restore takes about
  4.4 s on whpx against 1.5 s.
- A guest with shmrdma or shmnet NICs, or `--ost-pi`, needs a memory
  snapshot.  whpx refuses it.
- A host PCI device is passed through to the guest.
- The run is mostly large sequential I/O.  whpx is no faster there.
- The result must not depend on an experimental backend.  No CI job
  runs a whpx guest.

[Performance against nested KVM](#performance-against-nested-kvm) has
the numbers and [Current limits](#current-limits) the full list of
what is missing.

## Setting it up

1. WSL must use mirrored networking, where WSL and Windows share
   127.0.0.1.  In `%UserProfile%\.wslconfig`:

   ```
   [wsl2]
   networkingMode=mirrored
   ```

   then `wsl --shutdown`.  `wslinfo --networking-mode` prints the mode.

   In NAT mode, WSL's 127.0.0.1 reaches WSL listeners. The mutual TLS
   QMP monitor and crash watcher still listen on Windows 127.0.0.1, so
   WSL cannot reach them. The interop pipe relay connects through its
   Windows helper. Start and doctor report unsupported networking modes
   when `wslinfo` can read them.
2. The first WHPX VM fetches ltvm's Windows QEMU bundle into
   `<store>/qemu-<version>` and checks the SHA256 pinned in `whpx.py`.
   Bundle `11.2.0-6` includes the x86_64 and aarch64 system emulators,
   snapshots, shared memory devices, nesting controls, preferred NUMA
   placement, file-backed RAM, Windows file I/O changes and freeze
   failover. Set `qemu_url` to a mirror or `file:///` URL for the same
   archive. A local build can be selected by setting `qemu` to its
   directory. It must carry the required markers and a build ID in
   `LTVM-QEMU`, both emulators, and `shmrdmad.exe`. QEMU needs GnuTLS
   for the monitors. WSL needs `openssl` to create launch credentials.
3. Tell ltvm where things are, in `/etc/ltvm.conf` or the environment
   (`sudo` drops the environment, and cluster nodes are created under
   it, so prefer the file):

   | `[whpx]` key | Environment | Default | |
   |---|---|---|---|
   | `store` | `LTVM_WHPX_STORE` | `/mnt/c/ltvm` | where the guests' disks and ltvm's QEMU live; must be on a Windows drive |
   | `qemu` | `LTVM_WHPX_QEMU` | (ltvm's own) | directory containing the Windows QEMU executables and feature marker |
   | `qemu_url` | `LTVM_WHPX_QEMU_URL` | the GitHub release | where to fetch ltvm's QEMU from: a mirror, or `file:///path` |
   | `commit_check` | `LTVM_WHPX_COMMIT_CHECK` | `on` | `off` skips Windows memory admission |
   | `commit_reserve_mb` | `LTVM_WHPX_COMMIT_RESERVE_MB` | 2048 | Windows commit to keep free, in MiB |
   | `ram_dir` | `LTVM_WHPX_RAM_DIR` | empty | Existing directory on an uncompressed local NTFS volume for temporary guest RAM files |
   | `available_reserve_mb` | `LTVM_WHPX_AVAILABLE_RESERVE_MB` | 1024 | Windows physical memory to keep available, in MiB |
   | `accel_options` | `LTVM_WHPX_ACCEL_OPTIONS` | (empty) | extra WHPX accelerator options, such as `hyperv=off` |
   | `default` | `LTVM_BACKEND` | (native) | `whpx` makes it the default for new VMs |
   | `pin` | `LTVM_WHPX_PIN` | `auto` | `off` disables automatic preference for fast cores |
   | `switch_port` | `LTVM_WHPX_SWITCH_PORT` | 44900 | loopback port for the switch's authenticated WSL uplink |
   | `qmp_base` | `LTVM_WHPX_QMP_BASE` | 44000 | a VM's QMP port is this plus the last octet of its address |

4. `ltvm create co1-single --backend whpx`, or `ltvm cluster create
   ... --backend whpx`.  `--backend native` overrides a site default.
   whpx and native VMs run side by side and reach each other.

`ltvm doctor` reports what is missing on a host that has whpx VMs or
makes them by default.  The usual `sudo ltvm install` is still needed:
the bridge, dnsmasq and ssh setup are shared with native VMs.

## How it works

- **QEMU** is started through WSL interop.  A Windows program started
  from WSL has a Linux-side process named like it, with its command
  line in /proc, and killing that process ends the Windows one.  That
  PID is used by `ltvm list`, `stop` and `destroy`. A temporary PID
  file supplies the Windows PID for affinity and working set reporting.
- **Disks.**  A Windows QEMU opens Windows files, so a whpx VM's root
  overlay and data disks are in the store (`<store>/overlays`), not in
  `/opt/qemu-vms/overlays`.  The first VM on a base image copies the
  image into `<store>/images` as qcow2 (a raw image is sparse and a
  plain NTFS file is not), and the first start on a kernel copies it
  to `<store>/kernels`.  Each copy is named for the source's size and
  mtime, so a rebuilt image gets a new copy.  `ltvm destroy` of a
  whpx VM removes the copies nothing uses any more: an image copy no
  overlay in the store names, a kernel copy no whpx VM boots, and an
  older release of ltvm's QEMU once no whpx VM runs. A host-wide
  `ltvm clean` previews the same unused copies and their sizes.
  `ltvm clean --apply` deletes them. A copy used
  within the last hour is kept, so a create in progress keeps its
  image.  `ltvm doctor` names disks in the store that belong to no VM.
- **Data disks and NVMe.** With `--disk-prealloc=falloc`, ltvm extends
  nonsparse NTFS files and checks their allocation. `--disk-prealloc=full`
  writes and flushes zeros. The guest's discards leave the disks
  allocated in both modes. `--ost-pi` uses qcow2 with extended L2
  entries to track unwritten sectors even with `--disk-prealloc`.
  ltvm uses Linux `qemu-img` to create those images on NTFS. Recreate
  WHPX PI VMs that were made with raw disks.
  `--disk-cache none` and `directsync` on the root disk require the
  Windows QEMU build with `direct-file-io`. Windows QEMU needs aligned
  I/O buffers when it bypasses the host page cache.
  Builds with `win32-file-vector-io` transfer each threaded block
  request with one Windows file I/O call. Builds with
  `win32-file-sparse-zeroes` can discard and zero ranges of sparse
  raw disks through NTFS. Zero writes can reclaim runs containing an
  aligned 64 KiB allocation unit. Smaller writes and writes that must
  preserve allocation still write the data. Sparse data disks use
  `discard=unmap,detect-zeroes=unmap`. Preallocated data disks use
  `discard=ignore,detect-zeroes=off` to preserve their allocation.
- **Shared data disks.**  A failover partner (`--failover`,
  `--disks-from`) opens its primary's disks in the store, with the
  host cache bypassed as for native VMs.  Both must be whpx VMs.
  `cluster failover --how freeze` lets guest time advance during its
  QMP stop for the MMP check.
  After takeover, ltvm cold-resets the primary while its vCPUs are
  paused and resumes it once QEMU confirms the reset. This discards
  stale target state while keeping the primary's memory allocation.
  If the reset fails, ltvm stops QEMU and waits for admission to
  start it again. In matched ldiskfs tests on both native KVM and
  WHPX, an in-place thaw let the old primary rewrite both MMP records
  and left both mounts writable. With `--hold`, the primary stays
  paused until failback resets it. Run the first client on a separate
  node so it can drive takeover while the primary is paused.
- **Console.**  The serial console is QEMU's standard output, which
  ltvm points at the VM's usual log, so `ltvm vm console-log` and the
  boot watcher are unchanged.
- **QMP** uses mutual TLS on 127.0.0.1 for both the main monitor and
  the crash dump watcher. Every launch creates fresh credentials in
  the WSL filesystem, readable by the ltvm group. The clients read
  the saved port and credentials from the VM's `.info`. If a live guest
  loses its credential files, stop and start it to generate a fresh set.
  Doctor identifies missing credentials.
- **Network.** Management, TCP and SoftRoCE NICs use a Windows Unix socket
  (QEMU's `-netdev stream`) to `ltvm-vswitch`. The socket ACL grants
  access to the Windows account that starts ltvm. Traffic between
  guests stays in Windows. One tap
  on ltvm's bridge, `ltvm-whpx<switch_port>`, is joined to the switch by
  `ltvm-taprelay`, which puts the guests on the bridge with their
  usual addresses: ssh, DNS and the gateway work as for a native VM.
  Both programs are built on first use, the switch by the C# compiler
  Windows ships and the relay by `cc` with OpenSSL development
  libraries (`libssl-dev` on Ubuntu), into `<store>/bin`; their
  sources are `ltvm_pkg/host-config/whpx/`.  They keep running after
  the last VM stops. Each switch port has its own relay and TAP. The
  relay opens the TAP after it and the switch authenticate with a
  per-switch key kept in WSL. The relay uses Windows interop pipes to
  a helper that connects to the switch over Windows loopback. This
  avoids the throughput limit in the Windows to WSL direction of
  mirrored TCP loopback. If ltvm reports an incompatible helper or old
  guest record, stop the affected guests using the previous ltvm and
  their original store. Stop and remove the obsolete switch and relay
  for their port. Start the guests with this ltvm to build current
  helpers and record the monitor address and credentials.
  The guest announces its IPv4 address at link-up so SSH can proceed
  before the host's next ARP retry.
- **MTU.**  The links have no segmentation offload, so the guests'
  NICs advertise an MTU of 65521.  At 1500 a 300 MB Lustre write took
  three times as long.
- **Fast cores.**  On a CPU with performance and efficiency cores
  Windows puts a windowless QEMU on the efficiency cores, which cost a
  factor of 2.6 on metadata tests.  ltvm pins each QEMU and the switch
  to the cores of the highest efficiency class.

## RDMA and shared-memory NICs

`--nic softroce` adds a virtio-net NIC on `ltvm-vswitch`. The guest
configures RXE at boot and selects LNet `o2ib` on that NIC. A Rocky 9
pair passed `ibv_rc_pingpong` and Lustre sanity tests 1 through 5.
See [SoftRoCE setup](SOFTROCE_SETUP.md) for the verbs test.

The `shmrdma` QEMU feature and its bundled `shmrdmad.exe` enable
`--nic shmnet`, `--nic shmrdma` and `--shmrdma`. For a bundle built
locally, set `[whpx] qemu` to its directory or use `LTVM_WHPX_QEMU`
for a single VM.

```sh
ltvm cluster create co1 rocky9 mgs+mds+oss:co1-s:1:1 client:co1-c \
    --backend whpx --nic shmrdma --image-lustre --mount
```

Substitute `--nic shmnet:net=tcp0` to mount over TCP on the shared-memory switch,
or `--shmrdma` to use RDMA on eth0. The RDMA options require an image
with `shmrdma.ko`. The switch and the Windows daemon's RDMA ports are
local to the ltvm user and QEMU bundle that started the VMs.
See [shmrdma on WHPX](SHMRDMA.md#windows-whpx) for the supported options
and how the data moves.

## CPU placement and NUMA

`--pin` gives each vCPU its own physical core. ltvm reads Windows CPU
sets to group the logical processors into cores. It applies thread
affinity to the Windows thread IDs from QMP before the guest boots.
It moves the other QEMU threads present at startup to the SMT siblings
when available. Later threads can run on any CPU in the VM's process
mask. The fast cores are preferred by default. `--no-pin` overrides
`[host] pin` and leaves the automatic fast-core setting in effect.
`ltvm list` and `PIN_CPUS` report the selected Windows logical CPU
indices. This works on hosts with a single Windows processor group.
ltvm caches Windows CPU topology in the store until WSL restarts.
`--l3-bind` reads the Windows L3 relationships and sets CPU sets on
QEMU's vCPU threads at startup and restore when `--pin` did not get a
placement. It supports caches that span processor groups. `ltvm list`
and `L3_CPUS` report Windows CPU numbers as the processor group times
64 plus the CPU's index within that group. The i7-14700KF has one L3
group shared by its performance and efficiency cores. When the selected
L3 contains enough fast CPUs for the guest, ltvm uses those CPUs.

`--numa-nodes` and `--numa-dist` set the guest topology independently of
host placement. For example, a two-vCPU, 2 GiB guest with
`--numa-nodes 2 --numa-dist '10,31;31,10'` has one vCPU and about 1 GiB
on each node. Check `/sys/devices/system/node/node*/distance` in the
guest.

`--host-node` selects a preferred Windows NUMA node for private and
shared guest RAM. A mapping
can prefer one node. Windows can allocate from another node if memory
on the preferred node runs out. Check QMP `qom-get` for `policy` and
`host-nodes` on `/objects/ram0` or each simulated guest NUMA object.
[Windows NUMA support](https://learn.microsoft.com/en-us/windows/win32/procthread/numa-support)

## ARM guests

On x86 Windows, `--backend whpx` can run an aarch64 guest with the
bundle's `aarch64-tcg` emulator. Use a matching kernel and Lustre image
from a target such as `rocky9-64k`. The VM uses the Windows switch, disks,
monitor and snapshot commands. For example, use
`ltvm create co1-arm rocky9-64k --backend whpx` and then
`ltvm vm llmount co1-arm`. For crash tests use guest SysRq over SSH.

## Nested virtualization

WHPX exposes VMX or SVM when the Windows Hypervisor Platform reports
nesting support and QEMU uses the in-kernel interrupt controller.
Check for `vmx` or `svm` in the guest's `/proc/cpuinfo` and
`/dev/kvm` after loading the matching KVM module. On Windows 11 with
an Intel i7-14700KF, a Rocky 9 WHPX guest booted an inner Linux guest
with `-accel kvm`.

`--disable-nesting` keeps the WHP partition from exposing nested
virtualization. The option is fixed at creation.

## Windows account boundary

Users of one WSL distro can run Windows programs as the same Windows
account through interop. Those users share control of that account's
WHPX processes and its files on Windows drives, including overlays,
data disks and memory snapshots. Different Linux UIDs, store
directories and switch ports still use the same Windows access token.
Windows ACLs that grant this token access apply equally to both users.
Linux permissions on ltvm state and credentials govern Linux-side
access. The shared Windows account can still open Windows files and
stop its Windows QEMU processes directly.

A different unprivileged Windows account can attempt a loopback connection. It
needs this launch's client credential to issue QMP commands, and the
client requires the same launch's trusted server certificate.
Windows account permissions on the WSL distro and its storage
protect the credentials. Keep mutually untrusted users in separate
Windows accounts with separate WSL distributions and stores and the
usual Windows account permissions. Windows administrators can take
control of either account's files and processes. A local process can
still occupy a monitor while it waits for a TLS handshake.

A broker that runs QEMU under the shared interop account inherits
the same boundary. A broker for mutually untrusted Linux users
would need a separate Windows identity for QEMU and the store, a
Linux-side service that authenticates the caller's UID, and a
Windows service endpoint that only that service can reach.

## Memory

A WHPX guest uses Windows memory. The WSL guest budget and packing
apply to native VMs. `ltvm list` shows the Windows host's commit and
available RAM alongside the WHPX guests' configured RAM and working
sets. The JSON summary puts those values in `totals.windows`.

By default, ltvm budgets the guest's configured RAM plus 300 MiB for
Windows commit. A `--p2pmem` BAR adds its size to that budget. Use
`ram_dir` to back guest RAM with a temporary writable file per memory region. ltvm then
budgets RAM against free space on that volume and keeps the QEMU
startup and BAR charges in commit. This works with ordinary RAM and
the RAM sections shared with shmnet and shmrdma. The files occupy
about the configured RAM size even for an idle guest. Windows deletes
them after QEMU unmaps the RAM and closes the backing file. Use a
directory on a fast local volume and account for paging I/O and guest
memory data on that volume.

File-backed RAM lowers commit use. A busy guest still needs physical
RAM. Under Windows memory pressure, the file-backed tests added several
GiB of host disk writes per minute compared with paired defaults. The
host counters include other writes to that volume. Snapshot saves can
take longer because QEMU reads guest memory from the mapping.
Use file-backed RAM when commit is the limit and physical RAM is available.

Both modes check measured free Windows commit and available physical
RAM. A cluster checks the combined startup budget, and each node
rechecks under the host launch lock. Use `--wait` with `create` or
`start` when the reserve can recover. Depending on WSL and other host
activity, the available-RAM reserve can bind first.
With `ram_dir`, admission budgets the configured guest RAM size as
resident physical memory in addition to the reserve. A mounted 1 GiB
server occupied 975 MiB of working set in the measured setup. A BAR
that uses private memory adds its size to this budget.

The virtio balloon reports free pages to ltvm's QEMU, which can trim
the working set from both the QEMU and daemon views. Pagefile-backed
RAM keeps its commit charge after reporting. With `ram_dir` the file
already backs those pages, so reporting is for physical reclamation.
`--guest-reclaim` lets compatible guest kernels report blocks as
small as 32 KiB.

Use `ltvm vm set NAME --live --mem 768` to request a 768 MiB balloon
target on a running WHPX guest that has the reporting balloon. Use
the configured boot size to deflate it again. The target is
asynchronous and may be adjusted by the guest's out-of-memory
handling. ltvm keeps the boot size for admission. Stop the VM and
use `ltvm vm set NAME --mem 768` for a persistent change. Growing
beyond the boot size requires a restart.

Windows page combining and memory compression can affect resident
pages. Budget commit without either saving. A Windows writable
copy-on-write view charges its full length even before a write.
Native Linux KSM can merge identical guest RAM across processes.

Size the Windows page file for observed peak commit plus the reserve.
Use a system-managed page file on a volume with room to grow, or set
a minimum that provides the required commit before starting guests.
On a 32 GiB host used mainly for WHPX, setting `[wsl2] memory` in
`.wslconfig` to `12GB` or `16GB` instead of `24GB` leaves physical RAM
for more Windows guests. Choose the cap from WSL's peak build and
native-VM use. A smaller WSL cap also lowers the native VM budget.
[Windows page file sizing](https://learn.microsoft.com/windows/client-management/introduction-page-file)
and [WSL configuration](https://learn.microsoft.com/windows/wsl/wsl-config).

Give WHPX guests at least 2 GiB for timed metadata tests. For example,
in `ost-pools` test 18, the WHPX guest created about 42,000 files in 17
seconds, compared with roughly 5,500 to 8,100 over 15 seconds in nested
KVM. That extra work exhausted the 1 GiB WHPX guest. The unmodified
test passed at 2 GiB, and a control that capped creates passed at 1 GiB.

## Multiple users

Users sharing one trusted Windows account can share the switch and
relay for a host bridge. The relay belongs to the user who started it.
Separate Windows accounts running WHPX concurrently need their own
stores, switch ports and nonoverlapping QMP port ranges. Linux users
need the usual ltvm permissions for VM state. Windows ACLs govern QEMU's
file access. New VMs save their store path and QMP port in ltvm state.
Older VMs continue to use the configured defaults.

## PCI devices and peer-to-peer memory

`--p2pmem 64M` gives the guest an emulated PCI memory BAR backed by
private QEMU RAM. It requires a QEMU build with the `ivshmem-plain`
feature and a guest image with `ltvm_p2pmem.ko`. The driver publishes
`/sys/bus/pci/devices/<bdf>/p2pmem/allocate` for userspace to map. The
standalone device supports `near=auto` and `near=none`. For RDMA,
`shmrdma-regions` gives the daemon a shared mapping of the BAR and
supports placing it next to a selected `shmrdma` device with `near=ethN`.

`--nic passthrough` on WHPX requires a VPCI device backend in QEMU.
Assigning a NIC virtual function also requires an SR-IOV NIC whose
Windows driver provisions VFs. Whole-function assignment requires a
host and firmware that support Hyper-V DDA and a PCI function that
can be dismounted. Microsoft documents this workflow on Windows Server
2016 and later and Azure Local. Windows client editions lack supported DDA.
[Hyper-V DDA](https://learn.microsoft.com/en-us/windows-server/virtualization/hyper-v/plan/plan-for-deploying-devices-using-discrete-device-assignment)
[WHP VPCI resource allocation](https://learn.microsoft.com/en-us/virtualization/api/hypervisor-platform/funcs/whvallocatevpciresource)

Run the nested PCI tests with `BACKEND=whpx`. They put an emulated
`igb` PF and Intel IOMMU in a WHPX outer guest. The outer guest runs
Linux VFIO and KVM, so the tests can exercise VF creation, assignment
to an inner guest, and driver rebind using emulated hardware.

```bash
BACKEND=whpx docs/test-nested-sriov.sh
BACKEND=whpx docs/test-nested-passthrough-e2e.sh
```

The SR-IOV smoke test uses a 1 GiB outer guest. The end-to-end test
uses a 1.5 GiB outer guest to leave room for the inner KVM guest.
The end-to-end test requires a QEMU build with `nested-mmio`.
`INNER_QEMU_TARBALL` and `INNER_RPM_DIR` let the end-to-end test
stage EL9 dependencies from the host when guest package access is slow.

## Memory snapshots

`ltvm vm snapshot --memory`, `ltvm cluster snapshot`, and suite queue
`--snapshots` work with a Windows QEMU whose `LTVM-QEMU` file lists
`snapshot`. Start the VMs with that build before taking a snapshot.
Windows aarch64 guests save RAM and CPU state through TCG.
ltvm enables `snapshot=auto` for WHPX-accelerated x86 guests. The Windows
hypervisor must provide dirty page tracking, partition time control, and VP
state APIs with the in-kernel interrupt controller enabled.
`snapshot=off` in `accel_options` disables the mode.

QEMU saves the stopped guest's x2APIC, CPU registers, MTRRs, XSAVE
state, and VP state used by nested KVM. It preserves Hyper-V partition
reference time, VP run time, hypercall configuration, and per-vCPU
SynIC pages and timers. When WHP offers the guest a performance monitor,
ordinary VMs keep it and memory snapshots are refused. For a VM that
needs snapshots, use `snapshot=on` in `accel_options` to disable the
guest performance monitor and last branch recording. `suite queue
--snapshots` also allows QEMU to disable them on machines that use
snapshots. Restore requires the same Windows QEMU build ID from
`LTVM-QEMU`, accelerator options and crash policy. The [snapshot guide](CLUSTER_SNAPSHOTS.md)
covers disk and cluster consistency, restore, and cleanup.

`ltvm create` records the newest machine type of the Windows QEMU in the
VM's `.info`, as it does for a native VM. Such an x86 VM runs without the
HPET, which QEMU otherwise wakes the host 1000 times a second to run. A
VM made before ltvm recorded the type keeps its old command line, so its
snapshots still restore. Recreate it to get the versioned type.

WHPX uses QEMU's sequential file migration. Snapshots default to
`<store>/snapshots` so QEMU can open the RAM files directly. Set
`LTVM_SNAPSHOT_DIR` to use another directory. On WSL storage, ltvm
copies RAM files from the Windows store after resuming the saved
guest. It copies them back before stopping a guest for restore.
ltvm copies data disks between Windows paths through Windows file
I/O and preserves sparse extents when the Windows version supports it.
Windows commit admission uses a native query with a PowerShell
fallback.

Standalone WHPX P2P memory backed by private RAM can travel with a
snapshot. Ordinary and file-backed RAM can be saved. CPU placement is a host setting reapplied
when QEMU starts. Restore resumes the guest after all nodes have loaded
their state.

## Crashes

By default a whpx guest is dumped from the host, as a native one is:
the watcher holds a second QMP port (the VM's QMP port plus 300), and
on a panic has QEMU write the dump to `<store>/crash`, then moves it
to `/opt/qemu-vms/crash/<vm>/<time>/vmcore`.  A 2 GB guest's dump took
3 seconds.  `--kdump` boots it with in-guest kdump instead, which also
works.  `ltvm vm nmi` panics a guest either way.

## ltvm's QEMU

`ltvm_pkg/host-config/whpx/qemu/` holds the patches and
`build-qemu.sh`, which builds the release tag with them in QEMU's own
Fedora cross-compiling container (podman, about ten minutes) and packs
the zip. The `LTVM-QEMU` file records the feature set and the build ID,
which is the git tree hash of the patched QEMU source. QEMU also
reports that ID in its package version. To ship a
new one, bump `VERSION` or `BUILD` in the script, publish the zip as
the GitHub release `qemu-windows-<version>`, and put the version and
the sha256 the script prints in `whpx.py`.

The loader requires the following feature markers.

| Capability | Required markers |
|---|---|
| Emulation and nesting | `aarch64-tcg`, `nested-virt`, `nested-mmio` |
| Reclaim and crash injection | `ram-discard`, `shmrdma-reclaim`, `nmi` |
| Pause, migration and failover | `pause-clock`, `snapshot`, `snapshot-pmu`, `freeze-failover` |
| P2P and shared memory devices | `ivshmem-plain`, `shmrdma`, `shmrdma-regions`, `shmnet-mq`, `shmrdma-control` |
| Storage and placement | `direct-file-io`, `file-backed-ram`, `win32-numa` |

`win32-file-vector-io` and `win32-file-sparse-zeroes` describe the
packaged Windows storage optimizations.

The downstream patch series follows the same order as the build.
[UPSTREAMING.md](UPSTREAMING.md) says which of them could go to QEMU
upstream.

| Patch | What it does |
|---|---|
| `0001` to `0004` | Return discarded guest RAM, deliver NMI, suspend partition time and enable Windows file migration. |
| `0005` to `0010` | Track dirty RAM, save processor state and Hyper-V time, and report snapshot availability. |
| `0011`, `0017` | Align unbuffered requests, preserve short-read padding and release rejected requests. |
| `0012` to `0014` | Build ivshmem-plain on Windows, add the nesting opt-out and translate MMIO operands for nested guests. |
| `0015`, `0016`, `0019` | Share guest RAM and P2P BARs with the daemon, expose shmrdma and multiqueue shmnet, and track discarded pages. |
| `0018` | Retain PMU state for ordinary guests and let snapshot jobs opt out of it. |
| `0020` | Stop vCPUs with partition time running for failover tests. |
| `0021` to `0023` | Back guest RAM with files, set the preferred NUMA node, and improve Windows block I/O. |

An ordinary QMP pause suspends the guest's Hyper-V clock and timers.
The Linux timewarp module uses the Hyper-V reference TSC page and per-CPU
synthetic timers on Rocky 8.10, Rocky 9, Rocky 10, Debian 13, mainline 7.0
and Ubuntu 26.04 server.

## Performance against nested KVM

A whpx guest is about twice as fast as a nested KVM guest on work made
of many small operations, which is most of a Lustre test run.  It is
no faster on large sequential I/O, and slower to boot, to snapshot and
to restore.

All of this was measured on one machine: i7-14700KF (8 fast cores, 12
slow), 32 GB, Windows 11, WSL2.  Guests were rocky9 with 2 vCPUs and
2 GB, running Lustre master.  The whpx guests were pinned to the fast
cores, as ltvm does by default.

Two node cluster, one server and one client, measured from the client
(2026-12-19):

| Test | Nested KVM | whpx |
|---|---|---|
| sanity 1 to 33 | 1312 s | 559 s |
| Create 20,000 files | 31 s | 12 s |
| Unlink 20,000 files | 9.4 s | 7.2 s |
| 20,000 direct writes of 4k | 27 s | 15 s |
| 20,000 direct reads of 4k | 9.9 s | 5.6 s |
| Write 300 MB, 1M direct | 0.83 s | 0.79 s |
| Read 300 MB, 1M direct | 0.49 s | 0.59 s |

That table used a direct link between the two QEMUs.  Through ltvm's
switch, which is what the backend ships, the small operations were
within noise of it and the 300 MB write took 1.0 to 1.6 s.

A single guest running sanity 1 to 50 took 616 s on whpx and 1245 s on
nested KVM, with the same 268 passes and no failures on both.  Eight
whpx guests at once, each running sanity 1 to 33, finished in 339 to
379 s each, against about 310 s for one alone.

A thread woken by a timer starts sooner on whpx: the median wake was
20 us against 51 us on nested KVM, and no wake in 36,000 took over
1 ms, where 49 did on nested KVM.

Where whpx is slower:

| | Nested KVM | whpx |
|---|---|---|
| Boot to ssh | 5 s | 13 s |
| Memory snapshot, guest paused | 0.2 s | 1.0 s |
| Memory snapshot, restore | 1.5 s | 4.4 s |
| Ping after an idle pause | 0.2 ms | 0.8 ms |

The snapshot rows are a 2 GB guest on 2026-12-22.  Boot and ping were
measured on 2026-12-19 and not again since.

Memory is the other cost.  Windows has no page sharing between guests
that QEMU can use, so whpx guests do not get what KSM saves on Linux;
see [Memory](#memory).

## Current limits

- Host PCI assignment needs QEMU VPCI support and an assignable device.
  The nested VFIO test uses an emulated VF inside the outer guest.
- Memory snapshot migration excludes shmnet, shmrdma and `--ost-pi`.
  The shared-memory daemon owns device state outside QEMU. Windows WHPX
  snapshots also require the WHP capabilities above.
- Suite queues do not fork WHPX machines from a template. They use
  ordinary VMs, also when the QEMU in WSL could fork.
- Windows shared RAM supports up to 24 guest NUMA nodes. External
  shmrdma daemons use Windows named pipes.
- The Windows backend lacks KSM-style guest page sharing. Live ballooning
  stays within the boot-time size. Both RAM modes require Windows physical
  headroom and preflight checks cannot reserve against subsequent host load.
- Guest hardware performance counters need WHP PMU support. When WHP
  reports no PMU, guest `perf stat -e instructions,cycles true` reports
  unsupported events. Snapshot mode disables PMU and LBR because WHP
  does not expose their state for migration. The `.wslconfig`
  `hardwarePerformanceCounters` setting controls the WSL VM's PMU and
  operates independently of a Windows QEMU WHP partition.
- Shared data disks require members on the same backend. Windows guest
  disks and RAM backing files must be available on Windows drives.
- The Windows launcher supports x86_64 and aarch64. Its aarch64 TCG mode
  lacks WHPX acceleration, hardware PMU, nested KVM, x86 NMI, timewarp
  and the WHPX freeze failover command.
- On Windows hosts with multiple processor groups, L3 CPU sets can span
  groups. Per-core `--pin` and automatic fast-core process affinity are
  limited to a single processor group. Preferred NUMA placement has been
  exercised live on a single-node Windows host.
- WSL mirrored networking is required. The Windows account is the access
  boundary for QEMU processes and Windows storage.
