# Timewarp: skip the idle time of a VM

A command in a VM often waits for a timer: a `sleep`, a recovery window,
a retry in a mount. With timewarp the guest's clock jumps to the end of
such a wait as soon as nothing in the guest has work to do. Mounts,
unmounts, single commands and whole suites that mostly wait then finish
sooner. A command that keeps the guest busy gains nothing, and can take a
little longer.

It is off unless you turn it on, for a VM or for one command:

```bash
ltvm create co1-clock rocky9 --timewarp --mdt-disks 1 --ost-disks 3
ltvm deploy-lustre co1-clock --lustre-tree ~/lustre-release --mount
ltvm vm exec co1-clock 'sleep 60; lctl dl'      # about 2 seconds
ltvm suite run co1-clock recovery-small --wait

ltvm vm timewarp co1-clock off                  # ordinary time again
ltvm vm timewarp co1-clock                      # shows which it is
ltvm llmount co1-clock --timewarp               # for this command only
```

* `ltvm create --timewarp` makes a VM that has it on. `deploy-lustre
  --mount`, `llmount`, `llumount`, `vm exec` and `suite run` then skip
  its idle time without an option.
* `ltvm vm timewarp NAME on` and `off` change that at any time, for the
  commands that start later. Without either word it shows the setting, and
  `--json` adds whether the VM can have it and, if not, why. `ltvm vm list`
  says `timewarp` for a VM that has it on.
* `--timewarp` and `--no-timewarp` on one of those commands decide for
  that command.
* `suite queue`, `suite flake` and `bisect` make VMs of their own.
  They need `--timewarp`, whatever a VM is set to.

A VM that `ltvm create` makes without either option can be turned on
later; see [What the guest boots with](#what-the-guest-boots-with).

## What to know before using it

* **One VM only.** It is for a VM that holds the client and the servers.
  Never use it on nodes that talk to each other. Each node's idle time is
  skipped by itself, so their clocks drift apart, and Lustre sees timeouts
  and evictions. ltvm refuses a cluster, a cluster's node and a VM that
  shares its disks. It warns when Lustre in the VM is connected to a
  machine that no cluster record names, and says which.
* **The guest's date runs ahead** by what was skipped. Lustre compares its
  deadlines with the date, so it stays ahead, and the guest's time services
  stay stopped, until Lustre is unloaded. The next `llumount`, mount,
  deploy or suite run puts it right and says so. Files written
  meanwhile keep timestamps that are then in the future.
* **Times taken in the guest are not real.** Do not use it for dd, fio,
  mdtest or any other performance number. A command that skipped time
  because of the VM's setting says so on stderr, with the seconds skipped.
* **An open ssh session stops the speedup**, as does any other connection
  that leaves the VM. ltvm runs its command without one. Close your own.
* **A command has no standard input.** With the VM's setting, `vm exec`
  runs on ordinary time, and says so, when something is waiting to be read
  or a pipe is open. With `--timewarp` that is an error. `</dev/null`
  says that there is nothing to read.

Where the VM's setting cannot be followed, a command runs on ordinary
time and prints one note that says why: the VM joined a cluster, a suite
is running on it, or the module cannot be built. Only an explicit
`--timewarp` is an error there. `suite run` turns the clock on for a moment
first, to find out.

## What it gains

Seconds for the whole command, with and without the option, on one Rocky 9
VM with 2 vCPUs, an MDT and two OSTs. Medians of 6 runs (24 of `true`), on a
host that was doing other work too:

| Command | Ordinary | Timewarp |
|---|---|---|
| `vm exec 'sleep 60'` | 60.6 | 1.2 |
| `deploy-lustre --mount` | 21.1 | 11.1 |
| `llmount` of a mounted VM | 23.7 | 11.9 |
| `llmount --quick-mount` of a mounted VM | 14.3 | 8.0 |
| `deploy-lustre --quick-mount` | 8.9 | 7.1 |
| `llumount` | 4.5 | 2.8 |
| `vm exec true` | 0.65 | 0.7 |

A command that ends within 0.2 s runs on ordinary time, and timewarp adds
about 0.05 s to it. For a longer one the clock comes on and goes off again,
which costs about 0.3 s, so one that waits for less than that loses.
`deploy-lustre --quick-mount` and `llumount` wait for 2 or 3 seconds only,
and a single run of either can come out slower on a busy host. Nothing is
gained where the guest works instead of waiting: a test that writes data, a
loop over many files, the copy of a deploy. Whole suites gain most where
they wait for recovery: recovery-small ran about 5 times faster,
replay-single and sanityn about 3.5 times.

## What the guest boots with

Long jumps need two kernel arguments, and a VM gets them when it is
created. `ltvm create` adds them to every single VM whose target, host and
accelerator allow it:

* `nohz=on` lets Linux stop the periodic tick in idle. Guests do that by
  default, so it changes nothing for a VM that never uses timewarp.
* `ibt=off`, on x86_64, turns kernel indirect branch tracking off, a
  protection against invalid indirect calls. The module calls internal
  kernel functions by their address, and some of them lack the instruction
  that such a call has to land on. It takes something away only where the
  guest's kernel is built with it (Rocky 8 and 9 are not; Rocky 10, Debian,
  Ubuntu and mainline are) and the host gives it to guests, which KVM can
  do from Linux 6.18 on, on a CPU that has it. Use `--no-timewarp` for a VM
  that is to test it.

