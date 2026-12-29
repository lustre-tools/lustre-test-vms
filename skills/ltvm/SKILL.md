---
name: ltvm
description: This skill should be used to get a Lustre test VM and put a build on it with ltvm - "create a test VM", "spin up a Lustre VM", "deploy my tree to a VM", "build Lustre for the VM", "mount Lustre and run sanity", "make a two-node cluster", "my VM is hung", "collect the crash from that VM", "the VM kernel does not match my build", "reproduce this intermittent failure", "run 56x until it fails", "how often does this subtest fail". Covers VM and cluster lifecycle, deploying a Lustre tree, running suites and chasing flaky subtests, artifacts, and the root rules.
version: 0.1.0
---

# ltvm: Lustre test VMs

`ltvm` builds and runs QEMU microVMs for Lustre development. Four
cacheable artifacts per target OS -- build container, kernel, VM base
image, and Lustre staging -- each rebuilt only when its inputs change.

This is a test environment built for the purpose. Creating, destroying,
building and mounting are ordinary operations: do them rather than asking
whether to.

## First use on a host

```bash
ltvm doctor                     # is the host set up?
sudo ./ltvm install             # QEMU, bridge, dnsmasq, SSH, ltvm on PATH
ltvm target fetch rocky9        # pre-built artifacts -- much faster than building
ltvm build status               # what is stale
```

On macOS it is `./ltvm install` with no `sudo`: it refuses to run as
root there and prompts for sudo itself where it must (README.md,
"Running on macOS").  On Windows, ltvm runs in WSL2 on Windows 11 with
the Linux commands; README.md "Running on Windows (WSL2)" lists the
settings it needs (systemd, nested virtualization, memory).

A VM on a Mac has no `/dev/kvm` unless it was made with `ltvm create
--nesting` (or `cluster create --nesting`), or `ltvm vm set <vm>
--nesting on` while stopped. Ask for it only to run VMs inside the VM:
it makes the guest much slower. It needs an M3 or later, macOS 15+ and
QEMU 11.1+; without them the VM starts with a warning and no nesting.
A kernel build on a Mac needs a podman machine with 8192 MiB of memory.
`ltvm doctor` reports a smaller one with the commands that enlarge it, and
`./ltvm install` does it when nothing is using the machine.

On a capable Mac, `ltvm doctor` flags an older QEMU. Run
`ltvm doctor --fix` to install the current bundle from GitHub.
Use `ltvm vm exec <vm> -- ls -l /dev/kvm` to check the guest.

`install` also sets up tab completion for the human's shell (bash, zsh,
fish), which needs a new shell before it works -- worth saying when you
walk someone through setup, since nothing else announces it. `ltvm
doctor --fix` installs it on a host that predates it.

`ltvm target fetch` is the fast path, and a fetched image already has
Lustre baked in -- `ltvm create` then `ltvm llmount` gives a mounted
filesystem with no build at all, and `ltvm cluster create ...
--image-lustre --mount` a mounted cluster (see Clusters). Build locally only when a target has no
release, or when the kernel or image genuinely needs to change:
`ltvm build all rocky9 --lustre-tree <tree>` rebuilds only what is stale,
`--force` rebuilds everything, and `ltvm build status` shows what is.

When a local container, kernel or image turns stale after `ltvm update`
or a pull, check for a newer release before rebuilding: an update that
moves an input often comes with republished artifacts, and `ltvm target
fetch <target>` takes them in a minute or two where a kernel build takes
from 20 minutes to over an hour. Rebuild locally when no release has
caught up (`ltvm target fetch <target> --dry-run` says what it would
take). A release rebuilt for the same kernel version (new config or
image) makes fetch stop and ask for `--replace`.

Images are per-kernel. A target with two kernels has an image for each,
so `--kernel <name>` on `build image` and on `create` picks which one,
and creating against a kernel with no matching image fails rather than
booting the wrong modules. A Lustre build lands in the tree's
`.ltvm-staging/<target>/<arch>/<kernel>/`.

A VM keeps booting the kernel it was created with after a rebuild or
refetch of that kernel. One whose kernel file is gone or was replaced
in place (built by an older ltvm) is refused at `start`, and listed by
`ltvm doctor`: recreate it, or `ltvm vm set <vm> --current-kernel`,
start it, and copy the kernel dir's `modules/lib/modules/<kver>` into
the guest's `/lib/modules/` (then `depmod -a` and redeploy Lustre).

## A single VM, from nothing to a mounted filesystem

```bash
ltvm create co1-single --vcpus 2 --mem 4096 --mdt-disks 1 --ost-disks 3
ltvm deploy-lustre co1-single --lustre-tree <tree> --mount
ssh co1-single 'lctl dl'
```

```bash
ltvm list                       # running and stopped
ltvm start|stop|destroy co1-single
ltvm doctor [--fix]             # host infrastructure health
```

Every VM command also answers under `vm` -- `ltvm vm create` is `ltvm
create`, and the same for `destroy`, `start`, `stop`, `list`,
`deploy-lustre`, `llmount`, `llumount` and `doctor`.

`stop` (and `cluster stop`) flushes each guest's root filesystem over
ssh before cutting its power, so files written just before survive;
`--force` skips that for a guest that no longer answers.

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
`--disk-cache` is passed to QEMU as `cache=` on the root overlay and
the data and NVMe disks (none, writeback, writethrough, directsync,
unsafe). Unset is `unsafe`, or `[storage] disk_cache` in
/etc/ltvm.conf: guest flushes then cost no host fsync, and only a host
crash can lose data, which a disposable VM can afford. A failover
pair's shared disks are always `none`;
`--disk-prealloc` allocates the files up front (falloc, or
`--disk-prealloc=full` to write them out) and stops the guest's discards
from punching holes back in them. `cluster create` takes all three for
every node. `--disk-cache` alone can change later, with `ltvm vm set
<name> --disk-cache MODE` (or `default`) on the stopped VM. A VM made
with these needs an ltvm that knows them to start it: an older one looks
for the disks in the wrong place.

vCPUs and memory can change later without recreating the VM: stop it,
then `ltvm vm set <name> --vcpus 2 --mem 4096`, and the new size applies
at the next start. Use it to shrink idle VMs on a crowded host rather
than destroying them.

Size a VM or cluster from `ltvm host capacity --json`. Give it the size
you want (`--mem MIB --vcpus N`): `admit_now` says how many more of
those there is room for now, `single` for VMs you create and `node` for
cluster nodes. For mixed sizes, keep the sum of their `--mem` within
`memory.free_to_admit_mb`. Nothing starts while `memory.pressure` is not
null. Do not size from `mem_available_mb` in `ltvm list --json`: under
the default `pooled` packing it is a cap on the total `--mem`, by default
four times the RAM left after the reserve. `host capacity` reports an
error unless packing is pooled. Under `[memory] packing = reserved`
(always so on macOS) use `mem_free_mb` in `ltvm list --json`: the host's
RAM less a reserve (in a container, its cgroup's memory.max less the
reserve), less the `--mem` of the running guests.

`create` and `start` refuse a VM that does not fit, and `cluster create`
refuses a cluster whose nodes do not all fit before it makes any; with
`--wait SECONDS` they wait up to that long for the memory to free
instead. A cluster waits as a whole, in `cluster create` and `cluster
start`: none of its nodes starts until there is room for all. Waiting
commands are let in in the order they came, so a small VM can wait
behind an earlier, bigger one; the message names who is first. On
a host other sessions share, where their guests are not yours to stop,
that is how to wait for room, not a retry loop:

```bash
ltvm create co1-single --mem 4096 --wait 1800
```

A host running KSM holds far less than its guests' `--mem`, since guests
booted from one image share most of their pages, so an admin may have
set `[memory] overcommit = N` in `/etc/ltvm.conf`. Under `reserved`
packing the running guests may then commit N times the budget, though
one VM must still fit the budget on its own, and a refusal prints the
ratio in force; pooled packing uses N as described below. It is off by
default and it is the user's setting for the whole host: do not raise
it to get past a refusal -- wait. `[memory] reserve` there (MiB, `NG` or
`N%`) sets how much RAM the budget leaves the host, 25% (1 to 8 GiB, at
most 4 GiB under pooled) unless set; the same goes for it. Under
`reserved` with overcommit unset, a refusal says whether KSM is on and
what an admin could set; the `margin:` line of a pooled refusal says
whether KSM is merging. `ltvm install` and `ltvm doctor --fix` turn KSM
on. Pass this to the user rather than act on it.

The default admission is `[memory] packing = pooled`, which counts what
guests use. To start, a VM you create needs room for the most a test
guest holds (0.86 of `--mem`, 0.79 for a cluster node, with KSM merging;
all of it without), divided by `[memory] overcommit` when the admin set
it, within the host's available memory less the reserve (25%, at most
4 GiB under pooled unless the admin set `reserve`). Five minutes later it
counts at the average of the guests like it on the host, with a margin
shared by all, so room comes back as VMs settle: when a big cluster or a
batch of VMs does not fit at once, wait for that (`--wait`) rather than
make them smaller. An `ltvm suite queue`'s own guests count at the
average from the start, because the queue pauses or evicts them when
memory runs short; nothing ever pauses or destroys a VM you made. A
refusal under pooled prints the pooled arithmetic (`pooled:`, `guests:`,
`margin:` lines).

On macOS only a suite queue's guests are packed that way. A VM you
create counts at all of its `--mem`, with the other VMs like it and the
podman machine, against RAM less 25%. `ltvm host capacity` says how many
more of each kind fit now (`ordinary VMs` are yours).

On a dedicated test host the admin may instead have set `[memory]
packing = measured`: VMs are then admitted by the memory the running guests hold
(their PSS against MemAvailable) rather than by their `--mem`, with a
hard cap on the total, and nothing starts while the host is under
memory pressure. It also caps running vCPUs at the host's CPU count
and waits out CPU pressure, so `--wait` may be waiting on CPU, not
memory. It needs KSM on and falls back to the reserved count without
it. `ltvm list` shows it next to the budget. It is the
admin's setting, as overcommit is; do not change it to get past a
refusal.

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
VM, and any VM on WSL2, macOS or a cloud VM are left alone.
`--no-l3-bind` (or `ltvm vm set <name> --l3-bind off` on the stopped
VM) turns it off for one VM, for example to compare a race with and
without it; `[host] l3_bind = off` in /etc/ltvm.conf is the admin's
switch for the host.

Every VM has a virtio-balloon with free page reporting, so memory the
guest frees goes back to the host within seconds instead of staying
with the VM. The guest keeps all of its `--mem`; nothing to do. A guest
running tests frees little (it keeps its page cache), so on a host with
KSM on it makes no room for more VMs; with KSM off it saves about a
tenth. It can
be turned off per VM with `--no-page-reporting` (`ltvm vm set <name>
--page-reporting off` on a stopped VM), or for the host with `[memory]
page_reporting = off` in `/etc/ltvm.conf`.

