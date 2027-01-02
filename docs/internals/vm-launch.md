# Starting QEMU: turns, holds, CPU placement, guest clocks

Read this before changing how VMs are started or wait to start
(`launch_together` and `launch_qemu` in `vm_launch.py`, the launch lock
in `launch_hold.py`, `host_wait.py`, `launch_waits.py`,
`bridge_addresses.py`), where they run (`vcpu_pin.py`, `l3_bind.py`), the
QEMU command line (`qemu_run.py`) or QEMU's cgroup (`qemu_scope.py`).
Whether there is room is in [memory-admission.md](memory-admission.md).
The order of QEMU's devices decides the guest's PCI addresses, and
`tests/goldens/` pins it ([testing.md](testing.md)).

## Waiting in line

VM starts (memory, CPUs), new VMs' disk space and build slots each count
their own room; the wait is one piece of code,
[ltvm_pkg/host_wait.py](../../ltvm_pkg/host_wait.py).  A command that
finds no room joins the line for that kind of room (`vm`, `whpx`,
`disk`, `build`), an `l-<line>-*.json` in the queue registry that it
holds an flock on, with what it wants, and looks again every few
seconds.  The longest waiting is first (`Wait.first`; for disk space, on
each filesystem), and a later waiting command goes ahead of it only when
there is room for both: `admission._line_shortfall`,
`whpx_launch._shortfall(first_mb=)`, `disk_reserve.in_line` and
`build_budget.plan(first=)` decide that, each by its own count.  Before
this, freed room went to whichever command looked first, and a big start
waited while small ones passed it for hours.  Nothing is held for a VM
start or a disk that wants more than `HELD_SHARE` (a quarter) of the
host's memory (or 8 GiB) or of the filesystem, nor for a place not
renewed for `STALE_SECONDS` (a command stopped with Ctrl-Z).  A command
without `--wait` neither joins nor is held.  A suite queue's guests are
in no line: they wait by share
([queue-host-sharing.md](queue-host-sharing.md)).  A new kind of room
should use `Wait` too.

## A cluster gets its room whole

A cluster's nodes are started one by one, by an `ltvm create` each, so
`cluster create`, `cluster start` and a snapshot's restore wrap them in
`admission.room_for`: it waits until the host has room for every node
that is down, then reserves it (`launch_hold.reserve`, an `r-*.json` in
the registry) until the block ends.  `_running_vms` counts a reserved VM
that does not run yet, and its own start, if no bigger than reserved,
skips the room checks.  An ltvm older than this counts no reservation.
Two waiting clusters that each held some nodes used to wait on each
other for the rest.  Nodes on other hosts (`--node-host`) and whpx nodes
are checked one by one as before.

## Starts overlap

`launch_together` takes `_launch_lock` only to check for room, take a
hold on its VMs
([ltvm_pkg/launch_hold.py](../../ltvm_pkg/launch_hold.py)) and record
what no other start may choose (pinned cores, L3 group, a fork's SSH
port). QEMU starts outside it.  A hold is a flock on
`sockets/.<name>.launch.lock` that the starting process keeps until the
pid is recorded, so a failed or killed start and a host reboot release
it.  Whatever counts running VMs must count held ones: use
`_running_vms`, which gives them pid 0, or ask `launch_hold.held` before
loading the `.info`.  The lock is two files.  `.admit.lock` is exclusive
for the check.  `.launch.lock` is shared by every start until its pids
are recorded, because an older ltvm starts QEMU with that one held
exclusively and knows no holds: it waits until no newer start is under
way, and newer ones wait for it.

What sleeps or is slow is done before the lock: the CPU samples, the
forks' PSS and the search of /proc for QEMUs (`mem_pool.qemu_pids`).  A
bridge address is probed before the host-wide address lock is taken
(`bridge_addresses.probe`), and again under it when the probe is over 30
s old or another create took the address.  Remaking an ended fork
network has a lock of its own (`fork_net.rejoin`), and a whpx start
holds the launch lock throughout.

## vCPU pinning

`--pin` (`create`, `cluster create`; `vm set --pin on|off|default` on a
stopped VM) is `PIN` in the `.info` (1, 0, or empty for the host's
`[host] pin = on|off` in /etc/ltvm.conf, off unless set). At each start
[ltvm_pkg/vcpu_pin.py](../../ltvm_pkg/vcpu_pin.py) gives every vCPU
thread a physical core of its own and QEMU's other threads those cores'
SMT siblings: thread ids from QMP `query-cpus-fast`, the rest from
`/proc/<pid>/task`, set with `sched_setaffinity` (`sudo taskset -p` for
a root QEMU).

