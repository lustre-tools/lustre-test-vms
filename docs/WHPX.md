# The whpx backend: Windows QEMU from WSL2

On a Windows machine ltvm runs in WSL2, and its guests are normally
KVM guests nested inside the WSL virtual machine.  Nesting is slow at
what Lustre tests do most: process creation, page faults, small I/O.
With `--backend whpx` a guest runs instead as a Windows QEMU process
on the Windows Hypervisor Platform, one level down.  ltvm itself, the
build containers and every command stay in WSL.

On the machine it was developed on (i7-14700KF, rocky9 guests, 2 vCPUs
and 2 GB each), sanity tests 1 to 33 across a two node cluster took
559 s on whpx and 1312 s on nested KVM, and creating 20,000 files took
12 s and 31 s.  The measurements are in
`plans/ltvm-whpx/README.md` of the design docs repository.

## Setting it up

1. WSL must use mirrored networking, where WSL and Windows share
   127.0.0.1.  In `%UserProfile%\.wslconfig`:

   ```
   [wsl2]
   networkingMode=mirrored
   ```

   then `wsl --shutdown`.  `wslinfo --networking-mode` prints the mode.
2. QEMU needs no installing.  The first whpx VM downloads ltvm's own
   QEMU for Windows (about 60 MB, checksum pinned in `whpx.py`) into
   `<store>/qemu-<version>`.  It is upstream QEMU plus the patches in
   `ltvm_pkg/host-config/whpx/qemu/`, which let it give guest memory
   back to Windows and deliver an NMI (see "ltvm's QEMU" below).  To
   run another QEMU, name its directory in `[whpx] qemu`; 9.2 is the
   oldest with the `reconnect-ms` option the NICs use, and a stock one
   lacks those two features.  No Windows feature had to be enabled on
   Windows 11.