Guest reclaim, also on by default, has the guest report smaller free
blocks and zero the pages it frees (`init_on_free=1`), which cuts what a
test guest holds on a KSM host by about 40% (a 2 GiB VM held 27% of
`--mem` against 47%). Turn it off with `--no-guest-reclaim` (`ltvm vm
set <name> --guest-reclaim off`) or `[memory] guest_reclaim = off`, for
timing work that must not pay for zeroing freed pages.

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

Every virtio NIC advertises 100 Gb/s (`ethtool eth0`), so socklnd
auto-tunes `conns_per_peer` to 4 as on a real 100G node rather than the
1 it uses for a NIC with no speed. `--nic tcp:speed=MBPS` and
`--eth0-speed MBPS` change it; `0` or `none` advertises nothing, which
is what upstream CI's VMs do (sanity-lnet test_291 expects that).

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

`create` is idempotent: it starts a stopped VM and no-ops on a running
one. So success does not mean the VM is new: an existing one keeps its
disks, its Lustre and its size whatever you asked for (a different size
only gets a warning), and it may be another session's. When you need a
fresh VM, add `--require-new`:

```bash
ltvm create bl1-single --require-new --mem 4096
```

If the name is taken it fails with `bl1-single already exists` and does
not touch that VM; pick another name rather than destroying it.
`cluster create` never reuses a VM, so it needs no such flag.

