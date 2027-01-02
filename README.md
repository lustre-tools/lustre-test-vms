# lustre-test-vms

Build infrastructure for Lustre development and testing using QEMU VMs.

Produces four independent, cacheable artifacts per target OS:

1. **Build container** -- cross-compilation environment (GCC, e2fsprogs-wc, etc.)
2. **Kernel** -- custom-built kernel + full source build tree for Lustre module builds
3. **VM base image** -- minimal root filesystem QEMU boots with the kernel (Lustre baked in)
4. **Lustre staging** -- userland + modules installed to a per-kernel DESTDIR

Multiple kernel versions per target are supported (e.g., Rocky 9.5 and 9.7).

## Quick start

**Download pre-built artifacts (no building):**

```bash
sudo ./ltvm install                              # one-time host setup; macOS: no sudo
                                                 # (Windows: see "Running on Windows")
./ltvm target fetch rocky9                       # container + kernel + image + Lustre
ltvm create co1-single --vcpus 2 --mem 4096 --mdt-disks 1 --ost-disks 3
ltvm llmount co1-single                          # mount Lustre inside the VM
sudo ltvm cluster create co2 rocky9 mgs+mds:co2-mds:1 oss:co2-oss:2 \
    client:co2-c --image-lustre --mount          # a mounted cluster, no build
```

**Build everything from scratch:**

```bash
sudo ./ltvm install                              # macOS: no sudo
ltvm build all rocky9 --lustre-tree ~/lustre-release
ltvm create co1-single --vcpus 2 --mem 4096 --mdt-disks 1 --ost-disks 3
ltvm llmount co1-single
```

**Day-to-day iteration (change Lustre, redeploy into a running VM):**

```bash
ltvm build lustre rocky9 --lustre-tree ~/lustre-release   # incremental, fast
ltvm deploy-lustre co1-single --lustre-tree ~/lustre-release --mount
```

`--quick-mount` in place of `--mount` takes about half the time. It
formats and mounts without the test framework's `llmount.sh`, so Lustre
has its default settings: use it to run your own commands or a reproducer
after each edit, and `--mount` to run `sanity.sh` by hand. `ltvm llmount
--quick-mount` does the same without a deploy, and both work on a cluster
too. The differences are listed in
[skills/ltvm/references/quick-mount.md](skills/ltvm/references/quick-mount.md).

## Sharing a setup

`ltvm export co2` prints JSON that another developer can paste into
`ltvm import`. The recipient gets fresh disks and new addresses.
Use a file for longer descriptions or when the source has local edits.
Add `--reproducer` to include optional instructions or small files
from the host or a guest. Import never runs them.

```bash
ltvm export co2 -o setup.json
ltvm import setup.json --dry-run
ltvm import setup.json --name co3

# Include the kernels, images and any separate Lustre build for offline use.
ltvm export co2 --thick -o cluster.ltvm
ltvm import cluster.ltvm --name co4
```

Only import trusted descriptions and source. See
[Portable setups](docs/PORTABLE_SETUPS.md) for attachments, mixed
versions and what the description captures.

## Running on macOS (Apple Silicon)

ltvm runs on an Apple Silicon Mac, building/running aarch64 artifacts in
a podman-managed Linux VM + QEMU microvms. A few things differ from Linux:

- **Do not use `sudo`** for `./ltvm install` on macOS -- run it as your
  user; it prompts for sudo internally only where it needs it (e.g.
  `/opt/qemu`, `/usr/local/bin/ltvm`).
- **VMs need no sudo** after `./ltvm install`, which puts `/opt/qemu-vms`
  in an `ltvm` group and adds you to it (a new terminal may be needed
  before that takes). QEMU runs as you on socket_vmnet, whose socket is
  that group's too -- not `staff`, which an account from a directory
  service is not in -- and a launchd job reloads ltvm's dnsmasq when a VM
  name is added. `ltvm doctor` reports anything missing; an install from
  before 2026-10-21 needs `./ltvm install` once more for the socket.