3. Tell ltvm where things are, in `/etc/ltvm.conf` or the environment
   (`sudo` drops the environment, and cluster nodes are created under
   it, so prefer the file):

   | `[whpx]` key | Environment | Default | |
   |---|---|---|---|
   | `store` | `LTVM_WHPX_STORE` | `/mnt/c/ltvm` | where the guests' disks and ltvm's QEMU live; must be on a Windows drive |
   | `qemu` | `LTVM_WHPX_QEMU` | (ltvm's own) | directory holding another `qemu-system-x86_64.exe` to run |
   | `qemu_url` | `LTVM_WHPX_QEMU_URL` | the GitHub release | where to fetch ltvm's QEMU from: a mirror, or `file:///path` |
   | `commit_check` | `LTVM_WHPX_COMMIT_CHECK` | `on` | `off` skips Windows memory admission |
   | `commit_reserve_mb` | `LTVM_WHPX_COMMIT_RESERVE_MB` | 2048 | Windows commit to keep free, in MiB |
   | `available_reserve_mb` | `LTVM_WHPX_AVAILABLE_RESERVE_MB` | 1024 | Windows physical memory to keep available, in MiB |
   | `accel_options` | `LTVM_WHPX_ACCEL_OPTIONS` | (empty) | extra WHPX accelerator options, such as `hyperv=off` |
   | `default` | `LTVM_BACKEND` | (native) | `whpx` makes it the default for new VMs |
   | `pin` | `LTVM_WHPX_PIN` | `auto` | `off` stops pinning to the fast cores |
   | `switch_port` | `LTVM_WHPX_SWITCH_PORT` | 44900 | the switch's port on 127.0.0.1 |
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
  is the pid ltvm records, so `ltvm list`, `stop` and `destroy` work as
  for a native VM.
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
  allocated in both modes. `--ost-pi` uses sparse qcow2 to identify
  which sectors have no protection tags yet. This requires sparse
  disks, so it cannot be used with `--disk-prealloc`. Recreate WHPX PI
  VMs that were made with raw disks.
  `--disk-cache none` and `directsync` on the root disk require the
  Windows QEMU build with `direct-file-io`. Windows QEMU needs aligned
  I/O buffers when it bypasses the host page cache.
- **Shared data disks.**  A failover partner (`--failover`,
  `--disks-from`) opens its primary's disks in the store, with the
  host cache bypassed as for native VMs.  Both must be whpx VMs.
- **Console.**  The serial console is QEMU's standard output, which
  ltvm points at the VM's usual log, so `ltvm vm console-log` and the
  boot watcher are unchanged.
- **QMP** is TCP on 127.0.0.1 instead of a Unix socket.
  `qmp_execute()` finds the port from the VM's `.info`.
- **Network.**  Every guest NIC is a TCP connection (QEMU's `-netdev
  stream`) to `ltvm-vswitch`, a small learning switch that runs on
  Windows, so traffic between guests does not leave Windows.  One tap
  on ltvm's bridge, `ltvm-whpx0`, is joined to the switch by
  `ltvm-taprelay`, which puts the guests on the bridge with their
  usual addresses: ssh, DNS and the gateway work as for a native VM.
  Both programs are built on first use, the switch by the C# compiler
  Windows ships and the relay by `cc`, into `<store>/bin`; their
  sources are `ltvm_pkg/host-config/whpx/`.  They keep running after
  the last VM stops.  If the switch dies, start any whpx VM and it
  comes back and running guests reconnect by themselves. The guest
  advertises its IPv4 address when the link comes up so pending SSH
  probes can proceed before the host's next ARP retry.
- **MTU.**  The links have no segmentation offload, so the guests'
  NICs advertise an MTU of 65521.  At 1500 a 300 MB Lustre write took
  three times as long.
- **Fast cores.**  On a CPU with performance and efficiency cores
  Windows puts a windowless QEMU on the efficiency cores, which cost a
  factor of 2.6 on metadata tests.  ltvm pins each QEMU and the switch
  to the cores of the highest efficiency class.

## Memory

A WHPX guest uses Windows memory. The WSL guest budget and packing
apply to native VMs. `ltvm list` shows the Windows host's commit and
available RAM alongside the WHPX guests' configured RAM and working
sets. The JSON summary puts those values in `totals.windows`.

Windows charges the guest's whole size plus about 300 MiB of startup
overhead against commit. ltvm checks that charge against available
commit and checks that available physical RAM can cover startup
overhead and the physical reserve. `create` and `start` can wait for
memory using `--wait`. A cluster without `--wait` checks its nodes
together before creating any of them. As on native, individual
starts recheck under the host launch lock.

The virtio balloon reports free pages to ltvm's QEMU, which returns
resident memory to Windows while keeping its commit charge.
`--guest-reclaim` lets compatible guest kernels report blocks as small
as 32 KiB. Every WHPX guest runs without page sharing. The KSM part of
guest reclaim only applies to native Linux QEMU.

## Multiple users

Use the same switch port for all users of a host bridge. The relay
belongs to the user who started it. Linux users need the usual ltvm
permissions for VM state and access to their Windows store. Windows
ACLs govern QEMU's file access. New VMs save their store path and QMP
port in their ltvm state so a caller's overrides do not move an
existing VM. Older VMs continue to use the configured defaults.

The loopback QMP ports for the VM and its crash watcher accept
unauthenticated local clients. Use WHPX on a trusted host. Windows
named pipes would need a broker and ACLs tied to the caller's identity.
With WSL users that share a Windows identity, the broker also needs
per-user access control on the Linux side. Authenticated per-VM
connections or OS-enforced per-user binding rules could provide the
same isolation. A loopback bind alone limits network reach.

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
the zip.  The zip carries `LTVM-QEMU`, a file naming the features the
build has (`ram-discard`, `nmi`, `pause-clock`, `direct-file-io`,
`freeze-failover`). ltvm reads it to check that the selected QEMU
supports the requested feature.  To ship a
new one, bump `VERSION` or `BUILD` in the script, publish the zip as
the GitHub release `qemu-windows-<version>`, and put the version and
the sha256 the script prints in `whpx.py`.

The patches are meant for upstream QEMU:

| Patch | What it does |
|---|---|
| `0001` net/socket | Disables Nagle on a connection QEMU accepts.  ltvm's guests all dial the switch, and QEMU already does this on a connection it makes, so it changes nothing here; it matters to two QEMUs joined directly. |
| `0002` system/physmem | Gives discarded guest RAM back to Windows, which is what page reporting needs. |
| `0003` target/i386/whpx | Delivers an NMI asked for through the monitor. |
| `0030` target/i386/whpx | Freezes partition time after QMP stop. The next vCPU run resumes the partition clock. |
| `0031` block/file-win32 | Aligns unbuffered I/O so a Windows QEMU can open and use a qcow2 root disk with `cache=none` or `directsync`. |
| `0032` block/win32-aio | Preserves EOF zero padding for aligned bounce reads and releases failed AIO submissions. |
| `0033` monitor/whpx | Can stop the guest with the WHPX partition clock still running for the failover freeze fault. |

With patch `0030`, a guest keeps its Hyper-V clock and timers across
an ordinary QMP pause. When using a Windows QEMU build without it, a
long pause can advance guest time and trigger lockup reports on resume.
The Linux timewarp module supports the Hyper-V reference TSC page and
per-CPU synthetic timers on the supported Rocky kernels.

`ltvm cluster failover --how freeze` uses the separate stop command from
patch `0033`. It keeps partition time running while the guest is stopped,
and cold-restarts the old primary after takeover. This is a safety
workaround for an in-place thaw failure observed on both WHPX and native
KVM. Native Linux resumes QEMU with `SIGCONT`. In the matched ldiskfs
test, the old primary rewrote both MMP records and both mounts stayed
read-write. With WHPX `--hold`, the primary stays paused until failback
restarts it. The first client must run on another node to drive takeover.

## What a whpx VM cannot do

- Memory snapshots (`ltvm vm snapshot --memory`, suite `--snapshots`):
  QEMU cannot save a WHPX guest's memory.
  Saving works with two small QEMU changes, but loading fails
  restoring the interrupt controller of a guest in x2APIC mode; the
  experiment is in `plans/ltvm-whpx/experiments/` of the design docs.
- Passthrough, shmrdma NICs, `--shmrdma`, `--p2pmem`, `--host-node`
  and `--pin`.
- `--l3-bind` uses the native Linux CPU affinity implementation.
- KSM has no Windows equivalent for QEMU's private guest RAM.
- Guest hardware performance counters require PMU support from the Windows
  Hypervisor Platform. When WHP reports no PMU, `perf stat -e
  instructions,cycles true` reports both events as unsupported. The
  `.wslconfig` hardware performance counter setting applies to the WSL VM.
- Sharing data disks with a native VM.
- Only x86_64 guests.
