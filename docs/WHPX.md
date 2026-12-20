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
2. Install QEMU for Windows (the installer linked from qemu.org's
   download page).  It was developed against 11.2; 9.2 is the oldest
   that has the `reconnect-ms` option the NICs use.  No Windows feature
   had to be enabled on Windows 11.
3. Tell ltvm where things are, in `/etc/ltvm.conf` or the environment:

   | `[whpx]` key | Environment | Default | |
   |---|---|---|---|
   | `qemu` | `LTVM_WHPX_QEMU` | `/mnt/c/Program Files/qemu` | directory holding `qemu-system-x86_64.exe` |
   | `store` | `LTVM_WHPX_STORE` | `/mnt/c/ltvm` | where the guests' disks live; must be on a Windows drive |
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
  mtime, so a rebuilt image gets a new copy.  Nothing removes old
  copies yet.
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
  comes back; running guests reconnect by themselves.
- **MTU.**  The links have no segmentation offload, so the guests'
  NICs advertise an MTU of 65521.  At 1500 a 300 MB Lustre write took
  three times as long.
- **Fast cores.**  On a CPU with performance and efficiency cores
  Windows puts a windowless QEMU on the efficiency cores, which cost a
  factor of 2.6 on metadata tests.  ltvm pins each QEMU and the switch
  to the cores of the highest efficiency class.

## What a whpx VM cannot do

- Memory snapshots (`ltvm vm snapshot --memory`, suite `--snapshots`):
  QEMU cannot save a WHPX guest's memory.
- `ltvm vm nmi`: QEMU's WHPX support delivers no NMI.  Crash a guest
  from inside (`ltvm vm crash-collect --trigger`).
- The host-side crash dump.  A whpx guest always uses in-guest kdump.
- Passthrough, o2ib, RoCE and shmrdma NICs, `--shmrdma`, `--p2pmem`,
  `--host-node`, `--pin`, shared data disks (`--share-disks`,
  failover partners) and `--disk-prealloc`.
- Page reporting and guest reclaim.  Stock QEMU cannot give guest
  memory back to Windows.
- The memory budget.  ltvm's admission and packing describe the WSL
  virtual machine's memory; a whpx guest's memory is Windows's, and
  nothing here counts it.  Each guest charges its full size (`-m` plus
  about 300 MB) against Windows's commit limit whatever it touches, so
  size the page file, or WSL's own `memory=` setting, to leave room.
  `ltvm list` shows the stub's memory, not the guest's.
- Only x86_64 guests.

A guest paused through QMP keeps its clock running, so after a long
`stop` it logs soft lockups on `cont`.