Name VMs `<hh><N>-<role>`: `<hh>` is the first two consonants of
the host's short name (`hostname -s`; `buildhost` is `bl`, `testnode` is `ts`),
N a number no VM on that host uses, and the role says what it is for --
`bl1-single`, `ts2-mds`, `ts5-ec-dom`. The tag says in any report which
machine a VM is on, and keeps two hosts from handing out the same name.
Never a bare `testvm`. VMs named `co<N>-...` (this skill's examples too)
predate this; ltvm cannot rename a VM, so they keep their names.

`deploy-lustre` is idempotent: it unmounts and unloads first, builds the
tree if the staging is stale, pushes it over ssh, and mounts with
`--mount`. The unload takes down every Lustre mount on the VM, however it
was made -- llmount.sh or a hand `mount -t lustre` -- and if Lustre will
not unload, the deploy stops before copying anything rather than leave
the old modules running; `cluster deploy` does the same on every node.
`--userspace-only` leaves a running Lustre alone and never rebuilds, but
edited test scripts, cfg files and other uncompiled sources are copied
into the staging before every deploy, so a script edit needs no rebuild;
it warns when compiled sources changed. Test files the tests Makefile
installs by wildcard (`sanity.d/*.ltsh`, `except/*.ex`) follow the tree
too: a new or renamed one is added, and one deleted or renamed away is
removed from the staging and from the VM. `cluster deploy --userspace-only`
does the same on every node, from the staging an earlier `cluster deploy`
built. **The tree flag is never positional** -- `--lustre-tree <path>`
(`cluster deploy` also accepts `--build`).

On a loaded host the deploy's limits are about progress, not totals: the
copy stops only after 10 minutes without moving a byte, and each guest
step (depmod, ldconfig, writing cfg/local.sh) may take 10 minutes;
`LTVM_DEPLOY_TIMEOUT=<seconds>` changes both. llmount.sh under `--mount`
gets 3 minutes plus 1 per target, 3 per target on ZFS;
`--mount-timeout <seconds>` overrides it, on `cluster deploy` too, and
`ltvm llmount <vm> --timeout <seconds>` retries a mount that ran out.

Do not use host `make` or `fullbuild` to produce something for a VM. The
host kernel is not the VM kernel; `ltvm build lustre <target>
--lustre-tree <tree>` builds inside the target's build container, which is
what `deploy-lustre` invokes.

Because a deploy rebuilds a stale staging, it ships the tree as it is
when you deploy, not as it was when you built. Build a variant (debug
prints, a reverted fix), restore the source, then `deploy-lustre`, and
the VM gets the restored code. Deploy the variant before restoring the
source.

Configure flags belong to the command that builds. A deploy that rebuilds
uses the target's defaults, so a tree built with `build lustre
--configure=...` loses those flags at its next deploy: pass the same
`--configure` to `deploy-lustre` or `cluster deploy`.

kfilnd and efalnd need code outside the kernel, so a default build
skips them. `--lnds kfi,efa` (or `all`) on `build lustre` or
`deploy-lustre` builds them too, for compile-checking a change to
`lnet/klnds/kfilnd` or `lnet/klnds/efalnd`:

```bash
ltvm build lustre rocky9 --lustre-tree <tree> --lnds kfi,efa
```

`kfi` builds HPE's kfabric core (`kfabric.ko`, pinned shs-kfabric
commit) once per kernel and configures `--with-kfi`; `efa` fetches
Amazon's `efa_verbs.h` (pinned, sha256-checked) for `--enable-efa`. The
staging gets `kkfilnd.ko`, `kefalnd.ko` and `kfabric.ko`, so after a
deploy `modprobe kkfilnd kefalnd` works, but `lnetctl net add` fails
(-ENODATA for kfi, -ENODEV for efa) and nothing more can run them: kfilnd needs a CXI NIC (its
only provider; HPE's Cassini simulator is not public) and efalnd an EFA
device, and no software stand-in exists for either.

To find out whether a tree compiles for several targets without
deploying anything (a CI build stage, or a change touching kernel
compat code), use `build check`:

```bash
ltvm build check --lustre-tree <tree> --targets rocky9,rocky10,ubuntu2404
ltvm build check --lustre-tree <tree> --targets rocky10:6.12-rhel10.2 --json
```

Each target builds its own copy of the tree with `build lustre
--compile-only` (configure and make, no install, no staging, no image),
in parallel, and the report gives pass or fail per target with the time,
the first compiler, linker or configure errors, and the full log's path;
the exit status is non-zero if any target did not pass. A target whose
container or kernel is not built here is reported `not-ready`, with the
command that would build it; `--prepare` builds them first (never an
image). Warnings fail the build as they do in Lustre's own CI (Lustre
configures `-Werror` by default on x86_64). `--disable-server` builds
clients only, `--configure` adds flags, and `--jobs` caps how many build
at once (memory caps it too). It leaves the source tree and its staging
alone.

ltvm's build path detects two staleness traps that a host build still
walks into, and both look like something else:

- `modpost: "ldiskfs_<sym>" [osd_ldiskfs.ko] undefined!` is stale ldiskfs
  staging. The tree's `sources` stamp depends on the series file but not
  on the individual patches under `ldiskfs/kernel_patches/`, so an edited
  patch never restages the generated `ldiskfs/*.c`. Fix it with
  `rm -f <tree>/ldiskfs/sources` and rebuild -- it is not a
  kernel/target mismatch, so do not bump the target or re-fetch
  artifacts over it.
- `configure: error: newly created file is older than distributed
  files!` is the host clock stepping backwards mid-build. Retry; any
  residual `make: Clock skew detected` warnings are harmless.

VMs are disposable. Destroying and recreating takes about 15-20 seconds
and is usually faster than unpicking a broken mount -- use
`ltvm llmount <vm> --cleanup` only when the logs or crash dumps on that VM
still matter.

## Update notices

ltvm checks weekly for a newer version and, when one is available,
prints one line to stderr on any command:

```
ltvm: update available (0.5.1.abc1234 -> def5678).  Run: sudo /usr/local/bin/ltvm update
```

Surface it to the user and offer to run the command it gives. Do not run
it mid-task on your own initiative: the update replaces `targets.yaml`,
the host-config templates and the kernel build scripts under a process
that has already imported the old code, so the rest of the task then
reads new files with old logic. Finish what you are doing, update
between tasks, and re-run.

The notice repeats at most once a day while an update is pending, so
seeing it once in a session is the expected behaviour -- not a signal
that a previous update attempt failed.

In auto-update mode an interactive run pulls and reinstalls first, then
exits without running the command.  `--no-update` (before or after the
subcommand) or `LTVM_NO_UPDATE=1` skips the check for that run, so the
command runs now on the ltvm already installed.

## Telemetry notice

On its first run ltvm prints a short notice to stderr saying it sends
an anonymous weekly check-in. That is expected output, not an error and
not something that failed -- do not try to fix it, and do not run
`ltvm telemetry off` on the user's behalf unless they ask. It prints
once per install, and never on a host whose admin set a shared
`[telemetry] install_id` in `/etc/ltvm.conf` (`ltvm telemetry status`
shows it).

If they ask what is collected, `ltvm telemetry show` prints the literal
payload: a random install ID, the ltvm version, a description of the
host (OS and version, arch, WSL, Python and QEMU versions, bucketed
RAM), counts of the commands, targets and options used and of how many
succeeded or failed, and how many runs came from a person, an agent, a
script or CI (and which CI system). No paths, names or error text.

## Root

- **None, on a host set up for it.** Members of the `ltvm` group run
  `create`, `start`, `stop`, `destroy`, `doctor` and `cluster
  create/destroy` as themselves: QEMU runs as the user and joins the
  bridge through QEMU's bridge helper. `ltvm doctor` says whether the
  host is ready and, if not, what is missing. There, `sudo ltvm create`
  runs as the user who typed it, and `sudo ltvm start` as the VM's
  owner.
- **Otherwise** the single-VM lifecycle runs as the invoking user and
  prompts once for sudo, and `cluster create/destroy` need root.
- **Always root:** `install` and `update`, and a VM with a `passthrough`
  NIC whose device `ltvm install --allow-nic passthrough:BDF` has not
  given to the group.
- **Never:** `list`, `build *`, `target *` except `target export` (it
  asks for sudo to mount the image), `deploy-lustre`, `llmount`,
  `cluster deploy/exec/status/ssh`, and `vm *` except `vm
  create/start/stop/destroy` (the lifecycle commands again) and `vm
  restore --memory`, which need what the lifecycle needs.

If `doctor` reports that this user is not in the `ltvm` group, that is
for the human to fix (`sudo usermod -aG ltvm <user>`, then a new login);
do not try to work around it.

**macOS** has the shared layout too, once `./ltvm install` has set it
up (`ltvm doctor` says whether it has): QEMU runs as the user and reaches
the network through socket_vmnet, and VM names go to `hosts.d/`, which
ltvm's dnsmasq is reloaded from by launchd. Without it, the lifecycle
commands elevate individual steps through sudo: `create` and `start`
launch QEMU as root, `stop` and `destroy` signal it as root, and each
`create` updates `/etc/hosts`. A VM started as root before the host was
set up still needs sudo to stop; once restarted it is the user's. You
cannot answer a sudo password prompt, so when one of these fails for want
of a password, ask the human to run that same command in their own
terminal -- where sudo can prompt and then remember the password for a
few minutes -- rather than working around it. Never edit sudoers.

## Talking to a VM

Every VM gets an entry in your `~/.ssh/config`, so plain `ssh` and
`scp` work by name:

```bash
ssh co1-single 'lctl dl'
scp co1-single:/tmp/out.txt .
ssh -o ConnectTimeout=10 -o ServerAliveInterval=5 \
    -o ServerAliveCountMax=3 co1-single uptime   # when it may be hung
```

Bound anything that might hang. The ssh options above give up on a VM
that stops answering within about 15 seconds, on any host. For a long
command, set a timeout on your own command runner, or use `timeout` --
which macOS lacks; Homebrew's coreutils installs it as `gtimeout`. A VM
that stops answering is a candidate for `ltvm vm console-log`, not for a
longer wait.

Do not use `ltvm vm console-log -f`: it streams until Ctrl-C, which is
useful to a human watching a boot and a way to hang yourself. Take
another `console-log` snapshot instead -- the log is a file, and re-reading
it costs nothing.

## Clusters

```bash
ltvm cluster create co2 mgs+mds:co2-mds:1 oss:co2-oss:3 client:co2-client
ltvm cluster deploy co2 --build <tree> --mount
ltvm cluster exec co2 oss 'lctl dl'        # every node with the role
ltvm cluster exec co2 co2-oss2 'lctl dl'   # one node by name
ltvm cluster status co2
ltvm cluster llumount co2                  # llmount to mount it again
ltvm cluster stop co2                      # start to bring it back
ltvm cluster destroy co2
```

**A cluster on the images' Lustre, with no tree or build:**
`--image-lustre` runs the Lustre each node's image was built with (a
fetched image's packaged Lustre, `lustre_version` in the image's
`meta.json`), for a reference run or to check whether a failure happens
without your patch.  It installs nothing; it only makes the nodes one
cluster (hosts, pdsh, the helpers, the cluster block in cfg/local.sh).
It checks first that each node's image has the Lustre its roles need
and that no deploy has replaced it, and prints each node's version.
ldiskfs only: the published images have no ZFS.

```bash
sudo ltvm cluster create co2 rocky9 mgs+mds:co2-mds:1 oss:co2-oss:2 \
    client:co2-c --image-lustre --mount        # one command, mounted
ltvm cluster deploy co2 --image-lustre --mount  # an existing cluster
ltvm suite run co2 sanity --wait
```

Afterwards `cluster deploy --build <tree> --client-only` puts a tree's
client on the image's servers.  A suite's summary says which Lustre it
ran ("Lustre 2.17.63_173_gbf782e1, the image's on every node"), and its
inputs.json records `lustre_from` (`image`, `deploy` or `mixed`) for
the run and for each node, beside each node's `lustre_version`.

### Memory snapshots: skip cleanup and setup

A mounted cluster can be saved whole (every node's RAM, devices and
disks, all paused together) and restored in seconds, as many times as
wanted.  That replaces the cleanup and setup a test run pays (about 70
s on a small cluster), and gives a known state to retry a reproduction
or a bisect step from.

```bash
ltvm cluster deploy co2 --build <tree> --mount
ltvm cluster snapshot co2 mounted          # nodes paused ~2 s, then resume
ltvm cluster restore co2 mounted           # before each run; snapshot kept
ltvm cluster snapshot co2 --list           # or: cluster restore co2
ltvm cluster snapshot co2 --delete mounted
ltvm vm snapshot co1-single base --memory  # one VM that is not a cluster node
ltvm vm restore co1-single base --memory
```

- A restore refuses, before stopping anything, if a node's config
  (vCPUs, memory, NICs, disks, kernel) changed since the snapshot, or
  QEMU did, except to a newer one for a VM whose machine type ltvm
  recorded (`MACHINE=` in its .info).  Redeploying is fine: restore puts the old deploy back.
- Guest wall clocks resume from the snapshot's moment, so they lag the
  host by the snapshot's age.  Do not step them: Lustre would evict.
- Refused: `--p2pmem`, passthrough NICs,
  `--ost-pi`, `--nvme` disks on QEMU before 11.1, macOS.  Failover pairs, shmrdma, shmnet, SoftRoCE and extra TCP NICs,
  `--disk-prealloc` and aarch64 guests are verified.
- A failed restore leaves the nodes stopped: restore again.
- `cluster destroy` and `destroy` delete the snapshots.  Details:
  docs/CLUSTER_SNAPSHOTS.md in the ltvm repo.
- `ltvm suite queue --snapshots` does this for every machine: it mounts
  once, saves the mount, and restores it before each later job instead
  of cleaning up and formatting.  Shapes it cannot save (failover
  pairs, the devices above) format as before; the plan says which.

`cluster status` also shows the Lustre targets of each server, with
their recovery state.  For each client, it lists the imports that are
not FULL or IDLE.  `--json` gives the same data under `lustre`.  To wait
until the cluster is ready, add `--wait-recovery SECS`: every target
mounted once and out of recovery, every client and MDT import FULL or
IDLE.  The command then exits 1 if it is not ready after SECS, and
prints what blocked it at each change.  A node that does not answer in
10 seconds shows as unreachable.

With more than one MDS node, `cluster deploy` places the MDTs
round-robin across them, as Autotest does: with `mgs+mds:co4-mds1:2
mds:co4-mds2:2`, mds1 and mds3 (MDT0, MDT2) are on co4-mds1 and mds2
and mds4 on co4-mds2.  So MDT0 and MDT1 are on different hosts, which
DNE tests such as sanity 48f need.  `cluster status` shows each node's
facets.  `cluster deploy --mdt-placement consecutive` gives the old
layout, each node's MDTs in a run (mds1 and mds2 on the first), and
later deploys keep it until `--mdt-placement round-robin`.

**LNet routers and multi-net clusters.**  End a node spec with
`@NET,...` to give it one LNet NIC per item on that net, and add a
`router` node (a role of its own, on two nets or more) between them.
Every node then needs a list.  A net named twice is multi-rail:

```bash
ltvm cluster create co4 mgs+mds+oss:co4-srv:1:2@tcp1 \
    router:co4-rtr@tcp1,tcp2 client:co4-c1@tcp2
ltvm cluster deploy co4 --build <tree> --mount
ltvm cluster exec co4 client 'lnetctl route show -v'
```

`o2ibN` items are shmrdma NICs (`o2ib1/softroce` for SoftRoCE).
Deploy writes the routes; they come back on every LNet load.
lnet-selftest, sanity-lnet and `--failover` do not work on such a
cluster; see docs/LNET_ROUTING.md.

`cluster create` and `cluster destroy` need `sudo` in front on a host
that is not set up for unprivileged VMs (see Root).

The cluster commands take the single-VM flags that carry over.
`cluster create --kernel <name>` boots every node on that kernel, and
`cluster deploy` then builds Lustre for it -- the way to run an interop
cluster on a kernel an older branch still supports:

```bash
ltvm cluster create co2 --kernel 5.14-rhel9.3 mgs+mds:co2-mds:1 oss:co2-oss:2
```

`--variant` and `--wait` work the same way. `cluster start` takes
`--wait`, and `cluster destroy` accepts `--force`/`--yes` though it
never prompts.

`--client-nvme 8G` adds a local drive to every node with the client
role. `--node-nvme co2-client=2G` adds a drive to one node. Repeat
either flag for more drives. `cluster status` shows each node's drives.

`--node-target VM=TARGET` (repeatable) boots one node on its own
target, so one cluster can mix targets.  That node boots its target's
default kernel and base variant (`--kernel` and `--variant` name things
in the cluster-wide target); `--node-kernel VM=KERNEL` gives it another
of its own target's kernels, and `--node-variant VM=VARIANT` one of its
variants (`--node-variant co9-c1=selinux` for an SELinux client).  `cluster deploy` builds Lustre once per
distinct target and kernel.  Targets that install Lustre in different
places (Debian and Ubuntu under /usr/lib, the rest under /usr/lib64)
mix too: deploy links each node's directory under the other name.

```bash
ltvm cluster create co7 rocky9 mgs+mds+oss:co7-srv:4 client:co7-c16k \
    --node-target co7-c16k=rocky10-16k
```

### Two Lustre trees on one cluster (interop)

`cluster deploy --server-only` builds for and deploys to the server
nodes alone, and `--client-only` to the pure clients alone; the other
nodes keep the Lustre they have, and every node still gets the
cluster's local.sh.  So older servers under a master client is two
deploys, with each tree built only for its own nodes' target:

```bash
ltvm cluster create co8 rocky8 mgs+mds:co8-mds:2 oss:co8-oss:4 client:co8-c1 \
    --node-target co8-c1=rocky9
ltvm cluster deploy co8 --build ~/worktrees/v2_15_8 --server-only
ltvm cluster deploy co8 --build $CO/1 --client-only --mount
```

`--server-only --mount` mounts the servers only, from the MGS node with
the servers' own scripts; a 2.15.x llmount.sh lacks `--server-only`,
and ltvm does what it does instead.  A node that is both a server and a
client counts as a server.  A mount that leaves a target, or the
client, unmounted fails even when llmount.sh exits 0.

### Page sizes larger than 4 KiB

`rocky10-16k` (aarch64, 6.12-rhel10.2) is rocky10 with
`CONFIG_ARM64_16K_PAGES`, for finding Lustre `PAGE_SIZE > 4096` bugs.
It runs at full speed under Apple Silicon HVF, whose CPUs have only the
4K and 16K translation granules; `rocky9-64k` cannot boot there except
under `LTVM_FORCE_TCG=1` (emulated, very slow).  Neither has a
published release: `ltvm build all rocky10-16k --lustre-tree <tree>`.
Start with a 16K client against 4K servers (as above); move the servers
to 16K once that passes.  Distro userspace needs nothing special: EL
aarch64 binaries are built with 64K segment alignment.

### SLES clients

`opensuse156` (x86_64, client only) is a SLES 15 kernel on an openSUSE
Leap 15.6 userspace: `6.4-sles15sp7` (the default, Lustre's SLES client
primary kernel) and `6.4-sles15sp6`, built from SUSE's release tags.
Both are published (`ltvm target fetch opensuse156`).  It has no
server, so put it in a cluster with rocky servers; `--node-kernel`
picks SP6:

```bash
ltvm cluster create co8 rocky9 mgs+mds+oss:co8-srv:4 client:co8-sles \
    --node-target co8-sles=opensuse156 --node-kernel co8-sles=6.4-sles15sp6
```

Create and start wait up to 120 seconds (cluster create, 400 per node)
for a guest to answer ssh,
longer (up to 600) while its console shows it still booting, and stop
sooner if its QEMU exits. A host busy enough to run out of that ("SSH
not ready after ...") wants `LTVM_SSH_TIMEOUT=<seconds>` exported, not a
retry. That error ends with the last thing ssh said: read it
before blaming a slow boot. An ssh that fails on the host itself, such
as a config file with bad owner or permissions, stops the wait at once
with "fails on this host, not in the guest"; `ltvm doctor` checks the
ssh client config.

Options can go anywhere after `cluster create <name>`, between the
target and the node specs included.

Every node's `/etc/hosts` names every member of its cluster, written by
`cluster create` and again by each `cluster deploy`, so the nodes find
each other without the host's DNS. A cluster created by an older ltvm
gets it at its next `cluster deploy`.

With two or more clients, `cluster deploy` mounts the first client's NFS share
at `/mnt/shared` on every node and defaults `SHARED_DIRECTORY` to
it. Lustre's sanity-pcc and sanity-hsm suites need this shared path.

A cluster record whose VMs are all gone, because they were destroyed one
by one, is removed with the last of them, and `cluster create` replaces
one it finds.

`cluster exec <role>` fans out and exits non-zero if any node did.
`cluster ssh <role>` is interactive and lands on the first node.

Security suites need a cluster, not one VM: on a single node every
connection is over `0@lo`, which Lustre never gives a security flavor
(LU-13343), so sanity-krb5 and sanity-sec's SSK runs (`SHARED_KEY=true`)
cannot pass there.  SSK needs nothing more.  sanity-krb5 needs a KDC and
keytabs, which one command sets up after `cluster deploy` (KDC on the
first MDS, realm LTVM.TEST; rerunning keeps the keys, recreating the
cluster loses them).  The lgss_keyring request-key rule comes with the
deployed Lustre, not from this command.  Nodes may be Rocky (EL) or
Ubuntu/Debian in any role, the KDC included; Ubuntu servers use the
`ubuntu2604-server` target.  test_151 needs the MGS and the OSS on
different nodes: on one host their connection is `0@lo`.

```bash
ltvm cluster deploy co2 --lustre-tree ~/lustre-release
ltvm cluster krb5 co2
```

### Fast networking between VMs: shmrdma and shmnet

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

### Multi-rail o2ib and link failures: --nic shmrdma, vm link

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
a ConnectX HCA was seen to take), connects time out, and frames are dropped.
`--silent` keeps the VM's own carrier up.  docs/SHMRDMA.md has the
detail.

### IPv6 NIDs

eth0 has no IPv6 address, so a cluster on IPv6 runs LNet on an extra
tcp NIC, which holds both families.  `--ip-family ipv6` writes
`FORCE_LARGE_NID=true` and the MGS's IPv6 NID into local.sh, and every
node then comes up with an IPv6 NID:

```bash
ltvm cluster create co6 rocky9 mgs+mds:co6-mds:2 oss:co6-oss:4 \
    client:co6-c1 --nic tcp:net=tcp0
ltvm cluster deploy co6 --build <tree> --ip-family ipv6 --mount
for n in co6-mds co6-oss co6-c1; do ssh $n lctl list_nids; done
```

Mounting needs Lustre 2.17.60 or later (LU-18041); older trees fail
the mount with "target UUID must be 40 characters or less".  For
Autotest's review-dne-ipv6 group, use the suite queue's `ipv6` shape
(below).  docs/IPV6.md in the ltvm checkout has the rest.

### Failover pairs

To move a target between 2 servers (`fail mds1`, replay and recovery
tests with a real failover), give a server a failover partner:

```bash
ltvm cluster create co2 mgs+mds:co2-mds1:1 oss:co2-oss:2 client:co2-c \
    --failover co2-mds2=co2-mds1
ltvm cluster deploy co2 --build <tree>
ltvm suite run co2 replay-single --only '0a 0b' --wait
```

The partner is a new node (not a node spec) with the role `failover`.
Its QEMU opens the primary's MDT and OST disks, so `/dev/vdb` is the
same MDT on both guests.  `cluster deploy`
writes the partner into `cfg/local.sh` as `mds1failover_HOST`.  When
the primary is the MGS, it also writes `mgsfailover_HOST` and puts both
NIDs in `MGSNID`.  The framework formats the target with `--failnode`,
which turns on ldiskfs MMP.  MMP stops a second Lustre mount on the
partner with EBUSY after about 11 seconds.  MMP does not stop a raw
`dd` to the device, so do not write to the device from the passive
node.  ZFS works too: `multihost=on` stops the second import.

To fail a server over by hand, use `cluster failover`, not a hand
mount.  It puts the fault on the host, then mounts the targets on the
partner through the test framework.  Thus the framework's record of
the active node stays correct for `cluster failback`:

```bash
ltvm cluster failover co2 co2-mds1 --how kill --json
ltvm cluster status co2 --json --wait-recovery 300
ltvm cluster failback co2 co2-mds1
```

`--how` is `umount`, `kill` (power loss), `panic` (vmcore, then a
reboot) or `freeze` (SIGSTOP, Linux hosts only).  The `split-brain`
method cuts the link of a primary that runs.  It then checks that MMP
refuses the takeover: exit 0 means MMP refused it.  Neither action waits for
recovery.  `cluster status --wait-recovery SECS` waits, and exits 1
if the cluster is not ready after SECS.  A failed primary that stays
down passes when its partner holds its targets; any other node that
does not answer, and a client import in REPLAY_WAIT, do not.  A suite deletes the framework's record of where each facet is.  Thus
`suite run` and `cluster llmount`/`llumount` refuse while a target is
on its partner, and name the failback to run.

For suites with hard failures, add `--env FAILURE_MODE=HARD`.  The
framework then cuts a node's power through `ltvm-power`, which asks a
service on the host, and gives it back once the node is down.
`ltvm-power` logs this, so `suite status` reports only other reboots
as crashes.  If `suite status` warns that a node "was crashed, not
powered off", the service was out of reach: run `cluster deploy`
again.  From the host, `ltvm vm power <vm> off|on` does the same to
one VM; a VM that is off still has its QEMU, and `ltvm list` shows it
as `off`.  Each `fail` moves the targets: an odd number of them
(`ONLY_REPEAT=5` of a test that fails once) leaves the targets on the
partner, so run `cluster failback` after, or use an even repeat count.
When the failback's mount fails, the targets are mounted nowhere and
it says so: run the failback again, or `ltvm cluster llmount`.  A
cluster last deployed before that log existed still reports these
reboots: `cluster deploy` installs the new helper.

A primary has one partner at most.

### VMs on another host

`--host HOST` makes a VM on another host, an ssh destination (`host`,
`user@host`, `user@host:port`) that this user reaches with a key and
where the same ltvm is on PATH:

```bash
ltvm create co3-single rocky9 --host big1            # one VM there
ltvm deploy-lustre co3-single --build <tree> --mount # as if it were here
ltvm cluster create co3 mgs+mds:co3-mds1:2 oss:co3-oss1:4 client:co3-c1 \
    --host big1                                      # a whole cluster there
```

Every command about the VM works from here (what runs where is under
the next heading), `vm reimage` too.  A cluster that is whole on one
host needs no NIC on a shared network: its nodes meet on that host's
own VM network.  `--host` with `--node-host NODE=OTHER` (or `=local`)
puts some nodes elsewhere, and then the next heading's rules apply.

An interrupted create, by Ctrl-C, a kill or a lost terminal, destroys
what it had made, on every host.  `kill -9` cannot be caught: `ltvm
list` here and on the host shows what it left.

### Clusters across hosts

One cluster can span hosts: some nodes run on this host, others on
hosts reached over ssh, where the same ltvm is installed.  This host
builds, deploys and runs the cluster.  Each host's VMs sit on its own
NAT'd network, so every node needs one NIC on a network the hosts
share: an InfiniBand VF (LNet o2ib), or a NIC on the hosts' own
Ethernet (LNet tcp).  A cluster can mix the two: then every node has
the Ethernet NIC, and the servers and InfiniBand clients a VF as well.

```bash
# InfiniBand: one VF of its own host's HCA per node
ltvm cluster create mh rocky9 --kernel 5.14-rhel9.7 --mem 4096 \
    mgs+mds:mh-mds1:2 oss:mh-oss1:4 client:mh-c1 client:mh-c2 \
    --node-host mh-mds1=cluster1.local --node-host mh-oss1=cluster1.local \
    --node-nic mh-mds1=passthrough:0000:02:00.1 \
    --node-nic mh-oss1=passthrough:0000:02:00.2 \
    --node-nic mh-c1=passthrough:0000:02:00.1 \
    --node-nic mh-c2=passthrough:0000:02:00.2

# Ethernet: every host on one wired L2 network, its port named here
ltvm cluster create mt rocky9 mgs+mds:mt-mds1:2 oss:mt-oss1:4 client:mt-c1 \
    --node-host mt-mds1=cluster1.local --node-host mt-oss1=cluster1.local \
    --nic tcp:lan=eno1

# Mixed: servers on both, mx-c1 an InfiniBand client, mx-c2 a tcp one
ltvm cluster create mx rocky9 mgs+mds:mx-mds1:2 oss:mx-oss1:2 \
    client:mx-c1 client:mx-c2 \
    --node-host mx-c1=cluster4.local --node-host mx-c2=cluster4.local \
    --nic tcp:lan=eno2 \
    --node-nic mx-mds1=passthrough:0000:02:00.5 \
    --node-nic mx-oss1=passthrough:0000:02:00.6 \
    --node-nic mx-c1=passthrough:0000:02:00.3

ltvm cluster deploy mh --build <tree>
ltvm suite run mh sanity --wait
```

Creating them needs no sudo on any host.  An admin names the devices
VMs may use once per host, and that lasts across reboots:

```bash
sudo ltvm install --allow-nic tcp:lan=eno1 \
    --allow-nic passthrough:0000:02:00.1    # repeat for more
```

An interface gets 8 macvtap ports, one per running VM (`--nic-ports N`
for more); a bridge gets a line in the bridge helper's ACL and has no
limit; a PCI device is bound to vfio-pci from then on, so name a VF the
host itself does not use.  `ltvm doctor` lists them and what is wrong
with them, and `cluster create` asks every host before it creates any
node, and says which command is missing where.

- `--node-host NODE=HOST`: HOST is an ssh destination (`host`,
  `user@host` or `user@host:port`) that this user reaches with a key
  (BatchMode), and whose user is in the `ltvm` group there.  ltvm on
  HOST creates, starts, stops and destroys the node.
- `--node-nic NODE=SPEC`: an extra NIC for one node, in `--nic`'s
  syntax: a node's own VF, or `tcp:lan=IFACE` where a host names its
  port differently.  One VF goes to one node.  A VF that a stopped VM
  holds is still taken: `ltvm create` refuses it.
- `tcp:lan=IFACE`: the NIC's TAP joins IFACE if it is a bridge (br0),
  else the NIC is a macvtap port on IFACE, which leaves the host's own
  use of it alone.  Wired Ethernet only: Wi-Fi, and switches or clouds that allow
  one MAC per port, drop the VMs' frames.  A macvtap VM cannot reach
  its own host through that NIC (it does not need to).
- One port per host is enough: the port the host itself uses works,
  and the host keeps its address.  When that port is in a bridge or a
  bond, name the bridge or bond (`lan=br0`); ltvm refuses the member
  port.  A spare port (`lan=eno2`) keeps the cluster's traffic off
  the host's own.  The nodes' addresses travel on that wire like any
  other's: on a shared LAN pick a `--cluster-subnet` nobody uses
  there, and remember the nodes are test images that let root in
  over ssh; on a LAN you do not trust, use a port or VLAN of their
  own.  If the host filters bridged traffic (bridge-nf-call-iptables
  on, as Docker sets it), its firewall applies to a bridge's VMs; a
  macvtap's traffic bypasses the host's firewall.
- `--cluster-subnet CIDR` (default 10.199.0.0/24): each node's link
  gets an address from it, in node order; on a shared Ethernet pick
  one no other machine uses.  `/etc/hosts` on every node names the
  nodes by these addresses, and LNet runs on the link (`o2ib0` or
  `tcp0`), so the MGS NID is there.  InfiniBand needs a subnet manager
  on the fabric (opensm on one host).
- A mixed cluster meets on Ethernet: names, ssh and NFS use the
  `--cluster-subnet` addresses, and a node with a VF also gets one on
  InfiniBand from the next subnet (10.199.1.0/24).  Servers run LNet
  `o2ib0,tcp0`, a client with a VF `o2ib0`, one without `tcp0`, and
  MGSNID lists the MGS on both (`10.199.1.1@o2ib,10.199.0.1@tcp`).
  Without an LNet router an InfiniBand-only node cannot reach an
  Ethernet-only one, so ltvm refuses a node with no `lan=` NIC or a
  server with no VF there.
- This host reaches a remote node through its host: its record here
  (`/opt/qemu-vms/sockets/remote/NODE.info`, copied with `ltvm vm
  record NODE` on that host) spells its IP as `IP~HOST`, and ssh to it
  goes through HOST.  `cluster exec`, `vm exec`, `cluster deploy`,
  `llmount` and `suite run` work on it.
- `start`, `stop`, `destroy`, `vm console-log`, `nmi`, `snapshot`,
  `restore`, `set` and `link` on a remote node run on its host, and `vm
  crash-collect` collects there and copies the dump here.  `ltvm list`
  names the remote nodes and their hosts.  Destroy or start a node from
  the host that created the cluster: its own host does not know the
  cluster.
- A claim made here is made on the node's host too, for 12 hours from
  the last claim or deploy (that host cannot see this session end);
  `ltvm release` ends both.
- Not for a cluster that spans hosts: `ltvm vm reimage` of a node (its
  address and keys for the other nodes are on the root disk), and
  memory snapshots and forks of the cluster, which stop all nodes
  together on one host.
- Refused across hosts, as they cannot cross: `--failover` (the pair
  shares disks), shmnet/shmrdma NICs and `--shmrdma` (shared host
  memory), plain tcp/softroce NICs (each host's NAT'd network), a
  cluster-wide `--nic passthrough`, a node with no link, or with two
  VFs or two `lan=` NICs.  `cluster create --dry-run` shows where each
  node goes and its addresses.

## Running tests

For a whole suite, or a long `--only` list, use `ltvm suite`.  It starts
the suite the way CI does -- unmounted, `CLEANUP_DM_DEV=false`, `auster
-k -v -r -H`, detached under its own session keyring -- each of which
was a wrong result when left out (the paragraphs below say why):

```bash
id=$(ltvm suite run co1-single sanity)          # returns at once
ltvm suite run co1-single sanity --only '39r 42a'
ltvm suite run co1-single sanity --start-at 56 --stop-at 130   # a split
ltvm suite run co2 sanity-sec --env SHARED_KEY=true --wait  # cluster
ltvm suite status co1-single [$id]   # running / done rc=N / died
ltvm suite collect co1-single $id    # logs to ./ltvm-suite/..., summary
ltvm suite collect co1-single $id --debug-logs   # the debug logs as well
```

A `--only` run reports each requested subtest as passed, failed,
skipped (with the reason) or missing (a typo, or the run stopped
first): `requested: 2 of 5 passed` and a warning in the text summary,
`requested.not_passed` under `--json`. Setup and cleanup rows are not
counted as passes. With `--wait`, such a run exits 5 when nothing
failed but a requested subtest did not pass (a failure still exits 1).
`--require ran` allows skips but not missing subtests, and `--require
none` only reports, for the rare run where a skip is expected. Whole
suite and `--start-at`/`--stop-at` runs are unaffected:

```bash
ltvm suite run co1-single sanity --only '24H 100' --wait                 # exit 5 if 24H skips
ltvm suite run co1-single sanity --only '24H 100' --wait --require ran   # skips allowed
```

`--random-order` runs the selected subtests (or the whole suite) in a
random order, to find subtests that depend on the ones before them.
ltvm picks a seed and prints it with the command that replays the same
order; `--random-seed N` gives the seed yourself. The seed is in the
summary (`random_order` under `--json`), in `random-order.json` beside
the results and in `inputs.json`, and the summary says whether the
subtests started in the planned order. The order is a sort by a hash
of the seed and each subtest's name, so a narrower `--only` with the
same seed keeps the order of the subtests it still has: useful for
cutting a failing order down. Expect failures that file order never
shows; most are order dependencies in the suites, not Lustre bugs:

```bash
ltvm suite run co1-single sanity --only 0-30 --random-order --wait
ltvm suite run co1-single sanity --only 0-30 --random-seed 81234 --wait  # replay
ltvm suite queue sanity ... --random-order   # each job's subtests shuffled
```

`ltvm create` makes 1 MDT unless told otherwise, and a suite's DNE
subtests skip on it: `suite run` on such a VM says how many ("about 67
of replay-single's subtests skip without more").  Make a VM for suites
with `--mdt-disks 2`, as the queue does.

Split a suite with `--start-at`/`--stop-at` (or `--only`, `--except`),
never `--env START_AT=`: auster clears ONLY, EXCEPT, START_AT and STOP_AT
before each suite, so as environment they ran the whole suite on every
VM.  `run` now turns them into the options, with a note.

**For more than one suite, or a suite split across VMs, use `ltvm
suite queue`** rather than making a VM per suite by hand.  It cuts the
suites into jobs using local timings and the host's expected capacity.
The planner compares cuts up to the default 40-minute chunk length and
normally picks the earliest projected finish. `--target-minutes M` picks the
first cut projected to finish within M minutes, starting with the coarsest.
If none meets M, it picks the fastest cut. Use `--chunk-minutes` on its own
to fix the nominal chunk length. The queue targets 85% of the memory and
CPU room left by host admission, with the disk floor still in force.
Resource estimates use the queue's suite and shape history where available.
Host admission supplies the fallback estimates.
`--resource-target PERCENT` changes that share. `--max-vms` and
`--max-clusters` are optional caps with no default count for new queues.
Long jobs go first, and a blocked cluster
gets an estimated reservation. Other jobs can fill spare room while preserving
that start. Workers reuse the machines that fit their next job and destroy
machines whose room the rest of the queue can use. A dry run shows the
estimated finish and mix of machines over time.

```bash
ltvm suite queue sanity sanity-pfl sanity-sec:SHARED_KEY=true \
    --lustre-tree ~/lustre-release --max-vms 6 --prefix co3q --dry-run
ltvm suite queue ... --subtests sanity=0a..48e --except-subtests sanityn=77k
ltvm suite queue sanity-krb5@cluster sanity ...   # a suite on a cluster
ltvm suite queue --subtests-key split \
    --max-vms 6 --max-clusters 2 ...   # each suite's lists on their shape
ltvm suite queue --resume ./ltvm-suite/queue-<date>-<time>  # runner died
ltvm suite queue --set DIR --max-vms 20 [--max-clusters 2]  # while it runs
ltvm suite queue --stop DIR           # stop the runner; guests' runs go on
ltvm suite queue --full [--zfs] ...   # every suite Autotest's full groups run
ltvm suite queue sanity sanityn@cluster --image-lustre [--target rocky9] ...
ltvm suite queue --review [--zfs] ... # the suites review testing runs on a patch
ltvm suite queue ... --host local --host big1   # suites spread over hosts
```

A suite inside a subtest (sanity-compr's and sanity-dom's sanity and
sanityn) is cut into jobs too, reported as `sanity-compr/sanity`, and
any failure inside fails sanity-compr's `test_sanity`. Select it with
`--subtests sanity-compr=sanity`, or part of it with
`sanity-compr:SANITY_ONLY="0a 1"`.

`--image-lustre` instead of `--lustre-tree` runs the Lustre the
target's image was built with: VMs get no deploy and clusters `cluster
deploy --image-lustre`.  The plan comes from the image's own test
scripts, which ltvm reads out of the image file (debugfs, no VM), and
its last line names the version.  It does not go with `--zfs`,
`--server-tree`, `--deploy-opt` or `--changed-since`.

**For a subtest that fails now and then, use `ltvm suite flake`**
rather than looping `ONLY=` by hand.  Reach for it whenever the job is
"reproduce this intermittent failure", "how often does 56x fail", or
"get me a node right after it fails": it runs the subtest in batches
(auster `ONLY_REPEAT`, no remount between iterations) on `--workers`
machines until the stop rule is met, and the machine that fails is
caught before cleanup: its auster logs with the debug logs dumped at
the failure, `lctl dk`, dmesg and any crash dump from every node are
saved, its nodes are paused with QMP stop, and `--dump` writes each
node's memory to a vmcore that `lustre-crash`/drgn open.  A VM that
dies or loses ssh is counted as infrastructure trouble, not as a
reproduction, and remade:

```bash
ltvm suite flake sanity 56x --lustre-tree ~/lustre-release --workers 4 \
    --prefix co3f --dump                       # until the first failure
ltvm suite flake sanityn 77k --shape cluster:servers=combined,clients=2 \
    --lustre-tree ... --failures 3 --time 120  # 3 failures or 2 hours
ltvm suite flake sanity 56x --on co1-single    # a VM already deployed
ltvm suite flake sanity 56x ... --failures 0 --iterations 2000  # a rate
ltvm suite flake --status DIR      # counts, rate interval, workers
ltvm suite flake --thaw DIR        # unpause the frozen nodes, then ssh
ltvm suite flake --release DIR     # destroy them when done
```

The runner stays in the foreground: start it in the background and
read `--status DIR` (`--json` for the numbers).  It runs where its VMs
run; on a busy host, run it on the spillover host instead.  A subtest
that only skips on the shape stops the farm.  `--prep SCRIPT` runs a
script on every node first (a fail_loc hook, a test of your own).
docs/FLAKE_FARM.md has the details.

`--timewarp` skips idle guest time on single x86_64 Rocky 8/9/10,
Debian 13, mainline or Ubuntu 26.04 server VMs, and on aarch64 Rocky 9/10
VMs on arm64 Linux or an Apple silicon Mac. Cluster jobs and single
VMs on unsupported targets or with NVMe PI run in ordinary time. The option defaults to off.
Try `ltvm suite queue --review --subtests-key split --timewarp
--lustre-tree <tree> --dry-run` to see the clock mode of each job.
Resume keeps the planned modes.
Results record the skipped time, and only ordinary jobs train the
timing store. A phase (setup, a subtest, cleanup) that skips more than
`--timewarp-budget` guest seconds (1800 by default) without
test-framework progress returns the run to ordinary time, so a hung
test ends by the queue's deadline; `guard` in timewarp.json names it.
`--timewarp-vcpus N` gives the time warp jobs' VMs N vCPUs instead of
`--vcpus`. On recovery-small, 2 vCPUs ran about as fast as 4 on two
thirds of the host CPU, but fewer vCPUs can hide races.
Read `docs/TIMEWARP.md` before relying on it.

`--dial PCT` (try it with `--dry-run` first) runs only the subtests
with the most bugs caught per GB-hour of VM RAM (by Autotest's last
year of review testing), up to PCT% of the run's GB-hours; the plan
says what share of the estimated catches that keeps and which subtests
it leaves out.  Subtests with no data always run.  `--dial-rotate N`
also runs 1 in N of the left-out ones, a different slice for each
commit.  Use it for a quick local check; Autotest still runs everything
on the pushed patch.  The plan also shows what 10% to 100% would keep,
and `dial-table.tsv` in the queue dir (`--dial-table FILE` on a dry
run) has every subtest's cost, value, rank and decision.  `ltvm suite
dial` explains how it works and where the numbers come from.

`--changed-since REV` (for a patch, `HEAD~1` or `origin/master`) makes
the subtests the tree changed since REV mandatory: a changed `.ltsh`
file, a changed `test_X` function or `run_test X` line, and the ONLY
subtests of the commits' Test-Parameters.  `--must-run SUITE=LIST` names
more.  Mandatory subtests run whatever `--dial` does, and the dial
ranks only the rest; the plan lists each with its reason, and changed
helpers with their callers (not made mandatory).  They must also pass:
the queue fails (exit 5 when nothing else failed) if one fails, skips
or has no result, and the summary lists each one's outcome.
`--require ran` lets a mandatory subtest skip (still printed as a
warning); `--require none` only reports.
The plan ends with the whole queue's estimated cost in GB-hours of
guest RAM: what the dial ranked and kept, mandatory subtests, those
that always run, and each job's fixed setup.  The dial's own share is
only the first of these.

A job runs on a shape: `single` (the `--vcpus`, `--mem`, `--mdt-disks`
VM) or `cluster` (an MGS+MDS host with 2 MDTs, an OSS with 4 OSTs, two
clients, 1536 MB a node).  Every VM gets 4 vCPUs by default, because
fewer hide races; `--vcpus` or a shape's `vcpus=` changes it.  A single
VM gets 1792 MiB (2048 with `--zfs`), 2 MDTs and 4 OSTs unless `--mem`, `--mdt-disks`,
`--ost-disks` or a shape's settings change them.  The subtests that
need more (4 MDTs, 8 OSTs, 2.5 GiB, bigger disks, a client on its own
node, MDTs on two hosts) or one MDT run together in jobs of their own
on a shape that has it (`suite_shape.SUBTEST_NEEDS`).  ZFS-only
subtests of an ldiskfs queue get a VM with ZFS targets when the Lustre
build has ZFS (`ltvm build lustre --zfs`); without it the queue names
them as it plans.  The subtests that need shared keys or GSS
(sanity-sec 28 to 33, 100 to 106 and others) get an MDS, an OSS and a
client with `SHARED_KEY=true`.  `docs/SKIPPED_TESTS.md` lists what a review still
skips and what each needs.  Which subtests
need 3 or 4 MDTs the queue reads from the tree's scripts (an MDSCOUNT
guard in the subtest, or `requires: mdtcount` in an `.ltsh` header),
and only those go to a 4-MDT VM; replay-single's 112a to 112n, 117 and
136 do, and its other DNE subtests run on the 2-MDT VMs.  Jobs
are sized for the host or set by `--chunk-minutes`.  `--shape NAME=SPEC` defines
more (`c2=cluster:servers=combined,clients=1` for a server node holding
every target and one client, `c3=cluster:clients=3`,
`mgt=single:mgs=1,mdts=4`, `fs2=single:fs2=1`
for conf-sanity's second file system on disks, `nis2=single:nics=2`
for two LNet interfaces, `fo=cluster:failover=mds+oss`,
`slow=single:slow=1` for SLOW=yes, `dne=cluster:mds=2` for two MDS
hosts with their MDTs round-robin, `mdt_placement=consecutive` on a
cluster for the old layout, `cluster:ipv6=1` for NIDs on IPv6), and
`SUITE@NAME` puts a suite on one.  `selinux=1` boots the clients
SELinux enforcing (a single VM whole), `ssk=1` runs the jobs with
`SHARED_KEY=true`, and `target=rocky8` makes the shape's machines on
that target.  A cluster can also have its MGT on a disk of its own
(`mgs=disk`), other backends for some targets (`ost_fs=zfs`), another
distro, kernel or image variant on its servers or one role of them
(`server_variant=selinux`, `oss_target=rocky8`), and run the suites from
a server (`run_from=mds1`).

Four more need no `--shape`.  `mdt4` is one VM with 4 MDTs, to run a
whole suite there (`replay-single@mdt4`); `--mdt-disks 4` does the
same for every single VM.  `o2ib` runs a suite with LNet on o2ib over
shmrdma, on one server and one client: `ltvm suite queue sanity@o2ib
sanity-lnet@o2ib ...`.  `ipv6` is Autotest's review-dne-ipv6
(2 MDS nodes with 4 MDTs, an OSS with 8 OSTs, 2 clients, LNet on IPv6
NIDs), so `ltvm suite queue sanity@ipv6 sanity-lnet@ipv6 --max-clusters
1 ...` runs that group.  `dne-selinux-ssk` is the layout of Autotest's
two SELinux review groups (rocky8, 2 MDS hosts with 4 MDTs, an OSS with
8 OSTs, 2 SELinux-enforcing clients, servers not, SSK on).
Build its client image once; the queue refuses to start without it:

```bash
ltvm build lustre rocky8 --lustre-tree <tree>
ltvm build image rocky8 --variant selinux --lustre-tree <tree>
ltvm suite queue sanity@dne-selinux-ssk \
    sanity-sec@dne-selinux-ssk recovery-small@dne-selinux-ssk \
    sanity-selinux@dne-selinux-ssk --lustre-tree <tree> --max-clusters 2
```

The image is labelled when it is built, so its VMs boot enforcing
straight away (one built on macOS relabels at first boot instead, which
takes minutes).  sanity-selinux test_4 skips there, as in Autotest: the
stock policy does not allow its role changes.  With `--subtests-key split`, each suite in the
file runs its `single` list on single VMs and everything else of it
(`cluster`, `unsure`, and subtests in no list, which it notes) on a
cluster; an entry's `"shapes": {"mgt": ["5f"]}` sends those to shape
`mgt` instead (the file's `_shapes` defines each such shape, so the
bundled file needs no `--shape`; a `--shape` of the same name wins), and a skip of one of those on its shape is an error in
the summary (`--no-placed-skips-fail` turns that off): a shape too
small for a subtest makes it skip, not fail.  A suite the file does not
name runs whole on `--default-shape`.

**Interop** (servers on one Lustre version, clients on another) is a
queue too: `--server-tree DIR` deploys DIR's Lustre to the servers
(`cluster deploy --server-only`) and `--lustre-tree`'s to the clients
(`--client-only`), whose test scripts run the suites, as in Autotest.
Every job runs on a cluster, by default `interop`, a server holding
every target and one client. If only `--max-vms` is given, the interop
queue uses that cap for clusters.  The clients take `--target`/`--kernel`, the servers
`--server-target`/`--server-kernel`:

```bash
ltvm suite queue sanity sanityn --lustre-tree ~/lustre-2_15 \
    --target rocky8 --server-tree ~/lustre-release --server-target rocky9 \
    --max-vms 6 --chunk-minutes 20 --dry-run
```

`--server-tree mds=DIR`, `oss=DIR` and `mgs=DIR` (repeatable; the same
with `--server-target` and `--server-kernel`) give one role's nodes a
release of their own, on a cluster whose servers are separate hosts.

Its timings are kept apart from same-version runs, under the two
releases (`interop=s2.17.60-c2.15.8`), and summary.json's `interop`
names both trees and versions.

Results land in the queue dir (`./ltvm-suite/queue-<date>-<time>/`,
or `--queue-dir`): `jobs/<job>/` as `collect` makes them, and a summary
of pass/fail/skip per suite, planned subtests that left no result
(`not run`), and the VM-hours, vCPU-hours and GB-hours it cost, per
shape and in all.  Pick a `--prefix` no VM uses: it refuses names that
exist (VMs `PREFIX1`..., clusters `PREFIX-cl1`...), and never deploys
to or destroys a VM or cluster another owner made.

Several queues on one host share it by `--weight` (default 1): each
gets its weight over the sum of the running queues' weights, a queue
needing less leaves the rest to the others, and freed room goes to the
queue furthest below its share. A queue started on a full host reaches
its share as the others' jobs finish; nothing is evicted for it. VMs
you make by hand are admitted as before and are never held for a
queue. To see where things stand:

Change a running queue's target with `--set DIR --resource-target PERCENT`,
or set a machine cap with `--max-vms N` or `--max-clusters N`. A decrease
allows active jobs to finish before reclaiming their machines. Stop a runner with
`--stop DIR`, never `pkill -f` (its pattern also matches your own ssh
command line): it ends as Ctrl-C does, the guests' runs go on, and
`--resume DIR` picks them up.  The queue makes a machine only while the
filesystem holding the VM disks keeps `--disk-floor` (default 15G) free
after the machines have grown, waits otherwise (`ltvm create` refuses,
or waits under `--wait`, by the same floor for the VM it makes), and resumes its own
guests QEMU paused on a full disk (io-error) once there is room;
`--status` shows the free space, any such guests, and what the queue is
short of when it makes no more machines.

```bash
ltvm suite queue --status DIR --json   # jobs, work left, finish estimate
ltvm suite queue --status              # every queue running here
ltvm host capacity --json              # room to admit now, and each
                                       # queue's weight, share and use
```

**One queue over several hosts:** `--host`, once for each.

```bash
ltvm suite queue --review --lustre-tree ~/lustre-release --kernel 5.14-rhel9.9 \
    --host local --host big1 --host me@big2:2222,vms=20,dir=/nvme/q
```

The queue is planned here, and every suite then runs whole on one host,
as a queue of that host's own: give it several suites, since one long
suite takes as long as it did.  Suites go, longest first, to the host
that would finish them earliest by the memory and CPUs it has free at
the start (a host too full for one machine gets none), and
`--dry-run` shows the split.  `vms=`, `clusters=` and `prefix=` are that
host's `--max-vms`, `--max-clusters` and `--prefix`, `dir=` is where its
trees and results go (default under `~/.local/state/ltvm`), and `ltvm=`
its ltvm when that is not on PATH.  A `--max-vms` given for the queue
holds for each host without a `vms=`.  Leave out `local` and nothing
runs here.

Each host needs the target's image, and is asked before anything starts:
it must be able to make the VMs, and boot the same kernel as the others.
The Lustre trees are copied there with what `ltvm build` staged, and are
built there only if the host's kernel build differs.  A path in another
option (`--create-opt`, a shape's) names a file on each host.

The tree's copy (about 1 GB) stays on the host for the next queue from
the same tree, and so do each queue's results there: delete them under
`dir=` when they are no longer wanted.

This host follows the queues, brings the results back and prints one
report, with machines named `HOST:VM`.  Ctrl-C only stops the following.
`--status`, `--set`, `--stop` and `--resume` on the queue's directory act
on every host.  A host out of reach for 30 minutes is given up on and
the queue fails; `--resume` picks it up again, and its suites are not
moved to another host.

A cluster runs it from its first client.  `--wait` collects at the end
and exits non-zero on any failure; `status` flags a node that rebooted
during the run (a crash: `ltvm vm crash-collect <node>`).  One suite at a time per
VM or cluster; `run` refuses a second.

A suite that passes ends unmounted, on ldiskfs and ZFS alike: auster
mounted Lustre, so it cleans up after a clean run (a failed one is
usually left mounted).  For ad-hoc checks afterwards, `ltvm llmount <vm>`
(`ltvm cluster llmount <cluster>`) mounts it again, reformatted.

Collected logs go to `./ltvm-suite/<target>/<run-id>/` under the
directory you run from; `run` and `collect` print the full path, and
`status` shows `collected to <dir>` once a run has been collected.
`--results-dir DIR` on `collect` or `run --wait` puts them elsewhere:
use it when the current directory is a git tree that should not get
them.  The `*.debug_log.*` files stay in the guest unless `collect` or
`run --wait` is given `--debug-logs`; the summary says how many were
left.

For a patch-level run, `--short-timeouts` (on `suite run` and `suite
queue`) sets `ldlm_enqueue_min=20` on every node and `RECOVERY_TIMEOUT=5`:
the recovery suites finish 20 to 35% sooner with the same results.
Leave it off for branch and batch runs, which keep the real timeouts.

To test the network code on a single VM, add `--real-nids` to `suite
run` or `suite queue`: the VM talks to itself through socklnd (o2iblnd on
a SoftRoCE VM) instead of `0@lo`, which bypasses the LND.  It works with
`--timewarp`.  The deployed Lustre needs one LNet change; without it the
run stops before the suite and says so.  See docs/REAL_NIDS.md.

To see where a run's time goes, add `--wait-census` to `suite run` or
`suite queue`.  Every `sleep` the suite's shells run is logged with its
subtest and call stack, and each node's CPU use is sampled once a
second; `collect` brings both back under `waits/<node>/` (not with
`--timewarp`, whose clock is not the wall clock).  Then:

```bash
ltvm suite waits ./ltvm-suite/co1-single/<run-id> --source <tree>/lustre/tests
ltvm suite waits <queue-dir> -o waits.json   # every job of a queue
```

prints wall time split into sleeps, other idle (no node busy, no sleep:
a timeout inside Lustre, a remote command) and busy, per suite and
subtest, then the sleeps by call site and framework helper, and which
timeout each one scales with.  Subtest edges come from whole-second
banners, so per-subtest figures are good to about a second.

For a single subtest by hand:

```bash
ssh co1-single 'sudo -E ONLY=42a bash /usr/lib64/lustre/tests/sanity.sh'
ssh co1-single 'cd /usr/lib64/lustre/tests && sudo -E ./auster sanity --only 42a'
```

auster's `-s` is `SLOW=yes`, not "suite": CI runs `SLOW=no`, so leave it off
unless the slow tests are the point.  Through ltvm it is `--slow`, on `suite
run` and `suite queue`; a queue without it names the subtests it leaves out.

Mount first. Only llmount.sh formats the targets, so on a VM that has
never been mounted a bare `sanity.sh` fails setup with "has not been
formatted with mkfs.lustre". `deploy-lustre --mount` or `ltvm llmount
<vm>` does it (`ltvm cluster llmount <cluster>` for a cluster), and
`deploy-lustre` without `--mount` says so when the targets are blank.
`REFORMAT=yes` on the suite, or `auster -r`, formats as well. Both
`llmount`s take down a Lustre that is already mounted and reformat, as
`deploy-lustre --mount` does.

For a whole suite, start unmounted, as CI does, and let auster format
and mount:

```bash
ssh co1-single 'cd /usr/lib64/lustre/tests && bash llmountcleanup.sh &&
    auster -k -r -H sanity'
```

A suite that finds Lustre already mounted -- by `deploy-lustre --mount`,
`llmount`, or an earlier suite in another shell -- takes the raw disks
(`/dev/vdb`...) as each target's device instead of the dm-flakey mapper
it is mounted through, so tests that read the device behind Lustre's back
see stale data: sanity 39r fails every time.  `-H` makes `--only` honour
the suite's `ALWAYS_EXCEPT` list; without it, a test named in `--only`
runs even when CI skips it as known-broken.

After llmount or a suite, each server target sits on a dm-flakey device,
`/dev/mapper/<facet>_flakey` (`mds1_flakey`, `ost1_flakey`), and is
mounted as type `lustre_tgt`. To remount one by hand use that device and
type: `mount -t lustre_tgt /dev/mapper/ost1_flakey /mnt/lustre-ost1`.

A suite left running after the ssh that started it has gone needs a
session keyring of its own:

```bash
ssh co1-single 'cd /usr/lib64/lustre/tests &&
    setsid nohup keyctl session - ./auster -k -r -H sanity-sec \
    > /tmp/sec.out 2>&1 < /dev/null &'
```

Without `keyctl session`, the job inherits the ssh login's keyring,
which is revoked at logout, and every encryption test then runs
without encryption: mount reports "could not insert dummy encryption
key into session keyring" and sanity-sec fails a dozen tests.

Auster logs land in `/tmp/test_logs/YYYY-MM-DD/HHMMSS/` inside the VM.
Redirect long runs to a file and grep the file afterwards rather than
piping a slow command through `grep`.

The VM's shape is in `cfg/local.sh`: deploy appends blocks setting
`MDSCOUNT`, `OSTCOUNT`, `MDSDEV*`/`OSTDEV*`, the sizes and `FSTYPE` (and
on a cluster which node holds what) after the stock `${VAR:-default}`
lines. The two counts and `FSTYPE` still take the environment's value,
as on a stock tree, so `MDSCOUNT=1` or `OSTCOUNT=1` runs fewer targets
than the VM has (a larger one puts the extra OSTs in files under /tmp),
and `FSTYPE=ldiskfs` runs ldiskfs on a VM deployed with `--zfs`. Reformat
with the same count:

```bash
ssh co1-single 'cd /usr/lib64/lustre/tests && MDSCOUNT=1 bash llmount.sh'
ssh co1-single 'MDSCOUNT=1 ONLY=42a bash /usr/lib64/lustre/tests/sanity.sh'
```

For more OSTs than disks -- sanity-ec wants 8 -- deploy with
`deploy-lustre --ost-count 8` (or `cluster deploy --ost-count 8`): the
OSTs past the disks are files in the root filesystem, sized to fit it,
and later deploys keep the count until `--ost-count 0`.  Later deploys,
`--userspace-only` included, keep the `FSTYPE` and the cluster block
too; `--fstype zfs` with `--userspace-only` pins ZFS on a VM that has it.
`ltvm suite queue` gives sanity-ec its 8 OSTs by itself: its jobs run
on a copy of their shape with 8 OST disks (`single-osts8`).

ZFS comes from the target's release (`--zfs`), another release
(`--zfs-version 2.4.3`, any OpenZFS release tag), or your own OpenZFS
tree with a fix in it (`--zfs-source ~/src/zfs`, a git checkout or an
unpacked tree), on `build zfs`, `build lustre`, `deploy-lustre` and
`cluster deploy` alike. A source build is versioned by its META version
and a digest of its files, so an edit rebuilds and an unchanged tree
does not; deploy ships the ZFS the Lustre build used. Where the shared
artifacts are not yours, ZFS builds into `~/.cache/ltvm`.

A ZFS deploy caps the ARC at a quarter of the guest's memory (at least
640 MiB, below which a large Lustre transaction can hang), since ZFS's
own default of most of memory runs a VM out of it. `--zfs-arc-max` on `deploy-lustre` and `cluster deploy`, or
`LTVM_ZFS_ARC_MAX` in the environment (which reaches `suite queue`'s
deploys), takes `auto`, `off` (ZFS's default), a size (`768M`) or a
share (`30%`).

The rest -- devices and sizes -- are plain assignments and win over the
environment. A VM deployed by an older ltvm takes the counts and
`FSTYPE` from the environment only after its next deploy.

On a cluster the servers run parts of a suite (`rpc.sh`) from their own
`local.sh`, without the client's environment. There, point `CONFIG` at a
file that sources local.sh and then sets the count, on every node
(`cluster exec`):

```bash
printf '. /usr/lib64/lustre/tests/cfg/local.sh\nMDSCOUNT=1\n' > /root/one-mdt.sh
CONFIG=/root/one-mdt.sh ONLY=42a bash /usr/lib64/lustre/tests/sanity.sh
```

## Bisecting a regression

`ltvm bisect commits` finds the first commit a test fails on, testing
several commits a round (`--ways`, default 4), each built in a worktree
of its own beside the checkout and run on VMs that one `ltvm suite
queue` per host makes and destroys.  Use it rather than a `git bisect`
by hand: an 8 way split needs about 4 rounds over 3,000 commits, not 12.

```bash
ltvm bisect commits --lustre-tree ~/lustre-release --good GOOD --bad BAD \
    --suite sanity --only '64d 64e' --judge 64e --fail-rate 0.5 \
    --ways 6 --host local:vms=2 --dry-run     # the range and first round
ltvm bisect commits ... --script check.sh     # exit 0 pass, 125 cannot test
ltvm bisect status DIR [--json]               # verdicts so far, the report
ltvm bisect stop DIR; ltvm bisect resume DIR  # nothing decided is redone
```

- `--only` runs the subtests; `--judge` names those whose result
  counts (the rest set the stage).  A requested subtest that skipped or
  has no result is never a pass: each run is pass, fail, skip, missing
  or infra (the VM, deploy, run or copy failed: says nothing, retried
  `--infra-retries` times, then "unclear").  A guest crash or hang
  during a judged subtest is a failure.  Both take spans (`60-70`).  A
  span holding a subtest that skips makes the run a skip unless one
  failed: name the subtest that matters with `--judge`.
- A commit that does not compile is skipped like `git bisect skip`; a
  build that failed on the host (no kernel artifacts, podman) is
  infrastructure and retried.  Skipped commits next to the boundary
  make the answer a range (exit 4), and the report lists them.
- The first round also runs the good and bad commits: if the test fails
  on the good one or passes on the bad one, the bisect stops (exit 3)
  and says so.
- Flaky test: give `--fail-rate P` (how often one run fails on a bad
  commit).  A commit is good after enough passes, and the last good
  commit gets more runs before the end, so the boundary holds with
  `--confidence` (0.95) over the whole search; the report gives the
  probability.  Each run then gets a fresh VM, since runs that share a
  boot are not independent.  `--repeats N` instead runs each commit N
  times.  `--iterations N` adds ONLY_REPEAT within a run: it makes one
  run likelier to show the failure, but a run still counts once, and
  passes only if all N iterations ran.
- A pass above the first failure ends as "inconsistent" (exit 4): not
  one regression, or rarer than `--fail-rate`.  With `--fail-rate` such
  a commit is run again first, as often as the last good one.  Exit 1
  with the round left open means a host stopped answering: `resume`
  when it is back.  A host that loses a whole round before any run
  finishes on a VM gets no more commits until a `resume`, while another
  host works.
- Other hosts: `--host NAME:ssh=USER@HOST,port=N,dir=DIR,ltvm=PATH,vms=N`.
  `ltvm=` must be an ltvm with bisect (a checkout copied there will
  do), and commits travel as git bundles (`seed=URL` fetches the bulk
  from a public URL first).  Name each host's VMs with `prefix=`.
- A subtest that fails in a long run and passes alone: `ltvm bisect
  subtests --lustre-tree T [--commit REV] --suite sanity --subtest 857
  [--candidates '51a..56c']` finds the earlier subtests it needs (delta
  debugging, a fresh VM per case, judged on --subtest only) and prints
  the `ONLY` list to rerun.  Same hosts, policy and resume/status/stop.
- Everything is in the bisect dir (`--dir`): `bisect.json`, `bisect.log`,
  `builds/`, `rounds/<n>/<host>/` (each a suite queue's directory, with
  every run's logs and inputs.json) and `report.json`.

## Crashes and hangs

When a guest panics, QEMU dumps its memory from the host: the guest
reserves no crashkernel memory and runs no kdump. A watcher that starts
with each VM sees the panic (a pvpanic event on x86, else the console),
writes a vmcore to `/opt/qemu-vms/crash/<vm>/<date>/` with the console's
panic in `vmcore-dmesg.txt` beside it, and reboots the guest, in a few
seconds. `ltvm vm nmi` triggers one from the host; `echo c >
/proc/sysrq-trigger` from inside the VM does the same. The dumps go with
the VM when it is destroyed; `crash-collect` copies one out first.

`--kdump` on `create` or `cluster create` (or `ltvm vm set <vm> --kdump
on` on a stopped VM, or `[crash] kdump = on` in /etc/ltvm.conf for every
VM) boots the old way instead: `crashkernel=512M` reserved (256M for a
VM under 2 GB), kdump in the guest writing to `/var/crash/<ip>-<date>/`.
Use it only when the dump must come from the guest.

```bash
ltvm vm console-log co1-single
ltvm vm snapshot co1-single before-test
ltvm vm restore co1-single [tag]
ltvm vm exec co1-single lctl dl               # run a command; exit = its rc
ltvm vm nmi co1-single                        # NMI -> panic + dump
ltvm vm crash-collect co1-single --mod-dir <build>
ltvm vm crash-collect co1-single --trigger --mod-dir <build>
```

A command whose ssh drops mid-run (`vm exec` exits 255) may mean the
guest panicked: `vm exec` says so and names `console-log` and
`crash-collect` for it.

`crash-collect` takes the newest dump (from the host, or from the
guest's `/var/crash` under `--kdump`), resolves the matching vmlinux
itself and verifies its ELF build-id against the running kernel, exiting
non-zero when it finds no vmlinux at all. When the only vmlinux is from
another build, or either build-id cannot be read (a stopped VM has no
running kernel to ask), it uses that vmlinux and prints a warning naming
it: do not trust symbols from it until you have checked. A host dump is
collected from a stopped VM too. Pass the `.ko` directory of the build
that **crashed**
-- a `git checkout` does not rebuild, so the modules on disk are
whatever was built last. For reading the dump afterwards, see the crash triage skill.

## Compatibility gate

Before any Lustre-involving build, ltvm checks the tree against the
target's `lustre.mode`:

```bash
ltvm target validate rocky9 --lustre-tree <tree>   # 0 ok/warn, 1 refused, 2 error
ltvm build all rocky9 --lustre-tree <tree> --force-compat
```

The gate reads `lustre/kernel_patches/which_patch` for `server_ldiskfs`
and `lustre/ChangeLog` for `server_zfs`, and refuses combinations Lustre
upstream does not declare supported. `--force-compat` silences refusals,
not hard errors, and is for known work-in-progress branches only. It is
accepted by the `build` commands, `target build`, `target validate`,
`deploy-lustre`, `cluster deploy` and `make-install`/`make-reinstall`;
`target publish` runs no gate and does not take it.

## Sharing what was built

```bash
ltvm target publish rocky9                # bundle + upload a GitHub release
ltvm target publish rocky9 --no-upload    # build the tarballs only
ltvm target promote rocky9                # a merged branch's drafts go public
```

`ltvm build release --lustre-tree <tree>` rebuilds every published
target for the host's arch, in parallel, with a preflight and a check
of each result (`--dry-run` shows the plan); docs/RELEASING.md has the
procedure.

`ltvm target fetch` finds the published release built from this
checkout's inputs and downloads it.  Without one it takes the newest
published release, saying it was built from other inputs (`build
status` may show it stale), and asks for an ltvm update when that
release came from a newer ltvm.  Re-running when the local tree is
current finishes in under a second.
A publish from a branch makes draft releases, which `ltvm target
promote` makes public on the default branch after the merge;
docs/RELEASING.md explains.

## Hot and cold storage

A shared host may split the artifacts in two, in `/etc/ltvm.conf`:

```ini
[storage]
hot = /var/cache/ltvm      # SSD: active targets -- images, kernel build trees, ccache
cold = /mnt/data/ltvm      # HDD: inactive targets, old releases
```

`hot` is the artifacts directory (`LTVM_ARTIFACTS_DIR` overrides it);
`ltvm doctor` shows both. Move a target you are done with, and bring it
back before using it heavily:

```bash
ltvm target archive rocky8 [--arch x86_64]   # leaves a symlink; paths keep working
ltvm target restore rocky8
```

Both refuse while a VM uses the target and name the VMs. A running VM
always blocks: stop it, or leave the target where it is. `--force`
moves under stopped VMs, which keep working (a restore repoints any that
named the cold path); ask before using it on VMs that are not yours.
`build status` and `target list` mark archived targets as cold (with
`storage`/`cold_path` in `--json`), and `target fetch` refuses one until
it is restored.

## Inside a VM rather than on the host

`deploy-lustre` pushes Lustre into a VM from the host. The `make-*`
commands are the other direction -- ltvm running inside a machine it
built, installing onto that machine's own root:

```bash
ltvm make-install --lustre-tree <tree>
ltvm make-uninstall
```

Both refuse unless the machine is one ltvm built and the working
directory, or `--lustre-tree`, is a Lustre tree. On EL8/EL9 images ltvm
restarts itself under the image's `python3.11`; install podman first.

## On Google Cloud

**To run Lustre on Google Cloud VMs, export an ltvm image; do not build
Lustre from source on a stock cloud image.** The export carries ltvm's
kernel and the Lustre build baked into the target's image, so cloud
nodes run exactly what your local VMs run, and it takes minutes:

```bash
# the Lustre you want, baked into the image, then the GCE export
ltvm build lustre rocky10 --kernel 6.12-rhel10.2 --lustre-tree <tree>
ltvm build image  rocky10 --kernel 6.12-rhel10.2 --variant gce --lustre-tree <tree>
ltvm target export rocky10 --kernel 6.12-rhel10.2 --variant gce \
    --format gce --disk-size-gb 20 [--force]
```

The export prints the `lustre=` build it carries and the next commands:
copy the tar.gz to a bucket, then `gcloud compute images create ...
--guest-os-features=UEFI_COMPATIBLE,GVNIC --source-uri gs://...`. Keep
`UEFI_COMPATIBLE`, or GCE boots it through legacy BIOS. Create
instances from that image with `--network-interface=nic-type=GVNIC`.

- Use the `gce` variant (rocky10): it carries the Google guest agent,
  so `gcloud compute ssh` works. A base image cannot take GCE's SSH
  keys; bake one in with `--ssh-key` instead.
- The export fails if the asset already exists; check whether that
  asset (and an image made from it) already has the `lustre=` you want
  before exporting again with `--force`.
- To change Lustre on a running node instead: `ltvm make-install`
  (above), which needs podman and `ltvm target fetch` on the node.
- The image is ltvm's lab build with password SSH off: do not open
  port 22 to the world for longer than a test.
- Project, bucket and spending rules belong to whoever owns the cloud
  account; ltvm does not choose them.

`CLAUDE.md` ("Exporting Images", "Running ltvm inside a VM it built")
has the details: the disk format GCE needs, root growth at boot, and
the machine checks `make-install` makes.

## For agent controllers

Export `LTVM_OWNER_ID=<durable-session-id>` before creating VMs so the
owner metadata identifies the session rather than a pid; read it back with
`ltvm list --json`. Its `clusters` list gives each cluster's owner and
member VMs, and each VM row names its `cluster`; destroy a cluster with
`ltvm cluster destroy`, not node by node.

Destroy the VMs a task made when it is done: a stopped VM keeps its
disks, a few GB each. A build warns when the disk is nearly full;
`ltvm clean` then previews what can go (superseded kernels and images,
dead ltvm podman images, your suite queue templates unused for a week)
and lists VMs idle for two weeks, and `ltvm clean --apply` removes all
but the VMs.  `--template-days 0` takes every template no VM uses; the
next queue builds what it needs again.  It leaves podman images
alone while another ltvm builds, loads or removes some, and says so: run
it again after.

## Sharing VMs with other sessions

Other sessions on the host see the same VMs, and one deploying over
another's test run wrecks both.  Claim a VM before using it:

```bash
ltvm claim co1-single --tree ~/src/lustre-release   # or: ltvm claim (list)
ltvm release co1-single                              # when done with it
```

`deploy-lustre` claims an unclaimed VM for you.  `deploy-lustre`,
`llmount`, `start`/`stop`/`destroy`, `vm snapshot/restore/nmi/crash-collect/set`
and the cluster commands refuse a VM another live session has claimed, and
`ltvm list` shows `claimed=<owner>`.  When refused, use another VM or ask
the user -- do not `ltvm release --force` someone else's claim on your own.
Plain `ssh` is not gated, so claim before ssh-only work too.

A Claude Code session is recognised by itself (`claude:<session-id>`), and
its claims end when it exits.  Another agent exports `LTVM_OWNER_ID` and
`LTVM_OWNER_PID` (the agent's own long-lived process: each command it runs
is a fresh shell), or passes `--owner`/`--pid`; `--ttl 4h` ends a claim
after a while regardless.  A human's claims (`user:<name>`) last until
released, and a hand deploy never claims.

## Flags that apply everywhere

`--json` for machine-readable output, and `--verbose`.  Some commands
also take `--arch <arch>` to override the target's architecture (`build`,
`target`, `clean`, `create`, `cluster create`, `doctor --shmrdma`; the
rest refuse it), `--kernel <name>` (those that act on one kernel) and
`--force-compat` (build, validate and deploy).

`--json` is accepted everywhere but only some commands have anything
structured to say.  The ones worth parsing: `list`, `host capacity`,
`build status`, `target show/validate/fetch/delete`, `create`,
`deploy-lustre`, `llmount`, `llumount`, `doctor`, `vm crash-collect`,
`suite status`, `suite queue --status`, and `cluster
status/list/exec/llmount/llumount/failover/failback/snapshot/restore`.
The other `cluster` actions stream human progress under `--json` too, and
`cluster ssh` execs an interactive session, so don't parse those.

## Where the detail lives

This skill covers using ltvm. For target configuration, package lists,
adding a new target OS, variants, artifact layout, the release manifest
schema and the export formats, read `CLAUDE.md` in the lustre-test-vms-v2
checkout and the operator notes under `docs/`.