- **Python comes from [uv](https://docs.astral.sh/uv/).** The system
  Python (3.9) is below ltvm's floor and lacks PyYAML, so `./ltvm
  install` installs uv from Homebrew if needed and runs `uv sync`, which
  puts a Python and the deps in `.venv/`. `./ltvm` uses `.venv/` from
  then on.
- **podman backend is pinned to `applehv`** (Apple's Hypervisor.framework).
  `./ltvm install` forces the applehv machine provider; ltvm has no use for
  the GPU-only libkrun backend.
- **Lustre builds read the kernel build-tree and ccache from podman
  volumes**, not over virtiofs, which halves a build.  The first build
  against a kernel copies its build-tree in (~2 min, once);
  `LTVM_MACOS_BUILD_VOLUMES=0` goes back to bind mounts.  A kernel's
  volume goes with the kernel (`ltvm clean`, `ltvm target clean`), and
  `ltvm doctor` shows what they take inside the podman machine.
- **The podman machine gets 8192 MiB of memory**, or half of the Mac's
  if that is less, because a kernel build needs 8192.  `./ltvm install`
  raises a smaller machine to that and keeps its images; it leaves one
  that something is using alone and prints the commands.  `ltvm doctor`
  reports a small machine, and a kernel build in one under 6144 MiB
  stops before it starts.  On a Mac with less than 16 GB, use
  `ltvm target fetch` for kernels.
- **The podman machine stops once ltvm has left it idle** for 30
  minutes after a build, to give its memory back; the next build then
  pays ~12 s and the page cache to start it.  `LTVM_PODMAN_IDLE_STOP`
  sets the idle time in seconds (`0` stops it as soon as the build
  ends), and `export LTVM_PODMAN_AUTOSTOP=0` keeps it up for good.
  A machine that lists as running but does not answer -- a failed
  start leaves it so -- is restarted by the next build.
- **A guest can run KVM itself with `ltvm create --nesting`** on a Mac
  with hardware EL2 support (M3 or later), macOS 15+, and QEMU 11.1+
  (included in `./ltvm install`). It is off by default because it makes
  the guest much slower: a part of sanity took 528 s with it and 375 s
  without, for three times the host CPU. `ltvm vm set <vm> --nesting on` turns it on for a stopped VM. To
  confine an agent to a Linux VM, run ltvm inside that guest or inside a UTM Linux guest
  with nested virtualization enabled on the Apple Virtualization backend. See
  [docs/NESTED_VIRTUALIZATION.md](docs/NESTED_VIRTUALIZATION.md#apple-silicon----aarch64).

```bash
git clone git@github.com:lustre-tools/lustre-test-vms.git
cd lustre-test-vms

./ltvm install                          # NO sudo -- prompts internally
ltvm doctor                             # sanity-check the host

ltvm target fetch rocky9 --arch aarch64 --kernel 5.14-rhel9.5
ltvm create co1-single --kernel 5.14-rhel9.5   # no sudo once installed
ltvm llmount co1-single                 # mount Lustre inside the VM
```

## Running on Windows (WSL2)

ltvm runs inside a WSL2 Linux distribution (Ubuntu 24.04 is the one we
use) on Windows 11, with the same commands as on Linux, `sudo ./ltvm
install` included. WSL2 needs a few settings first:

- **systemd on.** ltvm's bridge and dnsmasq are systemd units. Recent
  Ubuntu images for WSL turn it on; if `ps -p 1 -o comm=` does not print
  `systemd`, add this to `/etc/wsl.conf`:

  ```ini
  [boot]
  systemd=true
  ```

- **`/dev/kvm` present.** WSL2 on Windows 11 exposes nested
  virtualization by default. If `/dev/kvm` is missing, set
  `nestedVirtualization=true` under `[wsl2]` in `%UserProfile%\.wslconfig`
  (see [docs/NESTED_VIRTUALIZATION.md](docs/NESTED_VIRTUALIZATION.md#wsl2-windows)).
  Windows 10's WSL2 has no nested virtualization, so VMs there would run
  without KVM and are too slow to use.
- **Faster guests, optionally.** `--backend whpx` runs a guest as a
  Windows QEMU instead of nesting it in WSL, about twice as fast on
  sanity; see [docs/WHPX.md](docs/WHPX.md) for the setup and its limits.
  Use it for one VM or a small cluster during development.  For the
  most tests per hour from a host, nested KVM with forks packs more
  guests ([when to use it](docs/WHPX.md#when-to-use-it)).
  This backend is experimental, and no CI job runs a Windows guest.
- **Enough memory.** WSL2 gets half of Windows' RAM by default, and every
  VM's memory comes out of that. Raise it with `memory=` under `[wsl2]`
  in `.wslconfig`.
- **Work on the Linux file system.** Keep the Lustre tree and ltvm's
  artifacts on the distribution's own disk (under `~`), not under
  `/mnt/c`: Windows drives are much slower from WSL2 and are
  case-insensitive.

After changing `.wslconfig` or `/etc/wsl.conf`, run `wsl --shutdown` from
Windows and open the distribution again. `ltvm install` switches WSL2 to
`iptables-legacy` itself, and `ltvm doctor` checks the rest. vCPU pinning
(`--pin`) and L3 binding (`--l3-bind`) do nothing on WSL2, whose CPUs are
virtual processors.

## Uninstalling

```bash
./ltvm uninstall --dry-run     # what it would remove; changes nothing
./ltvm uninstall               # NO sudo, on Linux too -- prompts internally
```

`ltvm uninstall` takes off the host what `ltvm install` put there: it
destroys the VMs, stops every user's shmrdmad, stops and removes the bridge and dnsmasq (systemd units
on Linux, LaunchDaemons on macOS) with their iptables and ufw/firewalld
rules, ltvm's files in `/etc`, `/opt/qemu`, `/opt/qemu-vms` and the
`ltvm` group, tab completion, the agent skill links, ltvm's config and
state, and last the `ltvm` launcher.  Run it as yourself: the podman
store, artifacts and crash dumps are yours, so it refuses to run under
`sudo` and elevates only the steps that need root.

It asks about the things that hold your data, and keeps each unless you
say otherwise:

| What | Delete | Keep |
|---|---|---|
| `artifacts/` and `~/.cache/ltvm` | `--delete-artifacts` | `--keep-artifacts` |
| `~/ltvm-crashes` | `--delete-crashes` | `--keep-crashes` |
| the podman machine (macOS), and everything in it | `--delete-podman-machine` | `--keep-podman-machine` |
| ltvm's podman images and volumes | `--delete-podman-images` | `--keep-podman-images` |

`--yes` asks nothing and keeps what no `--delete-*` names; without a
terminal, `--yes` is required.  A step that fails is reported and the
rest still run, so running it again finishes the job.  Packages ltvm
installed (Homebrew formulae, distro packages), the kvm group, a setuid
`qemu-bridge-helper` and the checkout itself stay; it lists them at the
end.

## Target OS support

Fetchable = a prebuilt release exists (`ltvm target fetch <target>`).
More kernels can be built locally with `ltvm build all`; see them
with `ltvm target list --all-kernels`.

| Target | Arch | Lustre | Default kernel | Fetchable |
|--------|------|--------|----------------|-----------|
| rocky8 | aarch64, x86_64 | server (ldiskfs) + client | 4.18-rhel8.10 | rhel8.10 (aarch64: built before the kernel config overlay) |
| rocky9 | aarch64 | server (ldiskfs) + client | 5.14-rhel9.9 | rhel9.5, 9.7, 9.8 |
| rocky9 | x86_64 | server (ldiskfs) + client | 5.14-rhel9.9 | rhel9.7, 9.8 |
| rocky10 | aarch64 | server (ldiskfs) + client | 6.12-rhel10.3 | rhel10.0, 10.1 |
| rocky10 | x86_64 | server (ldiskfs) + client | 6.12-rhel10.3 | rhel10.0, 10.1, 10.2 |
| ubuntu2404 | aarch64, x86_64 | client only | 6.8-ubuntu2404 | 6.8-ubuntu2404 |
| ubuntu2204* | x86_64 | client only | 5.15-ubuntu2204 | no -- build locally |
| rocky9-64k | aarch64 | server (ldiskfs) + client | 5.14-rhel9.7 | no -- build locally |
| rocky10-16k* | aarch64 | server (ldiskfs) + client | 6.12-rhel10.2 | no -- build locally |
| mainline* | x86_64 | server (ldiskfs) + client | see below | no -- build locally |
| ubuntu2604* | aarch64, x86_64 | client only | 7.0-ubuntu2604 | 7.0-ubuntu2604 |
| opensuse156* | aarch64, x86_64 | client only | 6.4-sles15sp7 | 6.4-sles15sp7, sles15sp6 |
| ubuntu2604-server* | aarch64, x86_64 | server (ldiskfs) + client | 7.0.0-14-ubuntu26 | 7.0.0-14-ubuntu26 |
| debian13* | aarch64, x86_64 | server (ldiskfs) + client | 6.12-debian13 | 6.12-debian13 |

`ltvm target fetch` takes the host's arch, or the one a target
declares in targets.yaml (rocky9-64k and rocky10-16k declare aarch64).
The aarch64 releases, all but rocky8's, are cross-built on x86_64,
and a cross-built image carries no IOR, mdtest, iozone or drgn.  On
an x86_64 host an aarch64 VM runs emulated, which `ltvm create` waits
out (a Debian or Ubuntu guest spends minutes in kdump-tools at boot).

`rocky9-64k` is rocky9 with `CONFIG_ARM64_64K_PAGES`, for testing
Lustre against a 64K page size.  It is aarch64-only: on an x86_64 host
it cross-builds, and `ltvm target list` hides it behind
`--all-arches` along with every other non-native target.

`rocky10-16k` (experimental) is rocky10 with `CONFIG_ARM64_16K_PAGES`.
Apple Silicon has only the 4K and 16K translation granules, so
`rocky9-64k` boots there only under `LTVM_FORCE_TCG=1`, while
`rocky10-16k` runs natively under HVF and still exercises Lustre with
`PAGE_SIZE > 4096`.  Mix it with 4K servers in one cluster with
`--node-target`:
`ltvm cluster create co7 rocky9 mgs+mds+oss:co7-srv:4 client:co7-c16k --node-target co7-c16k=rocky10-16k`.

`ubuntu2604` (experimental) is Ubuntu 26.04 with a kernel configured
for nested KVM, nftables, cgroup-BPF and ext4/XFS project quota: a
guest for testing services that run their own VMs and firewalls.

`ubuntu2204` (experimental) is Ubuntu 22.04 with its 5.15 kernel, as a
Lustre client.  Autotest runs it as a b2_15 client of master servers.

**RHEL minor releases.**  `rocky8`, `rocky9` and `rocky10` declare a
kernel for each minor release (`5.14-rhel9.4`, `5.14-rhel9.6`,
`6.12-rhel10.1`, ...), which is what stands for RHEL 9.4, 9.6 or 10.1
in a test: `--kernel 5.14-rhel9.6`.  The userspace stays the target's
current Rocky one.  Lustre's userspace is built in the matching
container either way, and what differs between minor releases for
Lustre is the kernel.  `ltvm build all rocky9 --kernel 5.14-rhel9.6`
builds one that has no release.

**Prebuilt kernel RPMs.**  ltvm can run a RHEL-family kernel it did
not build, such as a Lustre server kernel that exists as RPMs.  Unpack
the RPMs and lay the directory out by hand, under
`artifacts/<target>/<arch>/kernels/`:

```
<lustre_target>-<kver>/      5.14-rhel9.7-5.14.0-611.13.1.el9_7_lustre.x86_64
  vmlinuz
  vmlinux                    from kernel-debuginfo
  modules/lib/modules/<kver>/
  build-tree/                from kernel-devel
  initramfs-<kver>.img
  meta.json                  {"kernel_version": "<kver>", "lustre_target": "5.14-rhel9.7", "prebuilt": true}
```

`<kver>` is the full release, as in
`build-tree/include/config/kernel.release`.  Keep it whole in the
directory name: `ltvm build kernel` writes to the name without
`_lustre` and what follows, and would build over a directory called
that.

`"prebuilt": true` marks a kernel ltvm cannot make again.  `ltvm clean`
keeps it, `ltvm build` does not build it, and only its full directory
name selects it: a short `--kernel` such as `5.14-rhel9.7`, or none,
picks a kernel ltvm built.  `ltvm build image <target> --kernel <full
name>` makes its image.  Add `--force` to that after changing the
directory's modules, since ltvm does not notice the change.

An ldiskfs server also needs the ext4 source in `build-tree/fs/ext4`.
The `kernel-devel` of a Lustre server kernel has it and a stock one
does not, so ltvm warns that Lustre builds without ldiskfs there.

A distro config has `virtio_blk` and `ext4` as modules, so the kernel
needs the initramfs to mount its root.  ltvm boots with it when it is
there but does not make it.  With `dracut`, from the kernel directory:

```bash
depmod -b "$PWD/modules" <kver>
dracut --no-hostonly --no-hostonly-cmdline \
    --force-drivers "virtio_blk virtio_net ext4" \
    --kmoddir "$PWD/modules/lib/modules/<kver>" \
    --kver <kver> initramfs-<kver>.img
chmod 644 initramfs-<kver>.img
```

`dracut` makes the file readable by its owner only, and QEMU runs as
the user who starts the VM.

`--force-drivers`, not `--add-drivers`: the guest sets up `eth0` without
waiting for udev to load `virtio_net`, so the initramfs has to load it.
Leave out a driver that `modules.builtin` lists, since EL8's `dracut`
fails on it and skips the rest.

WHPX guests cannot use an initramfs, so ltvm refuses such a kernel
there.

`opensuse156` (experimental) runs SLES 15 kernels (`6.4-sles15sp7`,
`6.4-sles15sp6`) on an openSUSE Leap 15.6 userspace, as a Lustre
client.  Public SLES kernel SRPMs are scarce (Leap's mirrors keep only
SP6's newest few, and SP7 has none), but SUSE tags every released
kernel (`rpm-6.4.0-150700.53.66`) in
[SUSE/kernel](https://github.com/SUSE/kernel), the patched source, and
[SUSE/kernel-source](https://github.com/SUSE/kernel-source), its
patches and configs.  ltvm builds the tag Lustre's `.target` pins with
that tag's `config/x86_64/default`, as SUSE's own kernel spec does.
Leap 15.6 ships SLE 15 SP6's packages for most of its userspace.
Lustre ships no ldiskfs series for SLES past SP5, so run these as
clients against rocky servers, picking SP6 with `--node-kernel`:
`ltvm cluster create co8 rocky9 mgs+mds+oss:co8-srv:4 client:co8-sles --node-target co8-sles=opensuse156 --node-kernel co8-sles=6.4-sles15sp6`.
A cluster can mix Debian-family targets with the others too, though
they install Lustre in different places: `cluster deploy` links one
place to the other on each node.

`ubuntu2604-server` (experimental) is Ubuntu 26.04 as an ldiskfs
server, on the kernel Lustre's `ldiskfs-7.0.0-14-ubuntu26` series is
for: the source is pinned to linux-source 7.0.0-14.14, the kernel is
named 7.0.0-14-lustre, and its build-tree carries the
`UTS_UBUNTU_RELEASE_ABI` line Ubuntu's packaging writes.  Lustre's
configure goes by that line and the ABI to pick an Ubuntu series;
without them it would build the vanilla `ldiskfs-7.0-ml` instead.

`debian13` (experimental) is Debian 13 as an ldiskfs server, built
from Debian's patched kernel source (linux-source 6.12.107, pinned:
the ldiskfs series stops applying at 6.12.111) with Debian's own
kernel config, taken from the linux-image packages of the same upload.
Lustre's configure has no Debian case, so it builds the vanilla
`ldiskfs-6.12-ml` series.

`mainline` (experimental) builds Lustre against vanilla kernel.org
kernels rather than a distro SRPM.  Its `--kernel` takes a release
series (`6.18`), an exact release (`7.2.3`), or one of the moving
aliases `latest` / `stable` / `longterm`.  See
[ltvm_pkg/upstream_kernel.py](ltvm_pkg/upstream_kernel.py).

## ltvm commands

Top-level:

```
ltvm install                    One-time host setup (sudo)
ltvm uninstall                  Undo install (no sudo; asks first)
ltvm update                     git fast-forward ltvm itself; refused
                                when its checkout has local changes
                                (any command: --no-update, or
                                LTVM_NO_UPDATE=1, skips the self-update
                                check, auto mode included)
ltvm build      <action> ...    Build artifacts (see below)
ltvm target     <action> ...    Target OS management (see below)
ltvm vm         <action> ...    VM inspection / crash / snapshot (see below);
                                also accepts every VM command below, so
                                `ltvm vm create` == `ltvm create`
ltvm cluster    <action> ...    Multi-node cluster management (see below)
ltvm create     <name>          Create a VM (idempotent; --root-size sets
                                the OS disk, --disk-size the MDT/OST ones,
                                --nvme adds local NVMe drives,
                                --disk-dir/--disk-prealloc apply to
                                MDT/OST and NVMe disks, --disk-cache to
                                those and the root disk (default unsafe),
                                --kernel-args adds boot parameters,
                                --no-ksm keeps its memory unmerged,
                                --wait SECONDS waits for host memory)
ltvm start|stop|destroy <name>  VM power / removal (start takes --wait)
ltvm list                       Show all VMs
ltvm export <vm|cluster>        Print a portable setup as JSON
ltvm import [file|URL|-]        Create a fresh setup (default: stdin)
ltvm claim|release <name>...    Claim VMs for this session, or let them go
ltvm host capacity              What this host would admit now
ltvm deploy-lustre <vm>         Deploy Lustre into a running VM
ltvm make-install               Build + install Lustre onto THIS machine
                                (run inside an ltvm VM or cloud node)
ltvm make-uninstall             Remove what make-install put here
ltvm make-reinstall             make-uninstall + make-install
ltvm llmount <name>             Mount Lustre in a VM
ltvm llumount <name>            Unmount (same as llmount --cleanup)
ltvm suite      <action> ...    Run Lustre test suites on VMs or clusters
                                (run, status, collect, queue, flake, dial,
                                timings, waits)
ltvm bisect     <action> ...    Find the commit that broke a test, several
                                commits a round, on VMs here and on other
                                hosts, or the earlier subtests a failing
                                one needs (commits, subtests, status,
                                resume, stop)
ltvm clean                      Prune superseded artifacts, dead podman
                                images and unused suite queue templates,
                                list idle VMs (dry-run by default)
ltvm completion                 Print/install shell tab completion
ltvm doctor                     Host health check (--fix on request);
                                exits 1 when something does not work
ltvm skills                     Link the agent skill into ~/.claude/skills
ltvm telemetry  <action> ...    Anonymous check-in: status/show/on/off/send
```

Use `ltvm create co1-client --mdt-disks 0 --ost-disks 0 --nvme 8G`
to give a client a local drive for Lustre's Persistent Client Cache
(PCC). Repeat `--nvme SIZE` for more drives. Use sizes from `64M` to
`100G`. The guest sees `/dev/nvme0n1`, `/dev/nvme1n1`, and so on. MDT
and OST disks still start at `/dev/vdb`. The NVMe files are sparse by
default, survive stop and start, and are removed by `destroy`.
The guest kernel needs `CONFIG_BLK_DEV_NVME` to use the drives.
`list` and `cluster status` show the drives. Their JSON output gives
the ordered sizes in bytes under `nvme_sizes`.

`build` sub-actions:

```
ltvm build all <target>         Container + kernel + Lustre + image
ltvm build container <target>   Rebuild the build container
ltvm build kernel <target>      Kernel (+ --kernel, --lustre-tree)
ltvm build image <target>       Per-kernel VM image (+ --kernel)
ltvm build lustre <target>      Lustre against target kernel (+ --lustre-tree, --kernel,
                                --lnds kfi,efa to compile kfilnd/efalnd too,
                                --compile-only to stop after make)
ltvm build check --targets T,T  Compile a tree against several targets at once and
                                report pass/fail with the errors (CI); no image
ltvm build mofed-kmods <t>      Per-kernel MOFED kernel modules
ltvm build zfs <target>         ZFS against the target kernel (see --zfs)
ltvm build release              Rebuild every published release for this arch
ltvm build shell <target>       Interactive shell in build container
ltvm build status               Staleness table (one row per built kernel)
                                --why names the input that went stale
```

Long builds report where the time went, and ring the terminal bell
when they finish (over a minute, on a TTY):

```
build all rocky9 finished in 41m 51s
  container   1m 03s
  kernel     32m 40s
  lustre      6m 21s
  snapshot       12s
  image       1m 56s
```

`LTVM_NO_BELL=1` silences the bell; `LTVM_NOTIFY_COMMAND` (e.g.
`notify-send ltvm`) is run with the summary as its last argument.

Lustre and the modules built beside it run in a container that podman
stops at a time limit, so a wedged configure fails rather than hanging:
an hour for Lustre, 30 minutes for ZFS, MOFED kmods, kfabric and
shmrdma.ko, 3 minutes for the `--timewarp` module.  A build
stopped there says so.  A slow or busy host -- such as a Mac whose
podman machine several builds share -- can raise it for one command, or
for every user on the host; `0` means no limit, and the variable wins
over the file:

```bash
LTVM_BUILD_TIMEOUT=7200 ltvm build lustre rocky9 --lustre-tree ~/lustre-release
```

```ini
# /etc/ltvm.conf
[build]
timeout = 7200
```

Kernel and image builds have no limit.

Lustre is configured `--with-o2ib=yes`, building ko2iblnd against the
kernel's own InfiniBand stack, which every kernel gets from the shared
config overlay.  A kernel whose target turns InfiniBand off on purpose
(`CONFIG_INFINIBAND: n` in its `kernels.config`) gets `--with-o2ib=no`,
with a note.  Any other kernel without it -- built before the overlay,
or one the overlay could not change -- is refused, with what to do:
rebuild the kernel, or pass `--configure --with-o2ib=no`.  That flag, or
the same in a target's `configure_args`, always overrides the choice.

`target` sub-actions:

```
ltvm target list                List configured targets + local/remote status
ltvm target show <target>       Detailed view of one target
ltvm target build <target>      Container + kernel + Lustre + image (alias for build all)
ltvm target clean <target>      Remove built artifacts
ltvm target delete <target>     Delete artifacts (local; --remote for GitHub release)
ltvm target validate <target>   Read-only Lustre/kernel compat check
ltvm target fetch <target>      Download latest release tarballs
ltvm target archive <target>    Move to cold storage, leaving a symlink
ltvm target restore <target>    Move it back from cold storage
ltvm target export <target>     Bake a bootable qcow2/raw, or a Google Cloud
                                image (--format gce); no ltvm runtime needed
ltvm target publish <target>    Bundle artifacts and upload to GitHub release
                                (use --no-upload to produce tarballs locally)
ltvm target promote             Make public the drafts `target publish` uploaded
                                from a branch, after the merge
```

A fetch pulls several hundred-MB tarballs, so it draws two lines: the
asset in flight, and one bar for the whole set with its rate and ETA.

```
  [3/4] image-rocky9-x86_64-5.14.0-611.55.1.el9_7.tar.zst  190/260 MB   73%
  total [#################################---------------]  69%  320/460 MB   38.9 MB/s  eta     4s
```

Off a TTY (CI, a pipe, a log file) it prints one line per asset instead.

`clean`, `delete` and `fetch --replace` refuse while a VM uses an image
or a kernel they would remove, and name the VMs: a VM's root disk holds
only what differs from its image, so it is lost with the image.
`--force` (for `fetch`, `--break-vms`) goes ahead under stopped VMs,
which then cannot be started again, and never under a running one.

`cluster` sub-actions (each takes `--help`):

```
ltvm cluster create <name> [TARGET] <roles:vm[:disks[:osts]]> ...
ltvm cluster destroy <name>...  Destroy clusters and every node
ltvm cluster start <name>...    Start every node, as `ltvm start` does
ltvm cluster stop <name>...     Stop every node
ltvm cluster set <name> ...     Change every node of a stopped cluster, as
                                `ltvm vm set` does one VM
ltvm cluster deploy <name>      Build + deploy Lustre to every node
                                (--image-lustre: run the images' own)
ltvm cluster llmount <name>     Mount Lustre across the cluster
ltvm cluster llumount <name>    Unmount it and unload the modules
ltvm cluster status <name>      Nodes, targets, recovery and client imports
                                (--wait-recovery SECS waits until ready)
ltvm cluster snapshot <name> [tag]  Save the running cluster whole (RAM,
                                devices, disks); --list, --delete TAG
ltvm cluster restore <name> <tag>   Bring it back to that moment, mounted
ltvm cluster failover <name> <node> [--how H]   Fault a server, mount on partner
ltvm cluster failback <name> <node>             Restore it, move targets back
ltvm cluster exec <name> <role> <cmd>...   Run on every node with that role
ltvm cluster ssh  <name> <role> Interactive ssh to one node
ltvm cluster list               List all clusters
ltvm cluster krb5 <name>        Set up Kerberos on the cluster (see --help)
```

A cluster command takes its single-VM counterpart's flags where they
mean the same thing: `cluster create` takes `--kernel`, `--variant` and
`--wait` as `create` does, and applies them to every node; `cluster
start` takes `--wait`; both start all nodes or, without room for all,
none; `cluster destroy`, like `destroy`, never prompts
and accepts `--force`/`--yes` anyway. `cluster llmount` and `cluster
deploy --mount` run llmount.sh from the first client node (the MGS node
when there is no client), the node the generated `cfg/local.sh` treats
as local.

`ltvm start`, `stop`, `claim`, `release`, `llmount` and `llumount` take a
cluster's name too, for all its nodes.  If a VM has the same name they
mean the VM, and the `cluster` commands mean the cluster; a create that
makes such a pair says so.  `ltvm destroy` removes VMs only, and names
`ltvm cluster destroy` for a cluster.

On Linux x86_64 with fork-capable KVM QEMU, `cluster create` boots
matching local Rocky 9 nodes once per disk layout. Each node resumes
before Lustre starts, with a private copy of the root disk and its own
hostname, MAC, IP and SSH host keys. Guest RAM pages stay shared until
a node writes them. This works for groups of servers as well as clients.
Memory admission still counts every node. How much memory this saves
depends on the workload and how many pages KSM would otherwise merge.

Use `cluster create --no-fork` for independent boots, for example when
testing early boot. During the initial boot, `fc_name` and `fc_ip` in
`/proc/cmdline` describe the source node. Use `hostname` and `ip addr`
for the running node. Creation removes the temporary files, but the
RAM file still occupies disk space while QEMU maps it. Later starts
boot from each node's own disk.

Nodes with per-node target, kernel, variant, NIC or NVMe overrides boot
independently. So do clusters with failover, extra networks, custom
kernel arguments, kdump, NUMA placement or insufficient disk space for
the temporary RAM files. The queue uses the same QEMU restore code.
It boots its template nodes independently so it can save each node's
mounted state and reuse the entire cluster on isolated networks.

`cluster deploy --image-lustre` builds and installs nothing: the nodes
run the Lustre their images were built with (a fetched image's packaged
Lustre), and the deploy only makes them one cluster: `/etc/hosts`,
pdsh, the guest helpers and the cluster block in `cfg/local.sh`. It
first checks that each node's image has the Lustre its roles need and
that no deploy replaced it, and prints each node's version. It is
ldiskfs only, since the published images carry no ZFS. `cluster create
--image-lustre [--mount]` does the same after creating, so one command
gives a mounted reference cluster with no checkout. A suite run's
summary then names the Lustre it ran, and its `inputs.json` records
`lustre_from` (`image`, `deploy` or `mixed`) for the run and each node.
`suite queue --image-lustre` runs a queue this way, planning from the
image's own test scripts. This requires ldiskfs on every shape, including
custom cluster shapes.

With more than one MDS node, `cluster deploy` places the MDTs
round-robin across them, as Autotest does: with two MDS nodes of two
MDTs each, mds1 and mds3 are on the first and mds2 and mds4 on the
second. `--mdt-placement consecutive` puts each node's MDTs in a run
instead (mds1 and mds2 on the first node); later deploys keep it.

For clusters with at least two clients, `cluster deploy` exports
`/export/shared` from the first client, mounts it at `/mnt/shared` on
every other node with a persistent NFS mount, and sets the default
`SHARED_DIRECTORY` in `cfg/local.sh`. This lets `sanity-pcc` and
`sanity-hsm` run without a `--env` override. If setup fails, deploy
warns and leaves the default unset. Rebuild the Ubuntu 26.04 and
Debian 13 images to get the NFS server package. Rebuild the mainline
artifacts to get the kernel NFS server.

Use `--client-nvme 8G` to add a drive to every node with the client
role. Use `--node-nvme co2-c=2G` to add a drive to one named node.
Repeat either option for more drives. Client drives come first on a
node that gets both.

`cluster create --failover PARTNER=PRIMARY` adds a failover partner for
a server node. The partner opens the primary's MDT and OST disks in
the same order, so both guests see the same `/dev/vd*` names.
Both QEMUs open these disks with `share-rw=on` and `cache=none`.
`cluster deploy` writes PARTNER into `cfg/local.sh` as the
`mds<N>failover_HOST` or `ost<N>failover_HOST` of each target on
PRIMARY. When PRIMARY is the MGS, it also writes `mgsfailover_HOST` and
adds the NID of PARTNER to `MGSNID`. The test framework then formats
these targets with `--failnode`, which turns on ldiskfs MMP, and `fail
mds1` moves MDT0 to PARTNER:

```bash
ltvm cluster create co2 mgs+mds:co2-mds1:1 oss:co2-oss:2 client:co2-c \
    --failover co2-mds2=co2-mds1
ltvm cluster deploy co2 --build ~/lustre-release
ltvm suite run co2 replay-single --only '0a 0b' --wait
```

The single-VM form is `ltvm create A --share-disks`, then `ltvm create
B --disks-from A`. `ltvm destroy A` refuses while B exists, because B
would lose its disks: destroy both together. A primary has at most one
partner. MMP stops a second Lustre mount, but it does not stop a raw
write to the device. On Linux, the VM directory must be on a filesystem
that supports `O_DIRECT`.

On ZFS, mkfs.lustre partitions each disk after the partner booted, and
the partner's kernel does not see the new partitions. Thus `local.sh`
sets `ZPOOL=/usr/sbin/ltvm-zpool`, which rereads the partition table of
a data disk that shows none before a `zpool import`.

A cluster can run `FAILURE_MODE=HARD`. Its `local.sh` sets `POWER_DOWN` and
`POWER_UP` to `/usr/sbin/ltvm-power`, which cuts the node's power through
the host. `off` logs the node in `/root/ltvm-suite/power` on the node that
drives the suite, so `suite status` does not report that reboot as a
crash:

```bash
ltvm suite run co2 replay-single --only '0a 0b' --env FAILURE_MODE=HARD --wait
```

`cluster deploy` starts a small power service on the host for this. A
guest cannot reach another guest's QEMU, so `ltvm-power` asks the service
over HTTP at the bridge address. The service then stops the node's CPUs,
resets it and takes its links down. The guest runs no code on the way
out: no panic path, no flush, no message to its peers. The node stays off
until `on`, which boots it and returns at once, so the partner takes over
while the failed node boots. From the host, `ltvm vm power <vm> off|on`
does the same.

- The service runs as you, not as root. It accepts only requests with the
  cluster's own token and only for the cluster's own nodes. It ends a
  minute after the last node stops, and `ltvm start` and `suite run`
  start it again.
- Its paths are those of mob: `POST /v1/vms/<node>/kill` and `/start`,
  `GET /v1/vms/<node>`. In a guest, `ltvm-power status <node>` asks it.
- When `ltvm-power` cannot reach the service, it crashes the node over
  ssh instead, as older versions always did, and the kernel reboots it
  after `LTVM_POWER_OFF_SECS` (30). It says so, and so does `suite
  status`. This happens when the client is on another host
  (`--node-host`). A cluster that an older ltvm deployed needs a new
  `cluster deploy`.
- The disks lose nothing that they acknowledged. A write that the guest
  was told had completed survives even if the guest never flushed it, so
  this does not test the loss of a disk's write cache.

`cluster failover` takes a primary down by one of 5 methods, then
mounts its targets on its partner. It moves the targets with the test
framework on the first client. Thus the framework's record of the
active node stays correct for `cluster failback` and the next failover.
It returns when the mounts finish or fail. It does not wait for
recovery, because in a test recovery may never end. To wait, use
`cluster status --wait-recovery SECS`. It waits until every target is
mounted on one node and out of recovery, and every client and MDT
import is FULL or IDLE. A node that does not answer passes only as the
failed primary whose partner holds its targets. If SECS pass first, it
prints what blocked the cluster at each change, with the time, and
exits 1:

| `--how` | The primary | After the takeover |
|---------|-------------|--------------------|
| `umount` | Unmounts its targets | Runs |
| `kill` | QEMU gets SIGKILL: power loss | Is down |
| `panic` | Crashes; the host saves a vmcore | Reboots |
| `freeze` | QEMU gets SIGSTOP: a hung node (Linux hosts only) | Resumes (`--hold`: stays frozen) |
| `split-brain` | QMP `set_link off`: still runs, and MMP must refuse the takeover | Gets its link back (`--hold`: stays cut off) |

```bash
ltvm cluster failover co2 co2-mds1 --how kill --json
ltvm cluster status co2 --json --wait-recovery 300
ltvm cluster failback co2 co2-mds1
```

`split-brain` is a check of MMP, not a failover. It exits 0 when MMP
refused every mount on the partner. It exits 1, and names the targets,
when the partner mounted a target that the running primary also holds.

On macOS, `cluster failover` refuses `freeze`. A stopped QEMU reads no
packets, and socket_vmnet then stalls every VM on the host. QMP `stop`
keeps the network up, but it also stops the guest's clock. In a test on
2026-10-19, the resumed node saw no gap, and its MMP did not find the
takeover. Both nodes then kept the targets, on ldiskfs and on ZFS.

`cluster failback` starts, resumes or reconnects the primary as
failover left it. It then moves the targets back from the partner, and
it mounts a target that a failed move left mounted nowhere. When its
own mount fails, it names the targets mounted nowhere: a second
failback retries the mount, and `cluster llmount` now passes its gate.
A suite with an odd number of `fail`s (`ONLY_REPEAT=5`, HARD or not)
leaves the targets on the partner: fail back after it.

A suite, `llmount.sh` and `llmountcleanup.sh` delete the framework's
record of the active node when they start. They then act on each
primary, while the partner still holds the target. Thus `suite run`,
`cluster llmount`, `cluster llumount` and `cluster deploy --mount`
refuse while a target is on its partner, and they name the `cluster
failback` command to run.

`vm` sub-actions:

```
ltvm vm console-log   <name>    Show QEMU serial log (-f to keep streaming;
                                picks up the new log when the VM reboots)
ltvm vm crash-collect <name>    Collect the newest vmcore + run lustre_triage
ltvm vm exec          <name> CMD  Run a command in the VM (ssh; its exit status)
ltvm vm nmi           <name>    Inject NMI (panic, dump, reboot)
ltvm vm power         <name> [off|on]  Cut its power, or give it back; with
                                neither, say which it has
ltvm vm snapshot      <name>    Snapshot overlay disk (--memory: RAM too)
ltvm vm restore       <name>    Restore to a snapshot (--memory for one
                                with RAM)
ltvm vm set           <name>    Change --vcpus/--mem/--numa-nodes/
                                --numa-dist/--disk-cache/--ksm and more
                                (see --help) of a stopped VM
ltvm vm link          <name>    Take a link down or up, or add delay, loss
                                or a rate limit (shmrdmad links)
ltvm vm shmrdmad                Show, start or stop the --shmrdma daemon
```

When a guest panics, QEMU dumps its memory from the host: the guest
reserves no crashkernel memory and runs no kdump, which gives a 2 GB
guest 512 MB more RAM.  A watcher started with the VM sees the panic (a
pvpanic event on x86, the console elsewhere), writes the vmcore to
`/opt/qemu-vms/crash/<vm>/<date>/` and reboots the guest; `vm
crash-collect` copies the newest one out, even from a stopped VM, and
the dumps go when the VM is destroyed.  The dump opens in crash, drgn
and lustre-crash.  `--kdump` on `create` or `cluster create`, `ltvm vm
set <vm> --kdump on`, or `[crash] kdump = on` in /etc/ltvm.conf boots a
guest the old way instead: `crashkernel=512M` (256M for a guest under
2 GB) and kdump writing to the guest's `/var/crash`.

`vm` also answers for the top-level VM commands -- `create`, `destroy`,
`start`, `stop`, `list`, `deploy-lustre`, `llmount`, `llumount` and
`doctor`.  They were `vm` sub-actions before they were promoted, and
both spellings reach the same parser: `ltvm vm create co1-single` and
`ltvm create co1-single` are one command, flags, help and tab
completion included.

`ltvm create` and `ltvm cluster create` take `--dry-run` (`-n`): they
resolve and validate everything, print what they would make, and write
nothing. Needs no root, so it never prompts for a password.

```
$ ltvm create co1-single rocky9 --dry-run --ost-disks 3
Would create VM: co1-single
  target:  rocky9 (arch=x86_64 variant=base)
  kernel:  5.14.0-611.13.1.el9_7_lustre
  cpu/mem: 2 vcpus, 2048 MB
  disks:   1 MDT + 3 OST @ 500M each
  root:    8G
  ip:      next free (auto)
Nothing was written.  Re-run without --dry-run to create it.
```

VM names MUST start with a host tag and a number and end with a
descriptive role: `<hh><N>-<role>`.  The tag is the first two consonants
of the host's short name (`buildhost` is `bl`, `testnode` is `ts`), so a name
in a report says which machine the VM is on and two hosts never hand out
the same one: `bl1-single`, `ts2-mds`, `ts2-oss`.  The number need only
be unused on that host.  Never bare names like `testvm`.

### NVMe OSTs with T10 protection information

Use `--ost-pi 512`, `--ost-pi 4096`, or `--ost-pi mixed` when
creating a VM or cluster for ldiskfs. Mixed alternates 4096-byte and
512-byte intervals and requires at least two OSTs per OSS. `--ost-disks`
and the cluster node specs still set the counts. The namespace uses a
small part of each backing file for its eight metadata bytes per block.

```bash
ltvm create bl42-pi rocky9 --ost-disks 2 --ost-pi mixed
ltvm llmount bl42-pi
ltvm cluster create bl43 rocky9 mgs+mds+oss:bl43-srv:1:2 client:bl43-c1 \
    --ost-pi 4096 --image-lustre --mount
```

The guest config names each namespace by serial and namespace ID and
disables dm-flakey for the shape. After mounting, ltvm checks the mount
source, the kernel's Type 1 CRC protection profile and interval, and
each OST's active client checksum type. Replay and recovery suites
require dm-flakey and are refused. A subtest that calls the Lustre
framework's replay barrier reports a skip. Memory snapshots are
unavailable for NVMe devices. See the [QEMU NVMe protection documentation](https://www.qemu.org/docs/master/system/devices/nvme.html#end-to-end-data-protection).

Same-version ldiskfs suite queues route the checksum and PI subtests listed in
`ltvm_pkg/suite_shape.py` to the `pi` preset, one OST with 4096-byte
intervals. Use `SUITE@pi` or `SUITE@pi512` to select the shape for a
whole suite or combine it with `--subtests` to select a range. The
`ost_pi` shape setting also works with custom single and cluster shapes.
sanity 77f, 77l, 77n and 810 set one OST's T10 checksum type on every
OST, so they fail on a mixed layout.

```bash
ltvm suite queue --image-lustre --target rocky9 --subtests sanity=77k..77n sanity
ltvm suite queue --image-lustre --target rocky9 --subtests sanity=0a..60 sanity@pi512
```

### Memory snapshots: skip setup

`ltvm cluster snapshot co2 mounted` pauses every node, saves its RAM,
device state and disks, and resumes it; `ltvm cluster restore co2
mounted` brings the whole cluster back to that moment, Lustre still
mounted, in a few seconds (about 1 s per VM on QEMU 9, 6 to 8 s for a
two node cluster on QEMU 8.2), against about 70 s for a cleanup and
setup.  A snapshot can be restored any number of times, so take one
after `cluster deploy --mount` and restore it before each run.
`ltvm vm snapshot NAME TAG --memory` does the same for a single VM.
VMs with p2pmem, passthrough or `--ost-pi` devices are refused, as are
`--nesting` VMs on macOS, and `--nvme` disks need QEMU 11.1 or later.
Design, clocks, limits and timings:
[docs/CLUSTER_SNAPSHOTS.md](docs/CLUSTER_SNAPSHOTS.md).

### Host memory

ltvm admits guests by pooled packing unless `/etc/ltvm.conf`
chooses another mode (`[memory] packing = reserved` or `measured`,
under [Packing modes](#packing-modes)). It counts what guests use, not
their `--mem`:

- A VM a person or agent makes (`ltvm create`, `ltvm cluster create`,
  the clusters of `ltvm suite run`, other sessions' VMs) needs room for
  its worst case to start: 0.86 of its `--mem` (0.79 for a cluster
  node) while KSM is merging, which is the most a test guest was seen
  to hold, and all of its `--mem` when KSM is not. It takes most of
  that for a minute as it boots.
- After five minutes (on Linux) it counts at what guests like it hold
  on average, measured on this host once three of them run, with one
  margin shared by all. What it has swapped out is not expected back, so
  a VM idle for days takes little room. A `--no-ksm` VM needs all of its
  `--mem` to start, and then counts at the average without KSM. The
  margin always has room for one VM or one whole cluster to go to its
  worst case. Nothing ever pauses or destroys such a VM to make room.
- The guests of a running `ltvm suite queue` count at the average from
  the start, because the queue pauses or evicts its own guests if the
  host runs short.

A VM starts when the host's available memory, less the reserve (25%
of RAM, at least 1 GiB and at most 4 GiB unless `[memory] reserve`
says), holds what the running guests may still grow to and the new
one. `--wait SECONDS` waits for
room instead. Commands that wait are let in in the order they came; one
goes ahead of an earlier one only when there is room for both. On 100 GB
after the reserve that is about 133 VMs of 2.5 GB with KSM merging (77
without guest reclaim) and 51 without KSM, where the reserved count
admits 40. Started all at once, 46 fit with KSM merging and 40 without,
and more as those settle. A queue fits about 135 there with KSM merging
(78 without guest reclaim) and 52 without KSM.

Pooled packing holds the reserve back from the memory available now.
The reserved count held it back from the host's RAM (up to 8 GiB),
and only 1 GiB from what is available. So where other programs
already use memory (a desktop's browser and apps) and available
memory is what limits, pooled admits up to the reserve less 1 GiB
fewer: at most 3 GiB, about one VM of 2 GB on a host of 16 GB or more.
`packing = reserved` in `[memory]` brings the old count back.

A Mac differs in one way. Only a suite queue's guests are pooled there.
A VM you make yourself is still held to the reserved count, against the
other VMs like it and the podman machine. macOS merges no memory, so such
a VM can come to hold all of its `--mem`. A queue's guest counts at what
those guests were seen to hold on a Mac: about 940 MB for a single VM and
530 MB for a cluster node, with ltvm's own QEMU. The reserve is a sixteenth
of RAM. On a 24 GB Mac the queue ran nine VMs at once with nothing
swapped, where the reserved count admits five and no build.
`ltvm host capacity` shows how many more of each kind fit now.

The rest of this section, up to Packing modes, is the reserved count.
`create` and `start` refuse a VM when the
running guests' memory (each one's `--mem`) plus the new one would
exceed the host's RAM less the reserve.

On macOS the podman machine counts too, at its configured memory,
whether it runs or not.  A build can start it after the guests are up.
`ltvm list` shows its share.  A smaller machine leaves more for guests:
`podman machine stop; podman machine set --memory 8192`.  Below 8192 MiB
a kernel build may not fit.

A VM must also fit what the host has free now, because other programs
use memory that ltvm does not count.  Some guest memory is not in use
yet.  That memory, plus the new VM, plus 1 GiB, must fit the host's
available memory: MemAvailable on Linux, and
`kern.memorystatus_level` on macOS.  On macOS the kernel's memory
pressure must also be below critical.  `--wait` waits for these conditions too.

The reserve is what the host keeps for itself: on a Mac a browser and
the agents' apps run beside the VMs, and guests admitted into that memory send it into swap, where everything slows and
a podman machine start can time out.  An admin can change it for every
user on the host, in MiB, as a size such as `6G`, or as a percentage
of RAM:

```ini
# /etc/ltvm.conf
[memory]
reserve = 40%
```

That counts every guest at its full size, which overstates what a host
running KSM holds: guests booted from the same image share most of
their pages. An admin can let the running guests commit a multiple of
the budget, for every user on the host:

```ini
# /etc/ltvm.conf
[memory]
overcommit = 2
```

It is 1.0 unless set. A single VM must still fit the budget, and the
host wants swap behind it, because merged pages are copied apart again
as soon as guests write different data to them.  1.2 to 1.25 is a safe
start: 30+ 3 GB rocky9 guests each used 2-2.5 GB, and KSM shared enough
of that to leave Sookie about 40 GB free.

The kernel boots with KSM off.  `ltvm install` and `ltvm doctor --fix`
turn it on, now and at boot (`/etc/tmpfiles.d/ltvm-ksm.conf`), with a
scan rate that keeps up with a host full of guests: the kernel's
scan-time advisor where it has one (6.9+, Ubuntu's 6.8), and zero pages
merged.  `ltvm doctor` reports it off, or on but too slow to scan the
guests' memory in a few minutes (as Ubuntu's own settings are), and
shows how much memory it shares.  `[host] ksm = leave` in
`/etc/ltvm.conf` keeps the host's own setting.  Installing ksmtuned as well is recommended: it runs the
scanner only when memory is short, so it costs no CPU otherwise, and
ltvm leaves a host where it is active to it.

```bash
sudo apt install ksmtuned     # or: sudo dnf install ksmtuned
sudo systemctl enable --now ksmtuned
```

A VM with `--shmrdma` or a `shmnet` NIC keeps its RAM in shared memory
that KSM cannot merge, so it counts at overcommit times its size.

KSM makes timing noisy: a guest that writes a merged page waits for a
host page fault while the host copies it apart, and a test that fills
a lot of memory at once can take several times longer at random. For
timing runs, create the VM with `--no-ksm` (`create` and `cluster
create`, where it covers every node):

```bash
ltvm create co1-timing --no-ksm
ltvm vm set co1-timing --ksm on      # or off; the VM must be stopped
```

Only that VM's memory is kept out of merging (QEMU's `mem-merge=off`),
so nobody has to pause KSM on the host. It costs host memory: like a
shared-memory VM it counts at overcommit times its size. `ltvm list`
marks it `no-ksm` (`no_ksm` in `--json`). On macOS, which has no page
merging, the flag is accepted and does nothing.

Memory a guest frees (page cache it drops, test files it deletes,
processes that exit) goes back to the host. Each VM has a
virtio-balloon device with free page reporting: the guest kernel tells
QEMU which 2 MiB blocks it has free, and QEMU gives them back to the
host. The balloon is never inflated, so the guest keeps all of
`--mem`. Without it, a guest that wrote 1 GB to tmpfs and deleted it
kept that 1 GB on the host; with it, the host had about 750 MB of it
back within ten seconds. On a host with KSM on, a queue of sanity,
sanityn and recovery-small held the same with it or without, because
KSM already merges most freed guest memory as zero pages; with KSM off,
a guest running sanity held 63% of its `--mem` with it against 72%
without. It did not slow the tests. A Mac needs ltvm's own QEMU for it
(`ltvm doctor` says when it is out of date); there a forked VM running
recovery-small held a fifth less.
`--no-page-reporting` leaves the device off
(`create` and `cluster create`), and an admin can turn it off for
every VM that does not ask for it:

```ini
# /etc/ltvm.conf
[memory]
page_reporting = off
```

```bash
ltvm vm set co1-single --page-reporting off   # on, off or default
```

About half of a test guest's free memory is in blocks smaller than 2
MiB, because Lustre's slab objects are spread across it, so reporting
alone leaves that half with the host. Guest reclaim, on by default, adds
two guest kernel arguments: `page_reporting.page_reporting_order=3`,
which reports free blocks down to 32 KiB, and `init_on_free=1`, which
zeroes pages as they are freed so KSM can merge what is left. On Sookie,
with KSM on, a 2 GiB guest running the review suites held 27% of its
`--mem` with them against 47% without (a cluster node 22% against 28%),
and the tests took the same time. `--no-guest-reclaim` leaves them out
for one VM (`create`, `cluster create`), `[memory] guest_reclaim = off`
for the host, and `--kernel-args` can override either argument:

```bash
ltvm vm set co1-single --guest-reclaim off    # on, off or default
```

`init_on_free=1` also has the kernel zero all of the guest's memory as it
boots: a 4 GiB rocky9 guest is up in 11 to 13 s with it and in 4 s without.
`--no-init-on-free` (`create`, `cluster create`; `ltvm vm set NAME
--init-on-free off`) leaves out that argument alone. It helps with a VM
that you expect to reboot over and over. Do not use it otherwise: the
guest then holds more of the host's memory for as long as it runs (35% of
its `--mem` against 27% in the runs above).

#### Packing modes

`[memory] packing` is `pooled` by default; `reserved` is the
count above. The reserved count keeps a developer's machine safe, and
it leaves a host that runs nothing but test VMs (a CI host, a shared
build box) mostly empty: with KSM merging, a guest running the review
suites holds a little under half of its `--mem` on average. Such a host
can admit guests by what they hold instead:

```ini
# /etc/ltvm.conf -- only on a host that does nothing but run VMs
[memory]
packing = measured
```

Then a VM starts when the host's available memory holds, after the
reserve, both what the new VM is expected to take at its peak
(`packing_hold` of its `--mem`, 0.5 unless set) and what the running
VMs may still grow into (each one's expected peak less what it holds
now: its PSS, or its RSS when another user's PSS cannot be read). A
VM with `--no-ksm` or shared memory is expected to take all of its
`--mem`. Nothing starts while the kernel reports memory pressure (PSI
`some avg10` above `packing_psi`, 5% unless set), and the running VMs'
`--mem` together never passes `packing_cap` times the budget (3 unless
set, or `overcommit` if that is larger), whatever they hold. Without
memory pressure, the memory check admits every VM the reserved count
would admit.

The hold only holds with KSM merging, so the mode needs KSM running on
the host; without it ltvm says so and uses the reserved count.

Packed by memory, a host runs more guests than its CPUs keep up with,
so CPU is checked too: the running VMs' vCPUs together stay within
`packing_vcpu_ratio` times the host's CPUs (1 unless set), and nothing
starts while CPU PSI `some avg10` is above `packing_cpu_psi` (5% unless
set). On a 28-thread host, tests ran at full speed with 0.8 vCPUs per
thread; at 1.0 to 1.3 the same tests took 1.6 to 2.4 times as long and
burned two to three times the CPU. `--wait` waits for all of it, and
`ltvm list` shows the mode next to the budget. It is not for a
desktop: the guests then hold most of the host's memory, and a burst
in one can push the host into swap.

`packing = pooled`, the default, sizes a suite queue's room from how
much its guests' holds vary rather than from a fixed share, and adds a
way out when that goes wrong. Guests do not all reach their peak at
once, so it counts each queue guest at what a guest of its kind holds
on average while tests run, and keeps one margin for all of them:
three standard deviations of their summed hold, plus what they may
grow in the few seconds before anything can react. On 100 GB, that is
about 78 queue guests of 2.5 GB, 98 of 2 GB or 104 cluster nodes of
2 GB with KSM merging, and 52 of 2.5 GB without KSM, where measured
would fall back to 40. Guests booted with guest reclaim (see above)
hold less, so a queue of them fits about 135 of 2.5 GB, 170 of 2 GB or
209 cluster nodes of 2 GB with KSM merging. Any other guest counts at
its worst case until it has run five minutes (on Linux), and then as a
queue's does. When settled guests hold more than the averages ltvm came
with, their own average counts; when they hold less, it is blended with
ltvm's, and never taken more than a standard deviation lower, since an
idle VM may start a test.

It does not need KSM: it reads whether KSM is merging and takes the
shares to match. KSM counts as merging when it is on and either the
memory it saves (`pages_sharing` plus `ksm_zero_pages`) is at least
15% of the QEMUs' resident memory, or it scans fast enough to cover
that memory within 300 seconds, the line `ltvm doctor` reports past.
With no guests yet, the scan settings decide: whether a scan of the
host's memory takes at most 300 seconds. Other QEMUs count at what they
hold, and may take a quarter of the rest of their `-m`
(`packing_foreign`). Build containers (`ltvm build`, a deploy that
rebuilds) count at 2 GiB, or at what they hold plus a quarter once that
is more, never over their memory limit, and may take up to
`packing_build_mb` (8 GiB). The margin has room for whichever may still
take the most: one VM, one cluster, one build, or the other QEMUs
together. `packing_others` sets
the worst case of a running guest nobody evicts, as a share of its `-m`
(0 for what it holds now).

What it adds over measured is a watcher in `ltvm suite queue`, which
reads MemAvailable, memory PSI and swap-out every 2 seconds:

The watcher's lines come from the reserved count's reserve (25%, at
most 8 GiB), not pooled admission's 4 GiB, so a 100 GB host keeps its
8, 4 and 2 GiB lines.

- Under the soft line (that reserve, unless `packing_soft` says), or
  swapping out faster than `packing_swap_soft` MB/s, the queue starts
  nothing.
- Under the hard line (half the reserve), it pauses a build container
  the queue's own deploy started, or the queue's guest with the least
  work to lose (QMP `stop`; a cluster pauses whole). It resumes it when
  memory comes back.
- Under the kill line (a quarter of the reserve), or after a pause of
  `packing_pause` seconds (60) that did not help, it destroys that
  guest and runs the job again from the start. That is an eviction: it
  is not a failure, and a job evicted `packing_evictions` times (2) is
  not evicted again. The summary counts evictions and the test time they
  threw away.

Only the queue's own guests and build containers are paused or
evicted. A developer's VM, another session's VM or build, and a queue
job already evicted `packing_evictions` times are never touched. When
the host is short and the queue has nothing left it may pause or
evict, it starts nothing more and says so in its log. Each setting is in
`[memory]` (`packing_k`, `packing_soft`, `packing_hard`, `packing_kill`
as MiB, `NG` or `N%`, and the rest in
[memory-admission.md](docs/internals/memory-admission.md) and
[queue-host-sharing.md](docs/internals/queue-host-sharing.md)), and
`LTVM_SITE_CONFIG` points one run at its own file.

A queue's guests are admitted on the CPU the host burns, not on the
vCPUs handed out: a guest running tests burns about 0.7 of a host CPU
whatever its vCPU count. A queue VM starts when the host's busy share over the last 2 seconds,
plus the 0.72 CPU a single VM is expected to use (0.62 for a cluster
node), stays within `packing_cpu_target` (85%) of the CPUs, and CPU
PSI `some avg10` is under `packing_cpu_psi` (20% in this mode). The
running VMs' vCPUs only have a loose ceiling, `packing_vcpu_ratio`
times the CPUs (8 in this mode). On a 128-thread host with 100 GB that
does nothing else, memory binds first: about 71 single VMs of 2.5 GB
with KSM merging, where the CPU rule would allow about 150. Any other
VM is held only to that vCPU ceiling, so a busy host does not stop a
person's `ltvm create`, as under the reserved count.

### Forked suite workers

New `ltvm suite queue` runs use mounted templates for eligible single-VM
and cluster ldiskfs jobs. The queue checks the selected QEMU for KVM,
private RAM, device migration, private networking, and the private
page reporting patch. The ltvm Linux QEMU package provides
these capabilities. Each fork gets private disk overlays, private RAM
writes, an isolated network and fresh SSH host keys. Memory admission
uses the template's measured working set for the first launch, then
uses the measured memory of that worker with room for growth.

A Linux host forks guests of its own architecture, x86_64 or aarch64.

On an Apple silicon Mac aarch64 targets fork too, with ltvm's QEMU. Each
fork counts at its whole `--mem` there: macOS does not merge equal
memory, and a guest running tests soon writes to nearly all of its own.
So forks save a Mac the time to boot, deploy and mount, not memory.
Templates and forks boot without nested virtualization, which QEMU cannot
restore reliably. For a suite that needs `/dev/kvm` in the guest, pass
`--create-opt=--nesting`, which gives its jobs ordinary VMs.

A `--timewarp` queue forks its jobs too, from the same templates
([Timewarp](docs/TIMEWARP.md#forked-workers)). `--snapshots` turns
forking off.

The queue skips mounted templates when the host fails the capability
check or a job needs ZFS, NVMe or protection information disks, IPv6,
a shared network or extra NICs other than a cluster's own shmrdmad.
Suites that format, mount or reboot nodes can still use mounted templates.
The queue explains the fallback once. `--dry-run` shows which jobs can
use mounted templates on a mixed plan.

For clusters without a mounted template, the queue calls `cluster create`
with its usual boot sharing rules. For example, the matching clients of
a ZFS cluster can start from the same boot before Lustre is deployed.
Each node gets its own disks and identity. The queue never forks a
mounted template from a shared boot. Use `--no-fork` to disable both
forms of sharing and boot each node independently. Scripts can still
pass `--fork`. A resumed queue keeps its saved setting unless given `--no-fork`. Standalone
`ltvm suite run` continues to run on the VM or cluster you supply.

Single VM shapes with only a few jobs share one base template, which has
Lustre deployed but not mounted and the disks of every shape. Each of
their jobs mounts its own layout, so `lsblk` there shows disks the
job does not use.

On a cold queue, eligible jobs wait for their template.
The queue builds the needed templates in parallel within its VM and
cluster limits and reserves each source's full RAM, ordinary disks
and the additional template files. Once the template is ready,
worker disk forecasts cover its private overlay writes.
A failed restore returns the job to admission as an ordinary VM.
The queue cancels preparation when no remaining job needs the template.
A cluster fork gives all its nodes one private Ethernet segment with
the template's internal addresses and NIDs. A single fork keeps its
template address inside its own network and gets a separate loopback
SSH forwarding port.

A worker's clocks resume at the values its template was saved with, so
its uptime starts there. The wall clock is then set to the host's
before the job starts, to within about a second. Where Lustre has a
`ping_interval` parameter, the step waits about 2 seconds for client
pings, so the server does not evict them for the time they were saved.

A VM or cluster created with `--shmrdma`, `--nic shmrdma` or `--nic
shmnet` (through `--create-opt` or `--cluster-create-opt`) forks too.
Each fork gets a `shmrdmad` of its own, which ends with it, because all
forks of a template have the same addresses. The daemon needs RAM it can
share with the guests, so each VM starts with a full copy of the
template's RAM instead of a private mapping of it, and counts at its
whole `--mem`. In a cluster's guests the private segment is eth1, which
`--shmrdma` uses in place of eth0, and the extra NICs start at eth2.

KSM merges the memory a fork has written, unless the queue was given
`--no-ksm`. Pages it has not written stay shared with the template.

The memory a fork gives back splits its RAM into many small mappings, up
to 32 per MiB, and QEMU aborts when it reaches the host's
`vm.max_map_count`. `ltvm install` and `ltvm doctor --fix` raise that to
1048576, now and at boot (`/etc/sysctl.d/00-ltvm-map-count.conf`), enough
for guests of up to 31.5 GiB. They leave a higher value alone, and write
no file where another sysctl.d file sets the limit. The kernel's default
is 65530; a fork that could pass the host's limit gets a warning when it
starts.

One thing differs in a forked guest. It boots without `init_on_free=1`,
which ordinary VMs get on a host with KSM: in a fork it costs guest CPU
and saves little memory. So a test that reads freed memory may see its
old contents in a fork and zeroes in an ordinary VM.

Templates are stored in a per-user cache under the VM overlays directory.
Later queues can reuse a template with matching QEMU, kernel, image,
Lustre build and mount settings, made by the same ltvm code on the same
host kernel and CPU with the same `/etc/ltvm.conf` settings for guests.
A template is not used after its Lustre tree was edited: a new one is
made, which builds the tree first. A fork-enabled queue prunes templates
that no longer match once no workers use them.
A template that no queue has used for 15 minutes is removed, also when no
other queue runs. Set `LTVM_FORK_CACHE_IDLE` to another number of minutes,
to 0 to keep none once a queue has ended, or to `never`.
The cache limit defaults to a quarter of its filesystem size, up to
128 GiB. Set `LTVM_FORK_CACHE_LIMIT` to a size such as `64G` to change
the limit. The queue evicts the least recently used idle templates to
make room for new templates or to satisfy disk admission.

### Several suite queues on one host

Suite queues running on the same host share it by weight. Each running
queue is entitled to its weight over the sum of the weights
(`ltvm suite queue --weight W`, default 1) of what the queues may use:
the memory pooled packing would still admit plus what the queues' own
guests count at, and the CPU under `packing_cpu_target`. A queue's use
is the larger of its share of that memory and its share of that CPU.
VMs that are not a queue's (`ltvm create`, clusters, builds, other
users' QEMUs) are admitted as before and leave the queues less.

A queue that needs less than its share leaves the rest to the others.
When room frees, the queue furthest below its share gets it: a
queue's new VM waits while another queue that is waiting for room
uses less per unit of weight, unless there is room for both. A queue
over its share also gives up a VM when its job ends, instead of
running its next job there. So a second queue started on a host the
first has filled reaches its share as the first queue's jobs finish.
Nothing is evicted to make room for it.

Queues find each other in `/var/tmp/ltvm-queues`, shared by every user
like the build slots (`[memory] queue_registry` moves it). A queue that
has died drops out on its own, and one whose entry cannot be read
counts as ordinary load.

Two commands report what a scheduler above ltvm needs. Both take
`--json`, with stable keys documented in
[queue-host-sharing.md](docs/internals/queue-host-sharing.md):

```bash
ltvm host capacity            # memory free to admit and what holds the
                              # rest, KSM, CPU headroom, how many more
                              # 2 GiB VMs or cluster nodes fit now, and
                              # each running queue's weight, share and use
ltvm suite queue --status DIR # jobs done, running, waiting, failed; work
                              # left in VM-minutes; estimated finish at
                              # its current machines; target if set
ltvm suite queue --status     # every queue running on this host
```

For the results, `ltvm suite results DIR` prints a queue's or a run's
outcome and failures as JSON, and `ltvm suite logs DIR [SUITE
[SUBTEST]]` lists, searches or prints its logs, down to a subtest's part
of each node's serial console. `--full-results` keeps more of each
failure. See [docs/CI_RESULTS.md](docs/CI_RESULTS.md) for the document
that a CI system reads.

If a queue cannot save a known crash dump, it keeps the machine and
reports the copy error. Save the dump before destroying the machine.
The flake runner and upgrade chains also check for host dumps at teardown.

Every deploy sends the modules without their debug info, about 300 MB
that tests which reload Lustre would otherwise keep in each guest's page
cache. The staging and the build tree keep theirs, which is what crash
analysis reads. `LTVM_DEPLOY_STRIP_MODULES=0` sends it.

### Chasing a flaky subtest: suite flake

`ltvm suite flake SUITE SUBTEST --lustre-tree DIR --workers N` runs a
subtest over and over on N short-lived VMs or clusters until it fails,
then keeps the failing machine paused with its logs, its Lustre debug
buffer and, with `--dump`, a memory dump of every node.  It reports the
iterations to the first failure with an interval for the rate, or, run
for a fixed number of iterations, the failure rate with a confidence
interval, and counts VMs that die or lose ssh apart from the failures.  See
[docs/FLAKE_FARM.md](docs/FLAKE_FARM.md).

### Bisecting a regression: ltvm bisect

`ltvm bisect commits` finds the first commit a test fails on. Each
round it tests `--ways` commits that cut the remaining range into equal
parts, so 8 a round finds one commit in 3,000 in about 4 rounds instead
of 12. Each commit is built in a git worktree of its own beside your
checkout (your checkout is not touched; later builds are incremental and
ccache shares objects between worktrees) and runs on VMs that one `ltvm
suite queue` per host makes and destroys, so memory and disk admission
and crash capture work as for any queue.

```bash
ltvm bisect commits --lustre-tree ~/lustre-release --good v2_17_50 \
    --bad master --suite sanity --only 56c --ways 4 --dry-run
ltvm bisect commits ... --fail-rate 0.5   # a flaky test: more runs a commit
ltvm bisect commits ... --script check.sh # run a script on the mount instead
ltvm bisect commits ... --host local:vms=2 \
    --host me@big,dir=/scratch/bisect,ltvm=/scratch/ltvm/ltvm,vms=8
                                          # at most 8 VMs, as big has room
ltvm bisect status DIR                    # verdicts so far, the report
ltvm bisect stop DIR; ltvm bisect resume DIR
ltvm bisect subtests --lustre-tree ~/lustre-release --suite sanity \
    --subtest 857 --candidates '51a..56c'  # which earlier ones it needs
```

A run is a pass, a failure, a skip, a missing subtest or an
infrastructure failure, and only passes and failures decide a commit. A
commit that does not compile is skipped, as `git bisect skip` does, and
the report says when skipped commits leave a range rather than one
commit. The good and bad commits are run first, and the bisect stops if
the test fails on the good one or passes on the bad one. With
`--fail-rate` (how often one run fails on a bad commit), a commit is
good only after enough passes, each on a fresh VM, and the last good
commit gets more runs at the end so that the answer holds with
`--confidence` (0.95) over the whole search, given one regression in
the range. A fresh run after a commit's first starts from a memory
snapshot of that commit's machine, saved right after its first mount,
rather than creating, deploying and mounting a new VM (see
[docs/CLUSTER_SNAPSHOTS.md](docs/CLUSTER_SNAPSHOTS.md));
`--no-snapshots` turns that off, and shapes or hosts that cannot take
snapshots run as before. Everything goes in the
bisect directory: `bisect.json`, `bisect.log`, `builds/`, each round's
queue under `rounds/`, and `report.json` (`ltvm bisect status DIR
--json`). Exit 0 means one first bad commit was found; 4 a range, or a
commit that passed above the first failure (not one regression); 3 that
the endpoints did not hold; 1 that a host stopped answering mid-round,
to be resumed.

`ltvm bisect subtests` answers a different question with the same
machinery: a subtest fails in a long run and passes alone, so which
earlier subtests does it need? It runs cases (some of the earlier
subtests, then the failing one, in the suite's order, each on a fresh
VM or a restore of the commit's snapshot), several a round, and narrows the set by delta debugging until no
single subtest can be dropped. It first checks that the subtest fails
after all the candidates and passes alone. The answer is an `ONLY` list
to rerun.

### Timewarp: skip the idle time of a VM

With timewarp the guest's clock jumps over the time in which nothing in the
VM has work to do, so mounts, recovery tests and anything else that mostly
waits for timers finish sooner:

```bash
ltvm create co1-clock rocky9 --timewarp   # a VM that has it on
ltvm vm timewarp co1-clock off            # and off again; `on` the same way
ltvm llmount co1-clock --timewarp         # for one command; or --no-timewarp
```

It is for one VM that holds the client and the servers, never for nodes
that talk to each other: their clocks would drift apart, and ltvm refuses
it for a cluster. The guest's date runs ahead until Lustre is unloaded, and
times taken in the guest are not real ones, so leave it off for performance
numbers. `deploy-lustre --mount`, `llmount`, `llumount`, `vm exec` and
`suite run` follow the VM's setting; `suite queue --timewarp` is for the
single VM jobs of a queue. `ltvm create` prepares every single VM for it
where the target and the host allow, with the kernel arguments `nohz=on`
and, on x86_64, `ibt=off`; `--no-timewarp` leaves them out. See
[Timewarp](docs/TIMEWARP.md) for what to know before using it, the targets,
and what it gains.

### Fast networking between VMs: shmrdma

`--shmrdma` gives a VM an RDMA device whose transfers to other VMs on
the host are one memcpy by a host daemon ltvm runs, and LNet comes up
on o2ib over it: about 25 GB/s between two VMs where the bridge gives
1 GB/s.  `--nic shmnet` puts a virtio-net NIC on the same daemon's
switch instead of the bridge, and TCP programs can use the RDMA
device through SMC (`smc_run CMD`).  See [docs/SHMRDMA.md](docs/SHMRDMA.md).

```bash
ltvm cluster create co2 mgs+mds+oss:co2-srv:3 client:co2-c1 --shmrdma
ltvm cluster deploy co2 --build <tree> --mount
```

### PCI P2PDMA memory: --p2pmem

`--p2pmem SIZE` gives a VM PCI peer-to-peer DMA memory, the kind a GPU
or an NVMe CMB provides, for testing Lustre's P2PDMA direct I/O without
the hardware.  A process maps it from
`/sys/bus/pci/devices/<bdf>/p2pmem/allocate`, and a shmrdma device can
DMA to and from it, so an o2ib transfer from that memory really moves
the data.  On a cluster it goes on the client nodes.  See
[docs/SHMRDMA.md](docs/SHMRDMA.md#p2pdma-memory---p2pmem).

```bash
ltvm cluster create co3 mgs+mds+oss:co3-srv:2 client:co3-c1 --shmrdma --p2pmem 64M
```

### vhost-net

On Linux, ltvm's virtio-net NICs use the kernel's vhost-net datapath
(`vhost=on`) whenever whoever runs QEMU can open `/dev/vhost-net`: the
user on a host set up for unprivileged VMs (usually through the `kvm`
group), root otherwise.  Where it cannot, VMs run without it, as
before.  `ltvm install` loads `vhost_net`, makes it load at boot, and
gives the `ltvm` group read-write access to the device (a udev rule,
`/etc/udev/rules.d/70-ltvm-vhost-net.rules`, applied at once), as it
gives that group the VM directories.  `ltvm doctor` reports the
module and the device's group and mode against that, and `--fix` sets
them; a host whose admin blocks the module with a modprobe
`install ... /bin/false` rule keeps it blocked.  To turn it off for every user:

```ini
# /etc/ltvm.conf
[network]
vhost_net = off
```

or `LTVM_VHOST_NET=off` for one command.

### Disk cache mode

Every VM disk ltvm attaches (the root overlay, the MDT/OST disks and
the NVMe disks) is opened with QEMU's `cache=unsafe` unless asked
otherwise.  Under the other modes QEMU turns each guest flush (fsync,
a journal commit) into an fdatasync on the host, and a sanity run spent
7% of its time waiting in them.  With unsafe the guest still issues its
flushes and sees them complete in order; only a host crash can lose
what it wrote, and a test VM is thrown away anyway.  A failover pair's
shared disks are the exception: two QEMUs open them, so they are
always `cache=none`.

`--disk-cache MODE` on `create` or `cluster create`, or `ltvm vm set
NAME --disk-cache MODE` on a stopped VM, picks another mode (none,
writeback, writethrough, directsync); `--disk-cache none` keeps the
host page cache out entirely, for measuring a real device.  To change
the default for every VM on a host:

```ini
# /etc/ltvm.conf
[storage]
disk_cache = writeback
```

### Shared host: hot and cold artifact storage

On a host several people use, keep one artifacts tree for everybody,
in two parts: **hot** on fast (SSD) storage for the targets in use --
the base images VM overlays read as backing files, the kernel build
trees every Lustre build reads, the kernel ccache -- and **cold** on
big, slow (HDD) storage for inactive targets and old releases.

```bash
# both owned by the ltvm group, setgid, with a default ACL so that
# everything created inside stays writable by the whole group
sudo install -d -o root -g ltvm -m 2775 /var/cache/ltvm /mnt/data/ltvm
sudo setfacl -m g:ltvm:rwX -m d:g:ltvm:rwX /var/cache/ltvm /mnt/data/ltvm
```

```ini
# /etc/ltvm.conf
[storage]
hot = /var/cache/ltvm
cold = /mnt/data/ltvm
```

`hot` replaces the default `<repo>/artifacts` for every user;
`LTVM_ARTIFACTS_DIR` still wins over it, for one user or one command.
`cold` is optional.  A relative path is ignored with a warning.  `ltvm
doctor` reports both: where each comes from, whether it exists, is
writable by you and is group-shared, and its free space.  A cold
directory that is configured but missing is an issue -- usually an
unmounted disk, so ltvm never creates it.

Archiving is invisible to everything else:

```bash
ltvm target archive rocky8              # every arch; or --arch x86_64
ltvm target restore rocky8
```

`archive` moves `<hot>/rocky8/<arch>` to the same path under `cold` and
leaves a symlink in its place, so builds, `create` and existing VMs keep
finding it (more slowly); `restore` moves it back.  `ltvm build status`
and `ltvm target list` mark archived targets cold and say where they
are (`storage` and `cold_path` under `--json`).  A move between filesystems copies to a
temporary name, checks the copy (names, sizes, nanosecond mtimes, link
targets), switches over, and only then deletes the original; any failure
before that -- a full disk, say -- removes the partial copy and leaves
the original as it was.  Free space and permission to delete the
original are checked before anything is copied.

Both refuse while a VM uses the target -- its `.info` names an `IMAGE`
or `KERNEL` there, or its overlay is backed by an image there -- and
list the VMs.  `--force` goes ahead for **stopped** VMs: on archive they
keep their paths, which now lead through the symlink; on restore any VM
that names the cold path (a `create --image` through the symlink) has
its `.info` rewritten and its overlay rebased (`qemu-img rebase -u`).  A
**running** VM always blocks the move, `--force` or not: stop it first.
`target fetch` refuses an archived target (tar would replace the
symlink); restore it first.  Do not build into a target while it is
being archived.

Why setgid and group-writable, and not the sticky bit that
`/opt/qemu-vms` uses: rebuilding a kernel or image, pruning with `ltvm
clean`, fetching a newer release and archiving all replace or delete
files another member made, which the sticky bit forbids.  Commands that
write artifacts (`build
all/check/container/kernel/image/zfs/mofed-kmods/release`,
`target build/fetch/clean/delete/archive/restore`, `clean`) leave the group bits out of their umask when the hot or cold
directory is shared, and run build containers with `--umask 0002` and
`CCACHE_UMASK=002`, so this holds even without the default ACL.  VM
commands keep your own umask: an overlay must not be group-writable.

### Running VMs without sudo

`ltvm install` sets a Linux host up so that members of the `ltvm` group
create, start, stop and destroy VMs -- clusters included -- with no root
at all.  QEMU runs as the user and attaches to the VM bridge through
QEMU's setuid `qemu-bridge-helper`; the VM directories under
`/opt/qemu-vms` belong to the group.  The installing user is added to
the group (log in again afterwards); add others with
`sudo usermod -aG ltvm,kvm <user>`.

`ltvm doctor` says whether this works for you.  Without a bridge helper,
ltvm falls back to elevating the individual host operations through
sudo.  The sticky bit on the VM directories stops one member from
deleting another's VM files.

A NIC on one of the host's own devices needs the admin to name the
device once; VMs then use it without root, after reboots too:

```bash
sudo ltvm install --allow-nic tcp:lan=eno1               # an interface or bridge
sudo ltvm install --allow-nic passthrough:0000:02:00.1   # a PCI device
```

The first puts VMs of the `ltvm` group on that network with any MAC
address.  The second binds the device to vfio-pci, takes it away from
the host, and lifts the group's limit on locked memory.  `ltvm
uninstall` undoes both.  A `passthrough` device that was not named this
way still works through sudo, with QEMU running as root.

Linux VMs on `fcbr0` reserve their IPv4 addresses in shared host state
under `/opt/qemu-vms`, including when their VM directories differ. ltvm
checks the bridge for address conflicts during creation and before a
guest starts. A stopped guest keeps its addresses until it is destroyed.
If you cannot use that state, for example before `ltvm install` has made
it, ltvm warns once and picks an address that no running guest answers on.

An unprivileged QEMU starts in a systemd user scope of its own,
`ltvm-<name>-<time>-<random>.scope` in `ltvm-guests.slice`, when the
user has a systemd manager that outlives the login: linger is on, or
ltvm already runs under the manager.  Without linger the manager stops
at logout, so a guest started from a login stays in the login's
session.  QEMU daemonizes but keeps its caller's cgroup, so a guest
started from a service, or from a tool that runs in a transient scope,
would otherwise be killed whenever that unit is stopped.
`LTVM_GUEST_SCOPE=0` turns it off; a manager that refuses the scope
gets the plain launch.

### Agent/session ownership

Every new VM records an advisory `owner_id` for lifecycle reconciliation.
Controllers should export a durable session ID; normal commands need no new
arguments and fall back to a typed per-invocation process ID:

```bash
export LTVM_OWNER_ID=patch-watcher:session-7f9c
ltvm create co1-single
ltvm list --json                    # each VM has owner_id (or null for legacy)
```

`--owner ID` and `--owner-id ID` override the environment for both `create`
and `cluster create`. See [VM ownership metadata](docs/VM_OWNERSHIP.md) for the
precedence, persistence, cluster propagation, and JSON contracts.

### Claiming VMs

Sessions sharing a host claim the VMs they are using, so one does not
deploy over another's test run:

```bash
ltvm claim co1-single --ttl 4h      # `ltvm claim` alone lists claims
ltvm release co1-single
```

`deploy-lustre`, `llmount`, `start`/`stop`/`destroy`, `vm
exec/link/snapshot/restore/nmi/crash-collect/set`, `suite run` and the
cluster commands refuse a VM
that another live session claimed; `ltvm release --force` breaks a claim.
An agent session's `deploy-lustre` claims an unclaimed VM.  Claims live in
`/opt/qemu-vms/claims` (mode 1777), which `ltvm install` and `ltvm doctor
--fix` create.  See [VM ownership metadata](docs/VM_OWNERSHIP.md#claims).

## Tab completion

`ltvm install` installs tab completion for every shell it finds on the
host -- bash, zsh and fish -- into that shell's system completion
directory. Open a new shell afterwards to pick it up.

```bash
ltvm completion                      # print the code for $SHELL
ltvm completion --shell zsh          # ...or for a named shell
sudo ltvm completion --install       # (re)install system-wide
sudo ltvm completion --uninstall     # remove it
ltvm doctor                          # notes missing/stale; --fix installs
```

To keep it in your own dotfiles rather than system-wide, add
`eval "$(ltvm completion)"` to `~/.bashrc`; for zsh, save
`ltvm completion --shell zsh` as `_ltvm` somewhere on your `fpath`.

Completion is dynamic, not a static word list -- it reads the same
sources the commands do, so it offers your actual targets, VMs,
clusters, kernels and variants:

```bash
ltvm build kernel roc<TAB>              # -> rocky8 rocky9 rocky9-64k rocky10
ltvm build kernel rocky8 --kernel <TAB> # -> only rocky8's kernels
ltvm deploy-lustre co<TAB>              # -> your VMs
ltvm cluster exec co2 <TAB>             # -> that cluster's roles, then nodes
ltvm vm restore co1-single <TAB>        # -> that VM's snapshot tags
```

## Agent skills

`ltvm install` links this repo's agent skill (`skills/ltvm/`) into
`~/.claude/skills`, and into `~/.codex/skills` when Codex is installed, so
Claude Code and Codex know how to drive ltvm. Under `sudo` the links are
made for the invoking user, not root.

```bash
ltvm skills              # link them (also done by `ltvm install`)
ltvm skills --uninstall  # remove the links this checkout made
ltvm doctor              # reports missing links; `--fix` makes them
```

The skill's `SKILL.md` has the ordinary session; the files in its
`references/` hold the rest, one per task, and an agent reads one when it
needs it.

They are symlinks into the checkout, so `git pull` or `ltvm update` keeps
them current. A skill directory of the same name that you wrote yourself
is never replaced.

## Telemetry

ltvm sends an anonymous check-in once a week so we can tell whether
anyone is using it, and which parts. It carries:

| | |
|---|---|
| a random install ID | minted once, not derived from anything about the host |
| the ltvm version | so we know when an old code path can go |
| host facts | OS + version, arch, WSL or not, Python, QEMU, and RAM as a *bucket* rather than an exact number |
| usage counts | which commands ran, against which targets, with which options, and how many of each succeeded or failed |
| who ran them | how many runs came from a terminal (`human`), an AI coding agent (`agent`), a CI job (`ci`), or none of these (`script`) |
| CI system | for CI runs, how many came from each CI system, named from a fixed list (`github`, `gitlab`, `jenkins`, ..., `other`) |

No hostnames, usernames, paths, VM or cluster names, Lustre tree
identity, git branches, environment variables, command lines, or IP
addresses. No error messages and no failure *reasons* -- only counts,
because a reason is a string built where the paths live. Target and
variant names outside the shipped set arrive as `other`, so a target
you added yourself does not name your site. An agent is recognised by
the variables Claude Code, Codex and Gemini CLI set for the commands
they run; only whether they are present is used, never their values.

The server records a *hash* of the source address so distinct networks
can be counted; the address itself is never stored.

```bash
ltvm telemetry show      # the exact payload a check-in would send
ltvm telemetry status    # on/off, install ID, when it last sent
ltvm telemetry off       # opt out
```

`ltvm telemetry show` prints the literal JSON, so what leaves your
machine is something you can check rather than something we assert.

Three ways to turn it off, in precedence order:

| | scope |
|---|---|
| `LTVM_TELEMETRY=0` (or `off`, `no`, `false`) in the environment | one command or one CI job |
| `/etc/ltvm.conf` with `[telemetry]` / `enabled = false` | every user on the host |
| `ltvm telemetry off` | you |

The site-wide file can only ever disable, and a user cannot override
it -- an opt-out someone could silently undo would not be one. If the
file cannot be read or parsed, telemetry is off.

The first check-in goes out on the first run, alongside the notice.

A host whose ltvm runs each start from an empty home (an agent service
that gives every run a fresh container, say) would otherwise be a new
install on every run. Its admin can give the host one install ID and
one shared schedule in `/etc/ltvm.conf`:

```ini
[telemetry]
# python3 -c 'import uuid; print(uuid.uuid4())', once
install_id = <that uuid>
# optional: last send time and counters, writable by every user here
state_dir = /var/lib/ltvm-telemetry
```

The ID is used as it stands and never copied into a user's config, and
with it set no notice is printed. Only a random (version 4) UUID is
accepted. `state_dir` takes effect only alongside `install_id`; without
it each user keeps their own schedule, as before.

## More

To work on ltvm itself, start with [CLAUDE.md](CLAUDE.md): the rules for
any change, and which file under [docs/internals/](docs/internals/)
describes each part. Agents that use ltvm get what they need from the
`ltvm` skill above, which `ltvm install` links into their skill
directories.

ltvm carries patches to QEMU.
[docs/UPSTREAMING.md](docs/UPSTREAMING.md) lists the ones that could
go upstream.

## License

BSD 3-Clause.  See [LICENSE](LICENSE).