QEMU starts under `taskset` on the chosen CPUs, so guest memory faults
in on their node.  Cores are allocated and recorded inside
`_launch_lock`: `PIN_CPUS` in the `.info` of a VM that runs or is being
started holds its cores, `kill_qemu` clears it, and a VM whose QEMU is
gone (crash, host reboot) holds nothing whatever it says.  Among cores
no other pinned VM holds, it takes the least busy over half a second of
`/proc/stat`, on the one NUMA node whose best cores are least busy
(`--host-node`'s, if set), across nodes only when no node has enough,
and with too few free starts the VM unpinned with a warning.

Unpinned VMs and other processes are not kept off pinned cores.  macOS
and WSL2: nothing, with a note when the VM asked by name.  `ltvm list`
shows `pinned=<cpus>`.  On Sookie, with the performance governor and a
pinned and an unpinned guest side by side, the sanity subset of
[docs/VM_EXIT_OVERHEAD.md](../VM_EXIT_OVERHEAD.md) took 153 s pinned
against 178 s on 4-vCPU guests (251 host CPU-s against 300), and 185 s
against 183 s on 2-vCPU ones: pin VMs of 4 vCPUs or more.

## L3 binding

Every VM's QEMU runs on the CPUs of one L3 cache group (an EPYC CCX), by
default on a bare-metal Linux host with more than one
([ltvm_pkg/l3_bind.py](../../ltvm_pkg/l3_bind.py)).  `--l3-bind` /
`--no-l3-bind` (`create`, `cluster create`; `vm set --l3-bind
on|off|default` on a stopped VM) is `L3_BIND` in the `.info` (1, 0, or
empty for the host's `[host] l3_bind = on|off` in /etc/ltvm.conf, on
unless set).

The groups come from
`/sys/devices/system/cpu/cpu*/cache/index3/shared_cpu_list`, less CPUs
outside ltvm's own affinity.  Inside `_launch_lock` each start takes a
group on a NUMA node that has memory (a node whose `MemTotal` is 0, its
DIMMs missing or failed, is taken only when no other group fits, since
every guest access from it is remote), then the group with the fewest
vCPUs of ltvm VMs bound to it, running or being started (`L3_CPUS` in
their `.info`, which `kill_qemu` clears; a pinned VM counts against each
group its `PIN_CPUS` touch), then one whose NUMA node has the guest's
memory free (`MemFree` in the node's sysfs `meminfo`), then the least
busy over 0.2 s of `/proc/stat`, within `--host-node`'s node if set.
QEMU starts under `taskset -c <group>` (with `--host-node` and a QEMU
without libnuma, `numactl --physcpubind --membind`), so every thread,
vCPUs included, inherits it from the start and guest memory faults in on
the group's node while that node has free memory (it is not bound there:
a full node spills to another, as for any process, which is why the
choice looks at free memory); nothing is moved afterwards.

Not bound: a `--pin` VM (pinning is finer and wins), a VM with more
vCPUs than a group has CPUs, and any VM on macOS, on a host that is
itself a VM (`l3_bind.host_is_vm`, the `hypervisor` cpuinfo flag: WSL2,
cloud, nested) or on a host with one group; a note says so only when the
VM asked by name.  `ltvm list` shows `l3=<cpus>` (`l3_cpus` in
`--json`), and the start prints the group.  A snapshot restore starts
QEMU through the same path, so the VM is bound again (`L3_BIND` and
`L3_CPUS` are not part of the config a restore compares).

On Sookie (16 groups of 4 cores, 8 threads), with about two 4-vCPU VMs
per group running whole suites, bound VMs took 9% less QEMU host CPU and
5% less wall time than unbound ones, and 16% less CPU bound and tickless
([docs/VM_EXIT_OVERHEAD.md](../VM_EXIT_OVERHEAD.md), which also has the
sanity 101h repeat that cleared binding as a default: a rare flake after
101g's remount, bound or not).

## Guest tick

Guests boot tickless, the kernel's default.  In November a periodic tick
(`nohz=off`) made a fixed sanity subset on Sookie 22% faster, because
tickless idle reprograms the TSC deadline timer (a trapped MSR write) on
every idle entry and exit.  But whole suites (sanity 0a..103a,
recovery-small, sanity-quota, sanity-lnet) ran as fast tickless and took
8% less host CPU, and a periodic idle 4-vCPU guest takes 0.15 of a host
CPU instead of 0.01
([docs/VM_EXIT_OVERHEAD.md](../VM_EXIT_OVERHEAD.md)). `[host] tick =
periodic` in /etc/ltvm.conf gives x86_64 KVM guests `nohz=off`
(`qemu_run.periodic_tick`); `--kernel-args nohz=off` does it for one VM
(the last `nohz=` wins).  Elsewhere `ltvm create` writes `nohz=on`, and
`ibt=off` on x86_64, into a single VM's kernel arguments, which change no
tick but let `ltvm vm timewarp` turn the VM on later
(`timewarp.default_boot_args`; [docs/TIMEWARP.md](../TIMEWARP.md)).

Every guest boots with `kfence.deferrable=1` (`qemu_run.KFENCE_ARGS`).
KFENCE, the kernel's sampling check for bad memory accesses, otherwise wakes
an idle CPU 10 times a second, and a command with `--timewarp` has to stop at
each of those timers.  It still samples while the guest runs something.
`--kernel-args kfence.deferrable=0` puts the timer back for one VM.

## Guest clock

An x86_64 KVM guest boots with `clocksource=tsc tsc=reliable` when the
host's own clock is the TSC (`qemu_run.tsc_clock`).  QEMU's `-cpu host`
leaves out the invariant TSC flag, so the guest otherwise chooses
kvm-clock, and each time read costs 3 to 13 ns more in the kernel; with
Lustre's full debug logging, which stamps every message, that was 11 to
21% of a message on Sookie
([docs/VM_EXIT_OVERHEAD.md](../VM_EXIT_OVERHEAD.md)).  `[host] clock =
kvm-clock` in /etc/ltvm.conf keeps the guest's own choice, `tsc` skips
the look at the host, and `--kernel-args clocksource=kvm-clock` does it
for one VM.  `--timewarp` needs kvm-clock and switches the guest to it.
