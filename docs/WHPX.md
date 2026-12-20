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
   lacks those two features. A custom build needs GnuTLS for the
   monitors. WSL needs the `openssl` command to create credentials.
3. Tell ltvm where things are, in `/etc/ltvm.conf` or the environment
   (`sudo` drops the environment, and cluster nodes are created under
   it, so prefer the file):

   | `[whpx]` key | Environment | Default | |
   |---|---|---|---|
   | `store` | `LTVM_WHPX_STORE` | `/mnt/c/ltvm` | where the guests' disks and ltvm's QEMU live; must be on a Windows drive |
   | `qemu` | `LTVM_WHPX_QEMU` | (ltvm's own) | directory holding another `qemu-system-x86_64.exe` to run |
   | `qemu_url` | `LTVM_WHPX_QEMU_URL` | the GitHub release | where to fetch ltvm's QEMU from: a mirror, or `file:///path` |
   | `commit_check` | `LTVM_WHPX_COMMIT_CHECK` | `on` | `off` starts a guest without checking Windows has memory for it |
   | `default` | `LTVM_BACKEND` | (native) | `whpx` makes it the default for new VMs |
   | `pin` | `LTVM_WHPX_PIN` | `auto` | `off` stops pinning to the fast cores |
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
  older release of ltvm's QEMU once no whpx VM runs.  A copy used
  within the last hour is kept, so a create in progress keeps its
  image.  `ltvm doctor` names disks in the store that belong to no VM.
- **Shared data disks.**  A failover partner (`--failover`,
  `--disks-from`) opens its primary's disks in the store, with the
  host cache bypassed as for native VMs.  Both must be whpx VMs.
- **Console.**  The serial console is QEMU's standard output, which
  ltvm points at the VM's usual log, so `ltvm vm console-log` and the
  boot watcher are unchanged.
- **QMP** uses mutual TLS on 127.0.0.1 for both the main monitor and
  the crash dump watcher. Every launch creates fresh credentials in
  the WSL filesystem, readable by the ltvm group. The clients read
  the saved port and credentials from the VM's `.info`. Restart VMs
  launched with an older ltvm to enable TLS.
- **Network.** Every guest NIC is a Windows Unix socket connection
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
  per-switch key kept in WSL.
  If the switch dies, start any whpx VM on that port and it comes back.
  Running guests and the relay reconnect by themselves. When ltvm
  finds older helpers with running guests, it keeps using them, and
  doctor reports the pending upgrade. It replaces the old helpers on
  the next start after the switch's guests have stopped.
- **MTU.**  The links have no segmentation offload, so the guests'
  NICs advertise an MTU of 65521.  At 1500 a 300 MB Lustre write took
  three times as long.
- **Fast cores.**  On a CPU with performance and efficiency cores
  Windows puts a windowless QEMU on the efficiency cores, which cost a
  factor of 2.6 on metadata tests.  ltvm pins each QEMU and the switch
  to the cores of the highest efficiency class.

## Windows account boundary

Users of one WSL distro can run Windows programs as the same Windows
account through interop. Those users share control of that account's
WHPX processes and its files on Windows drives. A second WSL user on
the same Windows account can terminate QEMU with `taskkill.exe` and
access a writable overlay in that account's store.

A different unprivileged Windows account can attempt a loopback connection. It
needs this launch's client credential to issue QMP commands, and the
client requires the same launch's trusted server certificate.
Windows account permissions on the WSL distro and its storage
protect the credentials. Keep mutually untrusted users in separate
Windows accounts. A local process can still occupy a monitor while
it waits for a TLS handshake.

## Memory

A whpx guest's memory is Windows's, not WSL's, so ltvm's WSL budget,
admission and packing leave whpx guests out.  Two things stand in.

- **Before a start** ltvm asks Windows how much commit is free.
  Windows charges a guest's whole size (`-m` plus about 300 MB) when
  QEMU starts, whatever the guest touches, against a limit of RAM plus
  page files.  A guest that would leave less than 2 GB of commit free
  is refused, with the numbers.  More guests fit with a larger Windows
  page file or a smaller `memory=` for WSL in `.wslconfig`.
- **While it runs** the guest reports the pages it frees
  (`free-page-reporting` on its balloon) and ltvm's QEMU gives them
  back to Windows.  In a test a 2 GB guest that filled and freed 800
  MB went from 1,560 MB resident back to 784 MB within 15 seconds.
  This lowers what the guests hold in RAM, not what they charge
  against the commit limit.  `ltvm list` shows each guest's Windows
  working set.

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
build has (`ram-discard`, `nmi`); ltvm reads it and turns on page
reporting and `ltvm vm nmi` only with a QEMU that has them.  To ship a
new one, bump `VERSION` or `BUILD` in the script, publish the zip as
the GitHub release `qemu-windows-<version>`, and put the version and
the sha256 the script prints in `whpx.py`.

The patches are meant for upstream QEMU:

| Patch | What it does |
|---|---|
| `0001` net/socket | Disables Nagle on a connection QEMU accepts.  ltvm's guests all dial the switch, and QEMU already does this on a connection it makes, so it changes nothing here; it matters to two QEMUs joined directly. |
| `0002` system/physmem | Gives discarded guest RAM back to Windows, which is what page reporting needs. |
| `0003` target/i386/whpx | Delivers an NMI asked for through the monitor. |

## What a whpx VM cannot do

- Memory snapshots (`ltvm vm snapshot --memory`, suite `--snapshots`):
  QEMU cannot save a WHPX guest's memory.
  Saving works with two small QEMU changes, but loading fails
  restoring the interrupt controller of a guest in x2APIC mode; the
  experiment is in `plans/ltvm-whpx/experiments/` of the design docs.
- Passthrough, o2ib, RoCE and shmrdma NICs, `--shmrdma`, `--p2pmem`,
  `--host-node`, `--pin` and `--disk-prealloc`.
- Guest reclaim (`--guest-reclaim`), and KSM: Windows has no page
  sharing between processes' private memory.
- Sharing data disks with a native VM.
- Only x86_64 guests.

A guest paused through QMP keeps its clock running, so after a long
`stop` it logs soft lockups on `cont`.
