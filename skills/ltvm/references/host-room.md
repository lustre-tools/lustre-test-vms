# Room on the host: sizes, refusals and waiting

Size a VM or cluster from `ltvm host capacity --json`. Give it the size
you want (`--mem MIB --vcpus N`): `admit_now` says how many more of
those there is room for now, `single` for VMs you create and `node` for
cluster nodes. For mixed sizes, keep the sum of their `--mem` within
`memory.free_to_admit_mb`. Nothing starts while `memory.pressure` is not
null. Do not size from `mem_available_mb` in `ltvm list --json`: under
the default `pooled` packing it is a cap on the total `--mem`, by default
four times the RAM left after the reserve. `host capacity` reports an
error unless packing is pooled. Under `[memory] packing = reserved`
use `mem_free_mb` in `ltvm list --json`: the host's RAM less a reserve
(in a container, its cgroup's memory.max less the reserve), less the
`--mem` of the running guests.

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

A VM is also refused, or waits, while the filesystem for its disks would
keep less than `--disk-floor` (default 15G) free once it has grown;
artifacts.md says how to free some. To shrink idle VMs of yours rather
than destroy them: `ltvm stop`, then `ltvm vm set <name> --vcpus 2 --mem
4096`.

## "SSH not ready after ..."

Create and start wait up to 120 seconds (cluster create, 400 per node)
for a guest to answer ssh, longer (up to 600) while its console shows it
still booting, and stop sooner if its QEMU exits. A host busy enough to
run out of that ("SSH not ready after ...") wants
`LTVM_SSH_TIMEOUT=<seconds>` exported, not a retry. That error ends with
the last thing ssh said: read it before blaming a slow boot. An ssh that
fails on the host itself, such as a config file with bad owner or
permissions, stops the wait at once with "fails on this host, not in the
guest"; `ltvm doctor` checks the ssh client config.

## What admission counts

`/etc/ltvm.conf`'s `[memory]` section chooses the rule. It is the
admin's, for the whole host: do not change it to get past a refusal,
wait. Tell the user what a refusal suggests rather than act on it.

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
packing = measured`: VMs are then admitted by the memory the running
guests hold (their PSS against MemAvailable) rather than by their
`--mem`, with a hard cap on the total, and nothing starts while the host
is under memory pressure. It also caps running vCPUs at the host's CPU
count and waits out CPU pressure, so `--wait` may be waiting on CPU, not
memory. It needs KSM on and falls back to the reserved count without it.
`ltvm list` shows it next to the budget.

A host running KSM holds far less than its guests' `--mem`, since guests
booted from one image share most of their pages, so an admin may have
set `[memory] overcommit = N` in `/etc/ltvm.conf`. Under `reserved`
packing the running guests may then commit N times the budget, though
one VM must still fit the budget on its own, and a refusal prints the
ratio in force; pooled packing uses N as described above. It is off by
default. `[memory] reserve` there (MiB, `NG` or `N%`) sets how much RAM
the budget leaves the host, 25% (1 to 8 GiB, at most 4 GiB under pooled)
unless set. Under `reserved` with overcommit unset, a refusal says
whether KSM is on and what an admin could set; the `margin:` line of a
pooled refusal says whether KSM is merging. `ltvm install` and `ltvm
doctor --fix` turn KSM on.