These VMs do not get them, and cannot be turned on later:

* one created with `--no-timewarp`;
* one whose own `--kernel-args` say otherwise (`nohz=off`, another `ibt=`,
  a nonzero `ntp_tick_adj`);
* one on a host with `[host] tick = periodic` in `/etc/ltvm.conf`, unless
  it was created with `--timewarp`, which wins over that setting;
* a cluster's node, a VM that shares its disks or has `--ost-pi`, and a VM
  under emulation (TCG);
* one that an older ltvm created without `--timewarp`.

Create such a VM again to have it. `suite run --timewarp` works on it all
the same, with a note: each jump then ends at the next tick, which on the
published kernels can mean a thousand jumps for a guest second.

The targets are x86_64 Rocky 8, 9 and 10, Debian 13, mainline and Ubuntu
26.04 server guests under Linux KVM or WHPX, and aarch64 Rocky 9 and 10
guests on arm64 Linux or an Apple silicon Mac
([arm64 hosts](#arm64-hosts)). Under WHPX, mainline and Ubuntu 26.04
server need a kernel built with the Hyper-V drivers that `targets.yaml`
now enables. The guest needs Python 3.9 or newer, as `python3` or
`python3.11`; the Rocky 8 image has the latter. The measurements below
are from Rocky 9 and 10.

The setting is the line `TIMEWARP=1` in the VM's record, which an older
ltvm ignores and keeps. Forks of a VM start with it off. A snapshot does
not hold it, so a restore leaves the VM's setting as it is. `setup export`
leaves it out too. An imported VM is off, and is made as `ltvm create`
makes one.

## How a command runs

An open connection would hold the clock, so the command does not run in
ltvm's ssh. One ssh sends the module and the command and starts it
detached. The command runs on ordinary time at first. If it ends within
0.2 s, that ssh returns its output, and the clock was never on. Otherwise
ltvm closes the ssh, the guest turns the clock on beside the command, and
ltvm waits. The guest writes a line to its serial console when the command
has ended; the console's log is a file on the host, so reading it needs no
connection. A second ssh fetches the rest of the output, the return code and
the counters. ltvm also looks over ssh after 1 and 3 seconds and then every
3 to show new output, and less often when nobody is watching it. For a VM
on another host, whose log is not here, those looks are all it has.

* The first command after a boot starts with the clock on already, so that
  an explicit `--timewarp` fails before the command runs in a guest that
  cannot have it. So does one that follows an unmount of Lustre, as the
  guest's date has to be put right first. If the clock cannot be turned on
  beside a later command, that one goes on on ordinary time and a line in
  its error output says why.
* `--timeout` is in real seconds. When it is over, or at Ctrl-C, the
  command is stopped in the guest before ltvm returns. If ltvm itself is
  killed, the guest ends the command 60 seconds after its time limit.
* A guest that panics or powers off ends the command with status 255, as
  for an ordinary `vm exec`.
* Output goes through a file in `/root/ltvm-timewarp` in the guest, so a
  command that prints gigabytes needs that much room on the root disk. The
  next command removes it.
* A suite does not start while such a command runs, nor the command while
  a suite runs. Ordinary `vm exec` commands may run beside it, and their
  ssh holds the clock meanwhile.

`deploy-lustre` skips time in its mount only. The unmount before the copy
happens while the deploy has its connection open, and gains under a second
without it, so `deploy-lustre --timewarp` needs `--mount` or
`--quick-mount`.

## Queues

`ltvm suite queue --timewarp` applies to the jobs on single VMs that can
have it. Each such job starts a new clock, even if it reuses the previous
job's mount. Clusters and unsupported single VMs run in ordinary time.
The queue chooses the clock from the job's shape and effective target
and saves the decision for resume. The dry run labels each job with its
clock mode. The JSON plan lists eligible shapes in
`config.timewarp_shapes`. Eligible jobs also start from forked
templates, as described under [Forked workers](#forked-workers).

```bash
ltvm suite queue --review --subtests-key split --timewarp --dry-run \
        --lustre-tree ~/lustre-release
```

## arm64 hosts

The commands are the same on an arm64 Linux host and on an Apple
silicon Mac. The guest is an aarch64 Rocky 9 or Rocky 10 VM, under KVM
or HVF, single VMs only. These parts differ from x86_64:

* The base clock is `arch_sys_counter` and the timer is the architected
  one, `arch_sys_timer`. There is no kvm-clock to switch to.
* Software cannot raise the architected timer's interrupt. A jump sends
  the kernel's timer broadcast IPI (`tick_broadcast`) to every CPU
  instead, which runs the same timer handler. The module does not load
  on a kernel without that function.
* `ibt=off` is an x86 option, so create sets only `nohz=on`.
* The module has no host halt polling to turn off from the guest.
* An IPI sets a CPU's pending work flag when it is sent, and again on
  entry if the CPU was halted. The flag clears before the interrupt that
  ended the idle is handled, so the checks of the work queues matter
  more. Stale CPUs are woken with the timer broadcast IPI too.

On a Mac the module is built in the podman machine, which ltvm starts
for the build and stops once no ltvm has used it for a while. A queue
that built the module counts as using it until the queue ends. macOS
slows down or sleeps when it overheats. Do not run VMs on a laptop with
its lid closed: the wall times then mean nothing.

## Build and lifetime

The published images do not need to change. On first use ltvm builds
`timewarp/ltvm_timewarp.c` with Podman in the target's build container,
mounting the matching kernel artifact's `build-tree` read only. The VM
must use that artifact's current kernel. A superseded kernel can have
the same release string but different module versions. The per-user
cache under `$XDG_CACHE_HOME/ltvm/timewarp` (normally
`~/.cache/ltvm/timewarp`) is keyed by the sources and the kernel
build: its release, configuration, Module.symvers and vmlinux. A rebuilt
kernel gets a new module beside the old one. The guest needs neither
headers nor a compiler. A missing tree, failed build or rejected
module fails the run, or puts a command that only follows the VM's
setting on ordinary time. The build takes a few seconds and does not wait for
a build slot, since the VM is up and waits for it. It is stopped after
180 seconds, or after `[build] timeout` when that is set.

The guest needs kernel tracepoints and kprobes, plus a clocksource and
per-CPU timer it can use. Under KVM these are kvm-clock and the local
APIC timer. If a KVM guest booted on the TSC (`[host] clock`), the
supervisor switches it to kvm-clock for the run and leaves it there.
Under WHPX the guest uses the Hyper-V reference TSC page and synthetic
timer, and on arm64 the architected counter and timer. The supervisor checks `/proc/timer_list` for high resolution
timers using `hrtimer_interrupt` in one-shot mode on every online CPU.
It refuses active broadcast timers. Use a VM whose idle states leave
the local timer running, as on the published microVMs. The module rejects
a kernel enforcing IBT before looking up any function. Some internal
functions lack the landing instruction required for an indirect call.
A temporary kprobe resolves `kallsyms_lookup_name`, as in Lustre. This
lets the module find `kvm_clock`, `tick_nohz_get_next_hrtimer`,
`nr_running` and `nr_iowait` without passing addresses on the command
line. Check their signatures and tracepoints before using another
kernel. Lockdown or enforced module signing can prevent loading.

After repeated hrtimer callback overruns, `hrtimer_interrupt` can
program a later retry instead of the requested expiry. The module
uses that programmed event, so a jump can pass the original expiry
in this case.

A command or a suite takes a guest lock before it changes anything; a
suite's disk layout and timeout configuration, and its pre-run cleanup,
come after that, on ordinary time.
Before changing clock settings the supervisor saves the keepalive
values, service states and wall time target in `/run/ltvm-timewarp.json`.
It stops and temporarily masks installed time services it knows about,
including chronyd, ntpd, systemd-timesyncd and phc2sys. A stopped service
leaves its last correction in the kernel, so the supervisor then resets
the frequency, tick, any offset still being slewed and any pending leap
second, and marks the clock unsynchronized. These are not restored: the
service corrects the clock again once it restarts. The supervisor
refuses to run if adjtimex still reports a nonzero frequency correction
or a nonstandard tick, or if the boot command line sets a nonzero
`ntp_tick_adj`. It also refuses an active masked time service because
systemd cannot restart that service.

The supervisor loads the module and selects ltvm for the command, which
for a suite is auster's setup, tests and cleanup. Loading and unloading wait
for RCU grace periods, which the supervisor has the kernel expedite
(`/sys/kernel/rcu_expedited`) for those two moments only. On stop or exit it revokes the grant, switches to
the original clocksource, unloads the module and restores both keepalive
settings.
An active clocksource pins the module, so rmmod while selected fails
as busy. Monotonic time keeps the elapsed interval.

Lustre compares export deadlines with wall time. Stepping the clock
back while those deadlines are live can postpone eviction. While a
Lustre mount or the ptlrpc module remains, the supervisor leaves the
wall clock ahead and time sync suspended. It saves the cumulative
`wall_ahead_ns` and the target difference between realtime and monotonic.
After the command exits, timewarp cleanup with no such mount
and no ptlrpc steps wall time back for all accumulated skips and restores
the original masks and active services. A mid-run stop leaves the wall
correction pending until the child exits. A VM kept mounted stays
ahead until Lustre is unloaded: each unmount of ltvm, that before a mount
or a deploy included, then runs `guest.py --reset` from the copy kept in
`/run/ltvm-timewarp.py`, and so does the next run of a suite. Ordinary
commands and suites run on such a VM, and say how far ahead it is.
Their durations are real, as the clock itself is an ordinary one again.
While a command has the clock on, an ordinary suite is refused. File
timestamps can be in the future after the step. Avoid other clock setters, including
custom daemons, host agents and tests that set time.

## Runaway guard

A command may skip 1800 seconds of guest time in all
(`--timewarp-budget SECONDS`, 0 for no limit), and then continues on
ordinary time. It prints no progress that could say how it is doing, so
the budget is for the whole of it. For a suite the budget is for each step,
as follows.

A hung test keeps the suite alive, so the supervisor keeps renewing
the grant and the guest clock keeps skipping. Before the guard,
conf-sanity 109a hung in a client mount and skipped about five guest
hours in nine host minutes. Earlier runs skipped 25 days and 2.5 days.
Every Lustre timeout in the guest then expires many times over.

The guard gives each test-framework phase a budget of skipped guest
time: 1800 seconds by default. A phase is auster's setup, each
subtest, the time between subtests, and the suite's cleanup. Set the
budget with `--timewarp-budget SECONDS`; 0 removes the limit. The queue saves the value for
resume.

```bash
ltvm suite run co1-clock conf-sanity --timewarp --timewarp-budget 900 --wait
```

The module keeps a ceiling on its cumulative `skipped_ns` counter.
Writing the `budget` parameter sets the ceiling to the current count
plus the budget. The idle decision refuses to jump at the ceiling and
caps the last jump at the remaining allowance. A slow supervisor can
therefore not overshoot it.

Only test-framework progress rearms the budget. Every half second the
supervisor reads new complete lines of the run's `out` file and looks
for these lines at the start of a line:

* `Started at`, written by auster before setup.
* `== SUITE test N: `, the banner that starts a subtest.
* `PASS N (Ts)`, `FAIL N (Ts)` or `SKIP N (Ts)`, a subtest's result.
* `=== SUITE: start setup` and `finish setup`.
* `== SUITE test complete, duration` and `=== SUITE: start cleanup` or
  `finish cleanup`.
* `SUITE returned RC`, written by auster after a suite.

Other output does not count. A hung test that keeps writing its log,
and status probes from the host, still use up the budget.

When a phase reaches its budget, the supervisor prints a line to the
run's output, creates `clock-stop` and takes the ordinary stop path.
The suite continues on ordinary time, so a hang now ends by the
queue's job deadline or by `suite run --wait --timeout`. A heavy
test that was only slow can still finish. The summary prints a
warning naming the phase, and the queue logs it.

`timewarp.json` records the guard under `guard`: `budget_ns`,
`longest_phase` and `longest_phase_ns` (the phase that skipped most
and its skips), and `tripped`, which is null or holds the `phase` and
its `skipped_ns`. Use `longest_phase_ns` from passing runs to judge a
budget. The longest passing subtest seen so far skipped 949 guest
seconds.

`guard.tests` holds the nanoseconds skipped in each subtest, keyed
`SUITE test N`, up to the next subtest's banner. A subtest's host time
is its duration in `results.yml`, which is guest time, less this. The
supervisor reads the output every half second, so the split between two
neighbouring subtests is that exact, and one shorter than that can be
counted with the subtest before it. It is empty with `--timewarp-budget
0`. A queue keeps it in the job's `timewarp.json` only, not in
`queue.json`.

## Stopping a run

This is about suites; [How a command runs](#how-a-command-runs) says how
a single command is stopped.

The guest owns cleanup even for a detached run or a failed test.
Ctrl-C or SIGTERM during the host's wait requests ordinary time while
the detached suite continues. The separate `suite run --wait --timeout`
limits the host wait only. A timewarp job that times out requests a
clock stop before collecting partial results and replacing the VM.

Stopping a queue saves the stop request for each running timewarp
attempt before contacting the guests. On resume the queue repeats the
request, waits for the guest to acknowledge it and retries lost
contact up to the queue's lost VM limit. A cancellation that reserves
the run directory before launch consumes no attempt. Ordinary jobs
continue when the queue stops. New attempts use the saved plan.

To stop jumps mid-run in the guest, create
`/root/ltvm-suite/RUN_ID/clock-stop`. The supervisor writes
`clock-stopped` after cleanup. A `done` file alone does not acknowledge
a clock stop. TERM to the supervisor still terminates the test process
group after this point. A fatal cleanup error also terminates the group.
The supervisor waits for the child before publishing completion.

If the supervisor dies, the grant expires after three seconds of
unmodified base clock time. The child inherits the lock, so an
orphan blocks a new timewarp run. With no owner, the next timewarp run
repairs interrupted changes under the lock before touching the layout
or mounts. The saved target lets cleanup retry a wall step without
subtracting the same interval twice. A failed repair prevents launch.
Recreate the VM if an orphan or an unresolved error blocks reuse.

## Idle decision and limits

The module observes the kernel's idle tracepoint after NOHZ has had
the opportunity to stop the tick. Each CPU records the next programmed
clock event. Remote timer starts and IPI sends set a per-CPU pending
work flag before a remote CPU can halt. Only that CPU clears its flag
on idle exit, after processing pending work. The last CPU checks the
following conditions under a raw spinlock.

* Every online CPU has entered non-polling idle. The other CPUs must
  still be in a quiescent state, since an interrupt can run before the
  idle exit tracepoint. There must be no reschedule request on this CPU,
  runnable task or task counted in I/O wait.
* No CPU has pending remote work. Timer starts, high resolution timer
  starts and IPI sends set the flag for their target CPUs. Generic
  device IRQ entry and softirq entry set it for a CPU marked halted.
  Call-function, reschedule and irq-work vector entry also set it.
  A self IPI sets it even before its CPU publishes idle. A flag
  vetoes the jump. After dropping the lock, the last CPU sends a
  reschedule interrupt to flagged halted CPUs so they refresh their
  deadlines. The pending call-function and local irq-work queues are
  checked as well. Run queues are checked again after those work checks.
* No tracked block request remains. The module tracks request pointers
  from insertion or issue through final completion or merge. Partial
  completion leaves the entry in place. Requeue and reissue keep a
  single entry. An allocation failure blocks jumps for the rest of the
  run and sets the overflow flag.
* No task waits for the host to read in a page of the guest's RAM, from
  the host's swap or, in a fork, from a file. KVM has such a task sleep
  while the vCPU goes on (asynchronous page faults), and the guest sees no
  I/O. The module looks at the kernel's list of these tasks,
  `async_pf_sleepers`, and counts the wait as `iowait`. Without that, a
  guest whose RAM had been paged out took up to 2.9 s of its own time to
  touch 6400 pages in 0.05 s.
* A current grant from the guest runner covers the latest network
  packet. External TCP sockets still connecting also block jumps.
  The lease runs on the unmodified base clock.

The offset advances to the earliest programmed event, with a maximum
step of one second and never past the runaway guard's ceiling. Intervals shorter than 100 microseconds run normally.
A required tick, disk timeout or kernel housekeeping timer can still
be the first event. Each jump clears all idle indications and raises
the timer interrupt on every CPU, including the caller: the local APIC
timer vector under KVM, the synthetic timer's own vector under WHPX, the
timer broadcast IPI on arm64.
The module refuses a Hyper-V guest whose synthetic timer has no vector
of its own (no direct mode). A pending
interrupt wakes a halted CPU so its ordinary timer handler runs due
timers and programs the next event. An idle VM can keep a host core
busy doing this.

While the module is loaded it turns off KVM halt polling for the
guest's vCPUs through the KVM poll control MSR, when the host offers
it, and restores each vCPU's setting on unload. Without this, KVM
spins on the host after each guest halt waiting for a wakeup, and the
woken CPUs and remote scheduler wakeups that time warp produces make
that spinning a large share of QEMU's CPU. On replay-single with the
LU-21666 debug series it cut QEMU CPU from 876 to 688 seconds with the
same wall time. Short wakeups pay the full halt exit instead, which
added about 10% to wall time on replay-single 70b and 70c alone.

The other CPUs' quiescent states are sampled at the decision point.
An interrupt may change one immediately after that sample.

The clocksource reads the base clock plus the shared offset, retrying if
a jump crossed the read. Its rating of one leaves higher rated sources
ahead of it. Linux picks the highest rated eligible watchdog. The ltvm
clock has no vDSO fast mode. On the tested guests `CLOCK_MONOTONIC`
and gettimeofday fall back to syscalls, so user programs see the jumps.
`CLOCK_MONOTONIC_COARSE` and `CLOCK_REALTIME_COARSE` read the vDSO data
page, which the timekeeper updates from the selected clocksource. Both
coarse IDs advanced by the skipped interval on Rocky 9 and 10.
In a loop on Rocky 9 and 10,
four time reads took about
60 ns on kvm-clock and 332 to 373 ns on ltvm. Task execution time, the
hardware TSC, the RTC and host time do not advance by the offset.
Tickless idle time in `/proc/stat` includes skipped time, so CPU
utilization calculated from it can be misleading.

## External work

Every observed transmit or receive on a non-loopback device invalidates
the current grant. The guest runner reads the packet counter and checks
the IPv4 and IPv6 TCP tables on every renewal, even if the packet count
has stayed the same. This includes SYN_SENT and SYN_RECV.
A packet racing the scan invalidates the grant. External connections
hold jumps even while silently waiting for a reply or an acknowledgement.
Passive half-open handshakes can be missed until the next renewal scan.
An incoming SYN invalidates the current grant, but a request socket can
enter SYN_RECV after a scan without an `inet_sock_set_state` event. If
its SYN-ACK is dropped before the device hook, no transmit counter
change records it; the next scan finds the request in the TCP table.
Listeners, closed sockets, TIME_WAIT and connections to any of the
guest's own addresses do not hold jumps. The last case is local LNet, also
between two NICs of one guest ([REAL_NIDS.md](REAL_NIDS.md)).
An idle ssh session or persistent ssh master can therefore remove the
speedup. Close it before measuring. Status and queue waiters use short
ssh probes separated by host sleeps, so they leave the connection closed
between probes. A dead peer can delay acceleration until TCP closes.

During a run the supervisor temporarily caps the guest's TCP keepalive
idle time and retry interval at two seconds. This lets sshd notice a
lost host connection after a memory restore. It affects all guest sockets
using the system keepalive defaults. A long network outage can therefore
end a connection sooner. Sockets without keepalive, sockets with their
own settings and probes scheduled before the run can still take longer.
The supervisor restores both settings on exit. It cannot restore the
exact expiry of a keepalive timer already armed on an existing socket.

An interrupt pending on the host is invisible until delivery. From
the guest this looks like scheduling latency on the target vCPU. A
remote request or packet that has yet to reach the guest can therefore
look slow. After a clean scan, a guest waiting for a UDP or ICMP reply
can jump again. The socket scan covers only the runner's network
namespace. It cannot see waits on virtio-serial, a guest agent, RDMA,
shared memory or other devices. A host command over an open ssh
connection holds jumps. A detached command loses that protection when
the connection closes.

The block check misses buffered work before a request exists, requests
already in flight at module load and host work after completion. Flush
and dispatch paths can bypass the insertion tracepoint, leaving requests
invisible until issue. A synchronous waiter counted by `nr_iowait` still
prevents a jump. An asynchronous request can have no such waiter.

Avoid CPU hotplug, migration and suspend during a run. The order of
concurrent operations can change. Recheck a new timeout or space failure
on an ordinary VM. Timewarp does not provide deterministic
execution or replay.

## Results

`ltvm suite collect` and `suite run --wait` print the time skipped and
jump count. The run directory contains `timewarp.json` with
`run_id`, `enabled`, `jumps`, `skipped_ns`, `longest_ns`, `vetoes`,
`nudges`, `overflow`, `wall_ahead_ns`, `packets`, `wall_ns` and
`guard` (see Runaway guard). Vetoes count rejected idle
decisions due to stale deadlines. Nudges count CPUs asked to refresh
them.

`wall_ns` divides the run's wall time by why the guest did not jump:
`busy` (a vCPU was not idle), `runnable`, `iowait`, `block` (block I/O
in flight), `socket` or `connecting` (an outside TCP connection),
`packet` (network traffic since the last grant), `lease` (the guest
supervisor has not renewed the grant), `interrupt`, `refresh` and
`stale` (a CPU's
deadline was out of date), `no_event` and `short` (no timer far enough
ahead), `overflow`, `budget` (the runaway guard), and
`jump_to_idle_hook` (the jump itself, until a CPU next enters idle).
`idle_lock_cpu_ns` is the time CPUs spent waiting for the module's
idle lock. Only the wall time still owed accumulates across jobs.

Collection stages a run and refuses a destination owned by another run
or another clock mode. It preserves existing files after a failed
transfer. The JSON
summary and queue attempts carry the data under `timewarp`. The
queue also saves `timewarp_requested` per attempt. An incomplete
record means final counters were unavailable. Guest durations include
the skipped time. Queue wall time is measured on the host. Timewarp runs
and failed transfers do not train the ordinary suite timing store.
After a terminal status, the queue allows 60 seconds to verify and
collect the same run even if its execution deadline passed. If a
completed run has a nonzero return code and its results remain
unavailable, the job fails and the summary names the run and return
code.

## Memory snapshots

For reuse between jobs, take the post-mount snapshot with no suite
running, kvm-clock selected and host ssh connections closed. Restore it
before launching the next job. The guest resumes at snapshot time.
Its wall clock lags the host by the age of the snapshot. Do not step
the guest clock forward to compensate. A host comparing readings before
and after restore can see time go backwards because the later work was
discarded along with the later RAM and disks.

An active snapshot includes the supervisor, offset, counters, timers
and network holds. Restoring it continues that same job. Let it finish
before starting another. The supervisor holds a guest lock to prevent
another clock run from doing mount cleanup under it. The resumed job
counts the jumps before the snapshot once, plus those after restore.
An abandoned timeline's counters do not belong to the restored job.

A restore can also undo an acknowledged clock stop. The restored job
can jump until the queue reconnects and reissues the saved stop. The
lease runs on guest kvm-clock, so it does not age while the VM is
paused. The queue requires a fresh acknowledgement from the restored
run directory.

Each timewarp launch checks actual guest state. It resets an ownerless
module, including a loaded but disabled one, and repairs any saved
settings subject to the mounted Lustre rule above. It then loads a
fresh module with zero counters. An older snapshot can rewind the
pending wall time correction along with the clock.

## Forked workers

A timewarp queue forks its eligible jobs from mounted templates, like an
ordinary queue, and from the same ones: every single VM of a queue can have
the clock (see [What the guest boots with](#what-the-guest-boots-with)).
The template's deploy, format and mount run in ordinary time. It is saved with no module
loaded, no supervisor running and no `/run/ltvm-timewarp.json`, so it
holds no skipped time and no grant.

Each worker resumes with its base clock and the monotonic clock at the
template's saved values. The queue then launches the job with the usual
timewarp supervisor, which takes the guest lock, checks the clock and
timers, and loads a fresh module with zero counters. The runaway guard
starts with a full budget. The worker keeps the disk layout and mount
settings from its template, so the launch skips the layout step and the
pre-run cleanup. The queue discards the worker after its job, including
any wall time still owed.

The create options are part of the template key. On a host with `[host]
tick = periodic` the two kinds of job have templates of their own, as
only the timewarp job's VM is tickless there, and `--timewarp-vcpus` also
selects a separate template.

A worker sets its wall clock to the host's as it is restored, before the
supervisor records the wall time to return to, so skipped time is the
only offset during the job. The worker ends any ssh session saved in the
template, because a connection without a peer would hold jumps for the
whole job.

`--snapshots` still turns off forking. `--no-fork` runs every timewarp
job on an ordinary VM.

## Known limits

Concurrent manual starts on one VM can pass their separate admission
checks before either publishes its run state. Run one suite at a time
on that VM.

Interactive `suite run --wait` and `suite collect` do not lock terminal
verification across the status probe and result transfer. A memory
restore in that interval can pair an earlier return code with later
results. The queue verifies terminal collections under its VM lock.

For passive TCP handshakes, a request can enter SYN_RECV after the
network scan without a state tracepoint event. If its SYN-ACK is
dropped before the device hook, jumps can continue until the next scan.

## Remote timer test

The separate module in `tests/timewarp` measures whether CPU 1
arming a timer on idle CPU 0 causes a jump past its deadline. Build it
against the guest kernel with `make -C "$build_tree" M="$test_dir" modules`
using the absolute test directory. In a disposable two CPU guest with
HZ=1000, run `taskset -c 1 insmod ./remote.ko` and then `rmmod remote`.
Run detached with ssh closed so the network check allows jumps.

The `remote: trials=` line in dmesg records how often CPU 0 looked
halted, the longest interval in nanoseconds, maximum lateness in ticks,
and counts over 6 and 10 ms. Each timer requests three ticks. Compare
with ordinary time on the same host because scheduling latency also
affects these counts. This test module is never shipped to the guest
by ltvm.

## Clusters

A cluster would need a page shared across the guests to publish each
node's idle state, next event and a common offset. A coordinator could
advance it and wake all nodes only after every node was idle and no
traffic was in flight. That requires accounting for packets in host
queues and on the wire as well as guest traffic. The single VM checks
cannot establish that condition.
