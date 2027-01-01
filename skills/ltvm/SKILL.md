---
name: ltvm
description: This skill should be used to get a Lustre test VM and put a build on it with ltvm - "create a test VM", "spin up a Lustre VM", "deploy my tree to a VM", "build Lustre for the VM", "mount Lustre and run sanity", "make a two-node cluster", "my VM is hung", "collect the crash from that VM", "the VM kernel does not match my build", "reproduce this intermittent failure", "run 56x until it fails", "how often does this subtest fail", "run the review suites on my patch", "which commit broke this test". Covers VM and cluster lifecycle, deploying a Lustre tree, running suites, chasing flaky subtests and bisecting, artifacts, and the root rules.
version: 0.1.0
---

# ltvm: Lustre test VMs

`ltvm` builds and runs QEMU microVMs for Lustre development. Each target
OS has a build container, kernel, VM image and Lustre staging, rebuilt
only when their inputs change.

Creating, destroying, building and mounting are ordinary operations in
this test environment: do them rather than asking whether to.

## Before you start: which file to read

This file covers the ordinary session. For a task in this table, read its
file first (in this skill's directory). `ltvm <command> --help` lists
every option.

| Your task | Read first |
|---|---|
| Set up a host, macOS or Windows; `ltvm doctor` complains; sudo asks for a password; an update or telemetry notice | `references/host-setup.md` |
| Get or build a kernel or image; something is stale; a VM's kernel does not match your build; publish a build; the disk is filling up | `references/artifacts.md` |
| Choose sizes for many or big VMs; a `create` or `start` was refused, or waits, for memory, CPU or disk; "SSH not ready" | `references/host-room.md` |
| Give a VM NVMe drives, a real host disk, NUMA nodes, a NIC speed, `--timewarp`, kernel arguments; make timing runs | `references/vm-options.md` |
| Run a reproducer, not the test suite, against a build; edit and reload over and over | `references/quick-mount.md` |
| ZFS; configure flags; a build that fails; a refused target; more OSTs than disks; compile-check several targets | `references/build-deploy.md` |
| A cluster with mixed OSes, kernels or Lustre versions (interop), SLES or 16K-page clients, SSK or Kerberos, the images' own Lustre; wait until a cluster has recovered | `references/clusters.md` |
| LNet on o2ib/RDMA, a fast path between VMs, breaking a link under Lustre, IPv6 NIDs | `references/networks.md` |
| A server with a failover partner: make the pair, move targets, cut its power, `FAILURE_MODE=HARD` | `references/failover.md` |
| Save a mounted VM or cluster and restore it in seconds | `references/memory-snapshots.md` |
| VMs on another host; one cluster over several hosts; InfiniBand or the hosts' own Ethernet | `references/multi-host.md` |
| Random order, short timeouts, real NIDs, debug logs, where a run's time goes | `references/suite-run.md` |
| Run a test by hand inside the VM, or on fewer targets than it has | `references/suite-by-hand.md` |
| Run several suites, or split one; test a patch as Autotest's review does; control a running queue, read its failures | `references/suite-queue.md` |
| Choose what machines a queue's suites run on: more MDTs, a cluster, IPv6, o2ib, SELinux, two Lustre versions | `references/queue-shapes.md` |
| Run one subtest many times: reproduce an intermittent failure, or measure how often it fails | `references/flaky.md` |
| Find the commit that broke a test (a flaky one too), or the earlier subtests a failure needs | `references/bisect.md` |
| A guest crashed or hangs; collect or trigger a vmcore | `references/crashes.md` |
| Lustre on Google Cloud; install Lustre on the machine ltvm itself runs on | `references/cloud.md` |

## One VM: create, deploy, test, destroy

```bash
ltvm list                         # VMs here, whose they are, who uses them
ltvm create bl1-single rocky9 --require-new --mdt-disks 2 --ost-disks 3 \
    --vcpus 4 --mem 4096 --wait 1800
ltvm deploy-lustre bl1-single --lustre-tree <tree> --mount
ssh bl1-single 'lctl dl'
ltvm suite run bl1-single sanity --only '39r 42a' --wait
ltvm destroy bl1-single
```

On a host with no artifacts for the target yet, `ltvm target fetch
rocky9` first; a fetched image has Lustre in it, so without a tree of
your own `ltvm llmount` alone mounts it.

`create` is idempotent: it starts a stopped VM and no-ops on a running
one. So success does not mean the VM is new: an existing one keeps its
disks, its Lustre and its size whatever you asked for (a different size
only gets a warning), and it may be another session's. With `--require-new` a
taken name fails with `bl1-single already exists` and that VM is not
touched; pick another name rather than destroying it. `cluster create`
never reuses a VM, so it needs no such flag.

A host without room refuses the VM; with `--wait SECONDS`, `create`,
`start`, `cluster create` and `cluster start` wait in line for room
instead. Use that, not a retry loop.

`deploy-lustre` is idempotent too: it unmounts and unloads first, builds
the tree in the target's build container if the staging is stale, pushes
it over ssh, and mounts with `--mount`. An edited test script needs no
rebuild: `--userspace-only` copies scripts and tools, and Lustre keeps
running. **The tree flag is never positional**: `--lustre-tree
<path>` or `--build <path>`.

**`--quick-mount` in place of `--mount` is a different setup, in half
the time**: no `llmount.sh`, and Lustre's default settings. Use it to
edit and run a reproducer over and over, and `--mount` to run `sanity.sh`
or `auster` by hand. First read `references/quick-mount.md`.

`--disk-size` (MDT/OST disks) and `--root-size` (the OS disk, default 8G)
are fixed at create time. vCPUs and memory are not: `ltvm stop`, then
`ltvm vm set <name> --vcpus 2 --mem 4096`, then `ltvm start`.

`stop` (and `cluster stop`) flushes each guest's root filesystem first;
`--force` skips that for a guest that no longer answers.

**`create --timewarp`** makes a VM whose idle time `suite run --timewarp`
can skip, for suites that mostly wait, such as recovery-small.

VMs are disposable: a new one takes 15 to 20 seconds, usually less than
unpicking a broken mount. `ltvm llumount <vm>` is for a VM whose logs or
dumps still matter; `ltvm llmount <vm>` mounts, reformatted.

## A cluster

```bash
ltvm cluster create bl2 rocky9 mgs+mds:bl2-mds:2 oss:bl2-oss:4 \
    client:bl2-c1 client:bl2-c2          # roles:name:disks
ltvm cluster deploy bl2 --build <tree> --mount
ltvm cluster exec bl2 oss 'lctl dl'      # every node with the role
ltvm cluster exec bl2 bl2-c1 'lfs df'    # one node by name
ltvm cluster status bl2                  # nodes, targets, recovery
ltvm suite run bl2 sanity --wait         # runs from the first client
ltvm cluster llumount bl2                # llmount to mount it again
ltvm cluster stop bl2                    # start to bring it back
ltvm cluster destroy bl2                 # not node by node
```

One server for all targets: `mgs+mds+oss:bl2-srv:2:4` (2 MDTs, 4 OSTs).

## Running tests

`ltvm suite run` starts a suite the way CI does (unmounted, detached,
under auster), for a VM or a cluster:

```bash
id=$(ltvm suite run bl1-single sanity)        # returns at once
ltvm suite run bl1-single sanity --start-at 56 --stop-at 130 --wait
ltvm suite status bl1-single $id              # running / done rc=N / died
ltvm suite collect bl1-single $id             # logs and a summary
```

Logs land in `./ltvm-suite/<target>/<run-id>/` under the current
directory; use `--results-dir DIR` when that is a git tree. One suite at
a time per VM or cluster. A suite that passes ends unmounted.

`--wait` exits 1 on any failure, and 5 when nothing failed but a subtest
named in `--only` was skipped or never ran. A skip is not a pass: read
`requested: N of M passed` in the summary (`--require ran` allows skips).
It exits 6 when a subtest hangs, 1 when a cluster node crashes and 4 when
one stops answering, with the evidence saved and the run left as it is.

**For more than one suite, or one split across VMs, use `ltvm suite
queue`**, not a VM per suite by hand. It makes, reuses and destroys its
own VMs, and survives its runner:

```bash
ltvm suite queue sanity sanity-pfl --lustre-tree <tree> \
    --max-vms 6 --prefix bl3q --dry-run       # the plan and its cost
ltvm suite queue --review --subtests-key split --changed-since HEAD~1 \
    --lustre-tree <tree> --prefix bl3q        # a patch, as review tests it
ltvm suite queue --status [DIR] --json        # progress, finish estimate
ltvm suite queue --stop DIR                   # then --resume DIR
```

**For a subtest that fails now and then, use `ltvm suite flake`**, and
for a regression `ltvm bisect commits`, not a loop by hand.

## A crash or a hang

A guest that panics is dumped from the host and rebooted within seconds,
so a VM that dropped your ssh and answers again may have crashed.

```bash
ltvm vm console-log bl1-single           # what the guest last said
ltvm vm crash-collect bl1-single --mod-dir <tree>  # to ~/ltvm-crashes
ltvm vm nmi bl1-single                   # hung: force a panic and a dump
```

Collect before you destroy: the dumps go with the VM. `--mod-dir` is the
build that crashed, not rebuilt since.

## Talking to a VM

Every VM gets an entry in your `~/.ssh/config`, so plain `ssh` and
`scp` work by name:

```bash
scp bl1-single:/tmp/out.txt .
ssh -o ConnectTimeout=10 -o ServerAliveInterval=5 \
    -o ServerAliveCountMax=3 bl1-single uptime   # when it may be hung
```

Those options give up on a silent VM in 15 seconds. Bound a long command
with your runner's timeout, or `timeout` (macOS: `gtimeout`). A VM that
stops answering needs `ltvm vm console-log`, not a longer wait.

## Root

On a host set up for it (`ltvm doctor` says), nothing needs root but
`install` and `update`: members of the `ltvm` group create, start, stop
and destroy VMs and clusters as themselves. Otherwise the single-VM
commands ask for sudo once, and `cluster create` and `cluster destroy`
need `sudo` in front. Building, deploying, mounting and running tests
never need it.

You cannot answer a sudo password prompt. When a command fails for want
of one, ask the human to run it in their own terminal. Do not work around
it, and never edit sudoers.

## Names

Name VMs `<hh><N>-<role>`: the first two consonants of the host's short
name (`hostname -s`; `buildhost` is `bl`, `testnode` is `ts`), a number
no VM on that host uses, and what it is for: `bl1-single`, `ts2-mds`,
`ts5-ec-dom`. The tag says in any report which machine a VM is on, and
keeps two hosts from handing out the same name. Never a bare `testvm`.
Older VMs, and the reference files' examples, are named `co<N>-...`.

## Sharing VMs with other sessions

Other sessions on the host see the same VMs, and one deploying over
another's test run wrecks both. Claim a VM before using it:

```bash
ltvm claim bl1-single --tree ~/src/lustre-release   # or: ltvm claim (list)
ltvm release bl1-single                              # when done with it
```

`deploy-lustre` claims an unclaimed VM for you. Every ltvm command that
changes a VM or runs something in it (`deploy-lustre`, `llmount`,
`start`/`stop`/`destroy`, `suite run`, `vm
exec/snapshot/restore/nmi/power/link/crash-collect/set/reimage` and the
cluster commands) refuses one another live session has claimed, and
`ltvm list` shows `claimed=<owner>`. When refused, use another VM or ask
the user; do not `ltvm release --force` someone else's claim on your own.
Plain `ssh` and `cluster ssh` are not gated: claim before ssh-only work too.

A Claude Code session is recognised by itself (`claude:<session-id>`), and
its claims end when it exits. Another agent exports `LTVM_OWNER_ID` and
`LTVM_OWNER_PID` (the agent's own long-lived process: each command it runs
is a fresh shell), or passes `--owner`/`--pid`; `--ttl 4h` ends a claim
after a while regardless. A human's claims (`user:<name>`) last until
released, and a hand deploy never claims.

An agent controller exports `LTVM_OWNER_ID=<durable-session-id>` before it
creates VMs, to own them. `ltvm list --json` gives every owner.

Destroy the VMs a task made when it is done: a stopped VM keeps its
disks, a few GB each.

## Mistakes agents make

- **Building with the host's `make` or `fullbuild` for a VM.** The host
  kernel is not the VM kernel. `ltvm build lustre <target> --lustre-tree
  <tree>` builds in the target's container, and `deploy-lustre` runs it.
- **Restoring the source before deploying the variant.** A deploy ships
  the tree as it is then, rebuilding if it changed: deploy the debug
  prints or the reverted fix first, then restore.
- **Losing configure flags.** Pass the `--configure` given to `build
  lustre` to `deploy-lustre` or `cluster deploy` as well.
- **Running a suite by hand on a mounted Lustre.** It then uses the raw
  disks, and tests that read them (sanity 39r) fail every time. `suite
  run` starts unmounted.
- **Remounting a target by hand from `/dev/vdb`.** After `--mount` or a
  suite it is on a dm-flakey device: `mount -t lustre_tgt
  /dev/mapper/ost1_flakey /mnt/lustre-ost1` (`/dev/mapper/<facet>_flakey`).
- **A single VM with 1 MDT for a suite.** That is `create`'s default, and
  every DNE subtest skips on it: `--mdt-disks 2`.
- **sanity-krb5 or SSK on one VM.** Its connections are all `0@lo`, which
  never gets a security flavor. Use a cluster.
- **`ltvm vm console-log -f`.** It streams until Ctrl-C and hangs you.
  Take another `console-log` instead.
- **`pkill -f` on a queue's runner.** The pattern matches your own ssh
  command line too. `ltvm suite queue --stop DIR`.
- **Stopping other sessions' VMs, or changing `[memory]` in
  `/etc/ltvm.conf`, to get past a refusal.** Those are the owner's and
  the admin's. Use `--wait`.
- **`ltvm update` in the middle of a task.** It replaces files under
  running commands. Tell the user of the notice, finish, then update.

## JSON and shared options

`--json` is accepted everywhere; these have something structured to say:
`list`, `host capacity`, `build status/check`, `target
show/validate/fetch/delete`, `create`, `deploy-lustre`, `llmount`,
`llumount`, `doctor`, `claim`, `vm crash-collect`, `suite
run --wait/status/collect`, `suite queue --dry-run/--status`, `suite
flake --status`, `bisect status`, and `cluster
status/list/deploy/exec/llmount/llumount/failover/failback/snapshot/restore`.
Don't parse the other `cluster` actions, which stream progress, or
`cluster ssh`, which is interactive.

The VM commands also answer under `vm`: `ltvm vm create` is `ltvm
create`. `--arch <arch>` overrides the target's architecture for `build`,
`target`, `clean`, `create`, `cluster create` and `doctor --shmrdma`; the
rest refuse it.

## Not covered here

This skill's directory is a link into the ltvm checkout (`readlink -f` it,
then `../..`). `docs/` there has operator notes, among them WHPX.md
(`--backend whpx`, faster VMs on Windows), PORTABLE_SETUPS.md (`ltvm
export`/`import`) and SOFTROCE_SETUP.md. How ltvm works is in
`docs/internals/`, indexed by `CLAUDE.md`: targets, package lists, a new
OS, variants (`targets-and-images.md`), artifact layout (`artifacts.md`),
the release schema (`release-format.md`), export formats
(`export-and-local-install.md`).
Upgrade and downgrade chains: `ltvm suite upgrade --help`.
