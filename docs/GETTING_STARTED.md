# Getting Started with ltvm

This guide walks through common workflows, from the simplest
path to more advanced setups.

## Prerequisites

- Linux host, or WSL2 on Windows 11 (see "Running on Windows
  (WSL2)" in README.md for the settings it needs)
  or an Apple Silicon Mac (see "Running on macOS" there)
- podman installed
- Python 3.10+.  EL8/EL9 ship an older `python3`; there `sudo
  ./ltvm install` installs python3.11 and its PyYAML, and ltvm
  restarts itself under that Python from then on
- Root access (for VM lifecycle)

Run the one-time host setup from the checkout (no sudo on macOS):

```bash
sudo ./ltvm install
```

This installs ltvm's Linux QEMU package, configures the network bridge
and dnsmasq, sets up SSH keys, and puts `ltvm` on your PATH.

`ltvm update` reruns setup when needed. On supported Linux hosts, `ltvm
doctor` offers to install the recommended QEMU package when the emulator
is older. Press Enter to accept. Doctor uses the existing `update_check`
mode. The `auto` mode applies the update at a terminal and `never` gives
the manual command. In CI, without a terminal, or with `--json`, `--fix`
or `--no-update`, the QEMU offer gives the manual command.

A QEMU upgrade activates a separate installation for future launches, so
guests that are already running keep their current QEMU. On their next
start they use the new QEMU and boot from their existing disks. Memory
snapshots of a VM that records its machine type (`MACHINE=` in its
`.info`, set by `ltvm create`) restore on the new QEMU. Those of a VM
made before ltvm recorded it require the QEMU build that saved them:
restore with the old installation, or cold boot and take a new one. For a private installation,
run `LTVM_QEMU_PREFIX=/your/qemu/prefix ./ltvm install --qemu` and set the
same prefix when running ltvm. The directory must be writable, and the
host must already have the package's runtime libraries.

A full `ltvm install` also sets the host up so VMs need no sudo. It creates
an `ltvm` group, adds you to it (and to `kvm`), and makes QEMU's
bridge helper usable by that group.  **Log in again** for the
group to take effect. Add other users the same way:

```bash
sudo usermod -aG ltvm,kvm <user>
```

`ltvm doctor` reports whether VMs can run without sudo for you,
and what is missing if not.  Where the distro ships no
`qemu-bridge-helper`, VMs keep working through sudo.

The bridge wants `192.168.100.0/24`. If something on the
machine already uses that range, install moves to the next free
`192.168.x` and says so, rather than taking the host's own
network out from under it. Name a range yourself with
`--subnet 192.168.200`; an explicit one is obeyed, or refused if
it is occupied.

It also installs tab completion for bash, zsh and fish --
whichever of them the host has. **Open a new shell** to pick
it up, then TAB completes targets, VMs, clusters, kernels and
variants from your actual state:

```bash
ltvm build kernel roc<TAB>        # rocky8 rocky9 rocky9-64k rocky10
ltvm deploy-lustre co<TAB>        # your VMs
```

If nothing completes, `ltvm doctor` reports it and `ltvm
doctor --fix` installs it. To keep it in your own dotfiles
instead, add `eval "$(ltvm completion)"` to `~/.bashrc`.

## Simple Flow: Pre-built Artifacts

The fastest path -- download pre-built kernel + image from
GitHub, optionally build Lustre from source, and run a VM.

### 1. Fetch pre-built artifacts

```bash
ltvm target fetch rocky9
```

This downloads the build container, kernel (vmlinux,
vmlinuz, build-tree, modules), VM base image and Lustre
into `artifacts/rocky9/x86_64/`.

Check what you have:

```bash
ltvm build status
```

### 2. Create a VM

```bash
ltvm create co1-single \
    --vcpus 2 --mem 4096 \
    --mdt-disks 1 --ost-disks 3
```

The VM boots in ~2 seconds. It uses the pre-built kernel
(passed to QEMU via `-kernel`) and a copy-on-write overlay
of the base image.

### 3. Deploy and mount Lustre

The fetched artifacts include a pre-built Lustre, so you can
deploy directly:

```bash
ltvm deploy-lustre co1-single --mount
```

### 4. Build and deploy your own Lustre (optional)

To test your own Lustre changes, build from source and deploy:

```bash
ltvm build lustre rocky9 --lustre-tree ~/lustre-release
ltvm deploy-lustre co1-single --lustre-tree ~/lustre-release --mount
```

`ltvm build lustre` runs inside the build container against the
pre-built kernel's build-tree. Incremental builds are fast --
only changed files recompile.

### 5. Run a test

```bash
ssh co1-single \
    'sudo -E ONLY=42a bash /usr/lib64/lustre/tests/sanity.sh'
```

### 6. Iterate

Edit Lustre source, then:

```bash
ltvm build lustre rocky9 --lustre-tree ~/lustre-release
ltvm deploy-lustre co1-single --lustre-tree ~/lustre-release --mount
```

The build is incremental (make sees previous .o files).
Deploy is idempotent (cleans existing state, copies the staging
tree, remounts).  Without `--lustre-tree` it deploys the fetched
Lustre, not your build.


## Intermediate Flow: Build Everything from Scratch

When you need to build the kernel and image yourself -- for
example, when working on kernel patches or testing a new OS
version.

### 1. Build the build container

```bash
ltvm build container rocky9
```

Creates a podman image (`ltvm-build-rocky9`) with GCC,
autotools, kernel build deps, and Lustre build deps. This
is the environment used for all subsequent builds.

### 2. Build the kernel

```bash
ltvm build kernel rocky9 --lustre-tree ~/lustre-release
```

The Lustre tree is needed because it contains the kernel
patches, patch series, base config, and SRPM version info
(in `lustre/kernel_patches/`). The SRPM is downloaded from
the Rocky mirror and cached in `artifacts/rocky9/x86_64/cache/`.

Output: `artifacts/rocky9/x86_64/kernels/<name>/` with vmlinux,
vmlinuz, modules, and a full build-tree for Lustre module
compilation.

### 3. Build Lustre

```bash
ltvm build lustre rocky9 --lustre-tree ~/lustre-release
```

### 4. Build the VM base image

```bash
ltvm build image rocky9 --lustre-tree ~/lustre-release
```

Builds a container image with all packages, exports it
to a raw ext4 filesystem via `mke2fs -d` under fakeroot
(no loop-mount, no root).  Takes ~10 minutes.

### 5. Create VM, deploy, test

```bash
ltvm create co1-single \
    --vcpus 2 --mem 4096 \
    --mdt-disks 1 --ost-disks 3
ltvm deploy-lustre co1-single --lustre-tree ~/lustre-release --mount
```

### Shortcut: `ltvm build all`

Steps 1-4 can be combined:

```bash
ltvm build all rocky9 --lustre-tree ~/lustre-release
```

It takes the options of `ltvm build lustre` that say how Lustre is built
(`--configure`, `--disable-server`, `--jobs`, `--zfs` and others).

## Advanced Flow: Multiple Kernels

A single target supports multiple kernel versions. Rocky 9
has one for each minor release from 9.1 to 9.9:

```yaml
# targets/targets.yaml
rocky9:
  kernels:
    default: 5.14-rhel9.9
    available:
      - 5.14-rhel9.9
      - 5.14-rhel9.8
      ...
```

Build a non-default kernel:

```bash
ltvm build kernel rocky9 --lustre-tree ~/lustre-release \
    --kernel 5.14-rhel9.5
```

Build Lustre against it:

```bash
ltvm build lustre rocky9 --lustre-tree ~/lustre-release --kernel 5.14-rhel9.5
```

Build its image, then create a VM on that kernel and deploy.
`deploy-lustre` always uses the kernel the VM boots:

```bash
ltvm build image rocky9 --lustre-tree ~/lustre-release --kernel 5.14-rhel9.5
ltvm create co1-rhel95 --kernel 5.14-rhel9.5
ltvm deploy-lustre co1-rhel95 --lustre-tree ~/lustre-release --mount
```

Each kernel gets its own directory under
`artifacts/rocky9/x86_64/kernels/`, so they coexist without conflict.


## Advanced Flow: Multi-Node Clusters

For testing distributed Lustre (separate MDS, OSS, client):

```bash
# Create a cluster with named roles
ltvm cluster create co2 \
    mgs+mds:co2-mds:1 \
    oss:co2-oss:3

# Deploy Lustre to all nodes and mount
ltvm cluster deploy co2 \
    --build ~/lustre-release --mount

# Run a command on all OSS nodes
ltvm cluster exec co2 oss 'lctl dl'

# Unmount, stop, and bring it back later
ltvm cluster llumount co2
ltvm cluster stop co2
ltvm cluster start co2
ltvm cluster llmount co2

# Tear down
ltvm cluster destroy co2
```

With a fetched image, a cluster can run the image's own Lustre with no
tree or build: `--image-lustre` configures the nodes as one cluster and
installs nothing, and `--mount` mounts it.

```bash
ltvm cluster create co2 rocky9 mgs+mds:co2-mds:1 oss:co2-oss:3 \
    client:co2-c --image-lustre --mount
ltvm suite run co2 sanity --only 1 --wait   # "the image's on every node"
```

`cluster create` and `cluster destroy` need `sudo` in front when this
host cannot run VMs unprivileged; `ltvm doctor` says which applies.

VM names are `<hh><N>-<role>`: the first two consonants of the host's
short name (`bl` on a host called buildhost), a number unused on that host,
and a role, e.g. `bl1-single`.


## Advanced Flow: LNet NIC Layouts

Use `-N/--nic` to set each data NIC's LNet network and IP subnets.
The management NIC stays separate from LNet. Data NICs share
the host's `fcbr0` bridge. Source routes keep traffic from a data
NIC's address on that interface.

For two NIs on one LNet network and one subnet:

```bash
ltvm create co1-client \
    -N tcp:net=tcp0,subnet=192.0.2.0/24 \
    --nic tcp:net=tcp0,subnet=192.0.2.0/24
```

For two NIs on one LNet network and distinct subnets:

```bash
ltvm create co1-client \
    --nic tcp:net=tcp0,subnet=192.0.2.0/24 \
    --nic tcp:net=tcp0,subnet=198.51.100.0/24
```

Both examples write `tcp0(eth1,eth2)` to `lnet.conf`.
Choose different `net=` values to create separate LNet networks.
For SoftRoCE, use `softroce:net=o2ib0,...`.

`subnet6=2001:db8:1::/64` sets an IPv6 subnet on a data NIC.
IPv4 remains configured. IPv6 needs a guest kernel and Lustre
build that support it. TCP cluster deployment selects IPv6 NIDs
with `--ip-family ipv6`.

Identical subnets are allowed for multi-homed nodes. Distinct
subnets must not overlap each other or the management subnet.
Without `net=`, `subnet=` or `subnet6=`, existing defaults apply.
`cluster create` accepts the same NIC values for every node.

Every virtio NIC (eth0 and each `tcp` or `softroce` NIC) advertises a
100 Gb/s link to the guest, because LNet's socklnd picks how many TCP
connections it opens per peer (`conns_per_peer`) from the NIC's ethtool
speed: 4 at 100G, and 1 for a NIC that reports none, which no real node
does. `speed=MBPS` on a `--nic` sets another speed, and `--eth0-speed`
does the same for eth0 (`vm set --eth0-speed` changes it later).
`speed=0` (or `none`) advertises none, as upstream CI's VMs do, for
matching their behaviour:

```bash
ltvm create co1-client --eth0-speed none --nic tcp:speed=none
```

Explicit layouts support up to eight extra NICs. A configured subnet
uses at most its first 65,534 host addresses. IPv4 network and broadcast
addresses and the IPv6 subnet-router anycast address are excluded.
Use this ltvm version or newer to start VMs saved with these options.

Use an image with the updated LNet setup helper for `net=`.
Rebuild the image or fetch a release that includes that helper.
An older helper cannot group interfaces on a named LNet network.


## Advanced Flow: Interactive Container Shell

For debugging build issues:

```bash
ltvm build shell rocky9
```

Opens a shell inside the build container with the Lustre
source tree bind-mounted. You can run configure, make,
inspect the toolchain, etc.


## Key Concepts

### Artifacts and Staleness

Each artifact (container, kernel, image) stores an input hash
in `meta.json`. When you run a build command, ltvm hashes the
current inputs (Dockerfiles, package lists, kernel config) and
compares. If unchanged, the build is skipped.

```bash
ltvm build status          # shows current/stale for each artifact
```

### Incremental Lustre Builds

The Lustre source tree is bind-mounted into the container, so
.o files persist between builds. Configure is only re-run when
the kernel or its config, the configure flags, or Lustre's
autoconf files change. A
libtool version check prevents stale autotools state.

### VM Lifecycle

VMs are disposable. The base image is shared (read-only);
each VM gets a copy-on-write qcow2 overlay. Destroying and
recreating a VM takes ~15 seconds, which is often faster than
debugging cleanup issues.

### Deploy is Idempotent

`ltvm deploy-lustre` always:
1. Unmounts Lustre and unloads modules
2. Clears dm devices
3. Sends the VM the files of the staging tree that it does not have
4. Reconfigures disk mappings in cfg/local.sh
5. Optionally formats and mounts: `--mount` runs llmount.sh, the test
   framework's setup, and `--quick-mount` does it directly, in half the
   time and with Lustre's default settings (for your own commands, not
   for running sanity.sh by hand)

### Staging Lives in the Lustre Tree

`ltvm build lustre` installs to
`<lustre-tree>/.ltvm-staging/<target>/<arch>/<kernel>/`, so builds
from two source trees, or for two kernels, do not overwrite each
other.  `deploy-lustre --lustre-tree` picks the tree to deploy.

In practice: build, deploy, test, iterate.
