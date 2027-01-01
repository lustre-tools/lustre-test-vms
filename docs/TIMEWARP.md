# Timewarp for a single VM

Timewarp is off by default. Without the option, create, suite
run and the suite queue leave the clock and time services alone. They
do not build, copy or load the module or record a timewarp run.

A suite can skip idle time when all the work runs inside one VM.
This can shorten a recovery test that spends most of its time waiting
for a timer. A busy test may take longer because the clock adds work
on idle entry, block I/O, network traffic and time reads.

Use a disposable x86_64 Rocky 8, Rocky 9, Rocky 10, Debian 13, mainline
or Ubuntu 26.04 server guest under Linux KVM or WHPX, or an aarch64
Rocky 9 or 10 guest on arm64 Linux or an Apple silicon Mac
([arm64 hosts](#arm64-hosts)). Under WHPX,
mainline and Ubuntu 26.04 server need a kernel built with the Hyper-V
drivers `targets.yaml` now enables. The measurements below are
from Rocky 9 and 10. The guest needs Python 3.9 or newer, as `python3`
or `python3.11`; the Rocky 8 image has the latter.
For example, to run a recovery suite on one VM, use the following
commands.

```bash
ltvm create co1-clock rocky9 --timewarp --vcpus 2 --mem 4096 \
        --mdt-disks 1 --ost-disks 3
ltvm deploy-lustre co1-clock --lustre-tree ~/lustre-release
ltvm suite run co1-clock recovery-small --timewarp --wait
```

The create option sets `nohz=on ibt=off no-kvmapf`. The first lets Linux
stop the periodic tick in idle, even on a host set to `[host] tick =
periodic`. It costs extra timer programming on busy workloads. The
second disables kernel indirect branch tracking for this VM. This
removes a protection against invalid indirect calls. Use it only for
disposable test guests. The third turns off KVM's asynchronous page
faults. With them a task that waits for the host to read in one of its
pages leaves the CPU idle, and a jump would make the wait look far
longer (42 to 69 ms instead of at most 10 in a fork whose template had
left the host's page cache). Creation loads no module and leaves time
sync alone.

The suite option enables jumps for that invocation of auster. It also
works on an existing VM. If the VM booted with a periodic tick, each
jump is limited to the next tick. On the published kernels that can
mean a thousand jumps per guest second. Create a new VM with the option
for longer jumps. Both options default to off.

A queue sets the create and run options together for eligible jobs.
Each timewarp job starts a new clock, even if it reuses the previous
job's mount. Clusters and unsupported single VMs run in ordinary time.
The queue chooses the clock from the job's shape and effective target
and saves the decision for resume. The dry run labels each job with its
clock mode. The JSON plan lists eligible shapes in
`config.timewarp_shapes`. Eligible timewarp jobs also start from forked
templates, as described under [Forked workers](#forked-workers).

```bash
ltvm suite queue --review --subtests-key split --timewarp --dry-run \
        --lustre-tree ~/lustre-release
```

NVMe PI and shared data disks require ordinary time. `suite run
--timewarp` requires a standalone VM. Do not use timewarp with other
clients, external targets, or workloads that rely on time passing at
the same rate as on the host.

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
* `ibt=off` and `no-kvmapf` are x86 options, so create sets only
  `nohz=on`.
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
module fails the run. The build takes a few seconds and does not wait for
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

The timewarp run takes a guest lock before changing the disk layout or
timeout configuration. The pre-run cleanup happens on ordinary time.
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

The supervisor loads the module and selects ltvm for auster's setup,
tests and cleanup. On stop or exit it revokes the grant, switches to
the original clocksource, unloads the module and restores both keepalive
settings.
An active clocksource pins the module, so rmmod while selected fails
as busy. Monotonic time keeps the elapsed interval.

Lustre compares export deadlines with wall time. Stepping the clock
back while those deadlines are live can postpone eviction. While a
Lustre mount or the ptlrpc module remains, the supervisor leaves the
wall clock ahead and time sync suspended. It saves the cumulative
`wall_ahead_ns` and the target difference between realtime and monotonic.
After the suite child exits, timewarp cleanup with no such mount
and no ptlrpc steps wall time back for all accumulated skips and restores
the original masks and active services. A mid-run stop leaves the wall
correction pending until the child exits. A VM kept mounted can stay
ahead until discarded. Ordinary launches refuse an unrecovered clock
state or an active clock lock. File timestamps can be
in the future after the step. Avoid other clock setters, including
custom daemons, host agents and tests that set time.

## Runaway guard

A hung test keeps the suite alive, so the supervisor keeps renewing
the grant and the guest clock keeps skipping. Before the guard,
conf-sanity 109a hung in a client mount and skipped about five guest
hours in nine host minutes. Earlier runs skipped 25 days and 2.5 days.
Every Lustre timeout in the guest then expires many times over.

The guard gives each test-framework phase a budget of skipped guest
time: 1800 seconds by default. A phase is auster's setup, each
subtest, the time between subtests, and the suite's cleanup. Set the
budget with `--timewarp-budget SECONDS` on `suite run` and
`suite queue`; 0 removes the limit. The queue saves the value for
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
ordinary queue. The template is a VM made with `create --timewarp`, so
it boots with `nohz=on` (and `ibt=off no-kvmapf` on x86_64). Its deploy,
format and mount run in ordinary time. It is saved with no module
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

The create options are part of the template key. An ordinary template
therefore never serves a timewarp job, and a timewarp template never
serves an ordinary job. `--timewarp-vcpus` also selects a separate
template.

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
