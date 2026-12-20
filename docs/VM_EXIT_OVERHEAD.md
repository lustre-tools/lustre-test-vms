# KVM exit overhead of ltvm guests

What a guest costs the host beyond its own work, and the settings that
change it.  Measured 2026-11-14 on Sookie (dual EPYC 7551, Zen 1,
Ubuntu 24.04, kernel 6.8, QEMU 8.2, `kvm_amd avic=N`) and on a WSL2
desktop (i7-14700KF, nested KVM under Hyper-V, QEMU 9.2).

## Result

Guests boot tickless, the kernel's default (since 2026-12-18).
`[host] tick = periodic` in /etc/ltvm.conf, or `--kernel-args nohz=off`
for one VM, gives a periodic tick instead.

From 2026-11-14 to 2026-12-18 x86_64 KVM guests on bare metal booted
with `nohz=off`, on the measurement below: the tickless default
reprograms the guest's TSC deadline timer on every idle entry and exit,
and each of those is an MSR write KVM traps, so a guest that sleeps and
wakes per RPC pays two exits on every wake-up.  With a periodic tick
the timer is written once per tick instead.

That measurement was a fixed sanity subset on a quiet host.  Whole
suites on a loaded one did not bear it out; see "Whole suites" below.

On Sookie, pairs of 4-vCPU rocky10 guests, means of two alternating
rounds (the default first):

| guest setting | sanity subset | host CPU-s for it | LNet 4K write x1 | ping x1 | 1M write x8 | idle host CPU per VM |
|---|---|---|---|---|---|---|
| default (tickless) | 251 s | 375 | 1,324 RPC/s | 1,227/s | 1,562 MiB/s | 0.006 |
| `nohz=off` | 196 s | 303 | 1,708 | 1,634 | 1,623 | 0.146 |

The desktop agrees (2-vCPU guests): sanity 211 s to 189 s, 4K x1 4,576
to 7,469 RPC/s.  The cost is idle: 4,000 timer exits and 4,000 halt
wake-ups a second for a 4-vCPU guest, 0.15 of a host CPU where a
tickless guest takes 0.01.  `--kernel-args nohz=on` turns it back off.

On the host, the cpufreq governor matters as much.  A vCPU thread runs
in short bursts between halts, on whichever CPU the scheduler picks, so
schedutil never sees enough load on any one CPU to clock it up.  With
`nohz=off` guests, unpinned, on Sookie's node 6 only:

| node 6 CPUs | sanity subset | LNet 4K write x1 | ping x1 |
|---|---|---|---|
| schedutil (Sookie's default) | 185 s, 298 host CPU-s | 1,858 RPC/s | 1,560/s |
| performance | 152 s, 260 | 3,328 | 3,162 |
| schedutil, C2 disabled | 191 s, 305 | 1,890 | 1,605 |

So `ltvm doctor` reports a load-following governor (schedutil, ondemand,
conservative, or powersave on a driver that uses the generic governors)
and `--fix` sets performance, now and at boot through
`/etc/tmpfiles.d/ltvm-cpufreq.conf`, and `ltvm install` does the same.
`[host] cpufreq = leave` in /etc/ltvm.conf keeps a host's choice and
turns the report into a note.
intel_pstate and amd-pstate-epp in active mode are left alone; they
were not measured.  The C-state made no difference: C2's exit latency
is not what a woken vCPU waits for.

## Whole suites (2026-12-18)

Six arms ran at once on Sookie, five VMs each, all on Lustre
bf782e1fb7, each running sanity 0a..103a, recovery-small 1..56,
sanity-quota and sanity-lnet; four rounds (CPU from three).  Results
are in /home/paf/astra-runs/sixway/results.md.

| arm | QEMU host CPU-s | vs baseline | wall time |
|---|---|---|---|
| baseline (`nohz=off`, unbound) | 5905 | | 126.7 min |
| bound to one L3 group | 5389 | -9% | -5% |
| bound, tickless | 4959 | -16% | -6% |
| bound, `mitigations=off` | 5261 | -11% | -5% |
| bound, KSM, `init_on_free` and page reporting off | 5162 | -13% | -6% |
| bound, `cache=unsafe` | 5431 | -8% | -6% |

Tickless was as fast as the periodic tick on whole suites and took 8%
less host CPU, so it became the default.  The differences in wall time
among the bound arms are within the 2 to 4 minutes between rounds.

## Guest clock (2026-12-20)

An x86_64 KVM guest boots with `clocksource=tsc tsc=reliable` when the
host's own clock is the TSC (`[host] clock = auto`, the default).
`[host] clock = kvm-clock` in /etc/ltvm.conf keeps the guest kernel's
choice, `[host] clock = tsc` skips the look at the host, and
`--kernel-args clocksource=kvm-clock` does it for one VM (the last
`clocksource=` wins).

Left alone, the guest chooses kvm-clock.  QEMU's `-cpu host` does not
pass the invariant TSC flag, so an AMD guest with several CPUs takes
the TSC to be unsynchronised and does not offer it at all, and an Intel
guest offers it but rates kvm-clock higher.  Every time read then goes
through the paravirtual clock: the TSC, plus a version check and a
scale and offset from a page the host updates.  With the TSC as the
clock it is the TSC and one multiplication.  No read exits to the host
either way, so this is guest CPU time and not exits.

The host's clock is the test because a host kernel that keeps the TSC
as its clock has found it stable and the same on every CPU, which is
what the guest is told with `tsc=reliable` (it also turns off the
guest's clocksource watchdog, which a busy host can trip).  A host on
hpet or acpi_pm has rejected its TSC, and its guests stay on kvm-clock.

Time for one `clock_gettime(CLOCK_REALTIME)` in a rocky9 guest, one
pinned thread, switching the clock through sysfs and back, twice or
more each way:

| host | vDSO, kvm-clock | vDSO, TSC | system call, kvm-clock | system call, TSC |
|---|---|---|---|---|
| Sookie, 16 vCPUs | 33 ns | 28.5 ns | 221 ns | 208 ns |
| WSL2 desktop, 2 vCPUs | 14.9 ns | 12.3 ns | 80 ns | 77 ns |

What it buys depends on how often the kernel reads the clock.  The
case that led here is Lustre with full debug logging (`debug=-1`),
which stamps every message: on Sookie, a 16-vCPU guest with a
read-time-formatting build of Lustre wrote a function entry or exit
message in 61 ns where it took 78 ns, a mixed set of messages in 120 ns
where it took 135 ns, and a create and unlink workload ran 4.7% fewer
kernel instructions.  Ordinary test runs read the clock far less often
and were not measured.

A memory snapshot (`ltvm vm snapshot --memory`) restores the same way
on either clock: on the WSL2 desktop the guest came back 26 to 29 s
behind the host after that long a gap, on the TSC and on kvm-clock.

`--timewarp` builds its clock on kvm-clock, so its supervisor moves a
guest that booted on the TSC to kvm-clock, and leaves it there.

## L3 binding

Binding each VM's QEMU to the CPUs of one L3 cache group is now the
default on a bare-metal Linux host with more than one group
(`ltvm_pkg/l3_bind.py`; CLAUDE.md "L3 binding").  On Zen 1 a group is
one CCX: 4 cores, 8 threads, 8 MB of L3; Sookie has 16.  Unbound, the
scheduler moves a vCPU thread between CCXs and the guest loses its warm
cache each time.  In the whole suite run above, binding alone took 9%
off the QEMU processes' host CPU (5905 to 5389 CPU-s) and 5% off the
wall time, with about two 4-vCPU VMs per group; tickless guests on top
took it to 16%.  There a sampler set the affinity of every QEMU thread
within 2 s of its start; ltvm starts QEMU under `taskset` instead.

One subtest kept binding from being the default at first: sanity 101h
("expected miss 1 but got 2", a readahead miss count) failed in 3 of 4
rounds in two of the bound arms with the periodic tick, and never
unbound or bound and tickless.  It has never failed in CI.  So it was repeated on 2026-12-19, on Sookie,
Lustre d3c4863212 (2.17.63_105), rocky9 with the 9.7 kernel, 4 vCPU
and 2 GiB per VM, three VMs per arm at once.  Six other 4-vCPU VMs ran
whole suites beside them as load, bound to the same six L3 groups as
the bound arms, so each group held one test VM and one load VM.  Other
users' VMs ran unbound on the host as well (load average 15 to 25).

| run | unbound, tickless | bound, tickless | bound, `nohz=off` |
|---|---|---|---|
| 101h alone, `ONLY_REPEAT=40` per VM | 0 of 120 | 0 of 120 | 0 of 120 |
| 101g then 101h, 30 runs per VM | 1 of 90 | 0 of 90 | 1 of 90 |
| sanity 0a..103a whole, one run per VM | 0 of 3 | 0 of 3 | 0 of 3 |

101h alone never failed.  It fails only when it follows 101g, which
remounts the client just before it, as in a whole sanity run, and then
it failed once unbound and once bound with the periodic tick.  The
six-way's 3 of 4 did not repeat: whole sanity runs passed 101h in all
nine VMs.  So 101h is a rare flake of the remount before it, which
binding does not cause, and the bound tickless arm, the new default,
had no failure in 213 runs.  The scripts and per-run logs are in
/home/paf/astra-runs/l3bind.

Checked on Sookie with real VMs.  Six 4-vCPU VMs started one after
another, with ltvm itself limited by `taskset` to three groups, took
two per group, and every one of their QEMU threads (15 to 35 per VM)
had its group's CPUs.  Then, with all 16 groups, four VMs took four
groups on three nodes, `ltvm list` showed `l3=<cpus>`, and each one's
memory was on its group's node (340 to 357 MB there, under 10 MB
elsewhere), where a `--no-l3-bind` VM's was spread over five nodes.  A
12-vCPU VM and the `--no-l3-bind` VM ran on all 128 CPUs, a stopped
and started VM was bound again (to another group), and so was a VM
restored from a memory snapshot.

Most of Sookie's nodes had under 200 MB free during this, and a process
whose node is full gets its memory from another node.  So the choice
of group, after the count of bound vCPUs, prefers a node with the
guest's memory free.

## Nested hosts

Before tickless became the default everywhere, ltvm kept guests
tickless on a host that is itself a VM.  There, with a periodic tick,
each guest timer interrupt and halt wake-up is a nested exit, handled
first by the outer hypervisor, and its cost grows with the host's
load.  Measured 2026-12-14 on the WSL2 desktop (i7-14700KF, 28
CPUs, nested KVM under Hyper-V), a pair of 4-vCPU 2.5 GB rocky9 guests
side by side, one with `nohz=off` and one tickless, each QEMU's
task-clock over 60 s, both measured at once:

| host, during the minute | rounds | idle `nohz=off` | idle tickless |
|---|---|---|---|
| quiet, load 3 to 9 | 8 | 0.07 to 0.10 host CPU | 0.012 to 0.019 |
| others' VMs starting, load rising to 20 or more | 5 | 0.12 to 1.01 | 0.017 to 0.055 |

Three of the quiet rounds were with Lustre mounted in both guests; it
added 0.02 to the periodic guest and 0.005 to the tickless one.

The same pair running the sanity subset `0a` to `27f` (109 tests here,
less `24v`) at once, on a local llmount, four rounds with the host's
load between 9 and 22: 138 s against 138 s on average, 183 host CPU-s
each, and no round apart by more than 3 s, while the rounds themselves
ranged from 124 s to 151 s with the load.  A longer run up to `27K`,
`24v`'s 100,000 files included, took 1,467 s periodic and 1,483 s
tickless, with tickless using 10% less host CPU.  So on this host the
tick buys nothing for a busy guest and costs up to a host CPU for each
idle one, and the host runs many idle ones.  The November desktop
numbers in the Result section, from 2-vCPU guests on a quiet desktop,
did show a gain (211 s to 189 s); this run did not reproduce it.

## Where the host CPU goes

The receiving guest of a 1 MB LNet write over TCP (default settings):
3.35 host CPUs, of which

- 1.29 is guest mode, the guest's own work;
- 0.95 is QEMU's userspace I/O threads (virtio-net without vhost);
- 0.67 is KVM halt polling (`halt_poll_ns` 200000);
- 0.42 is exit handling, time from a VM exit to the next entry;
- the rest is the host scheduler putting vCPU threads to sleep and
  waking them.

About 107,000 exits a second: 33,000 TSC deadline writes, 12,000 x2APIC
ICR writes (single-target IPIs, which KVM's PV IPI hypercall does not
cover), 27,000 HLT, 13,000 host interrupts, 7,000 interrupt windows.
An idle tickless guest costs almost nothing (250 exits a second).

## What else was tried

- **Host halt polling.**  KVM's per-VM cap (`KVM_CAP_HALT_POLL`, which
  QEMU does not expose; set here from inside QEMU with gdb) at 0 or
  50 us saves 0.5 to 0.7 host CPU per busy guest, but the sanity subset
  took 298 s instead of 261 s: polling is what keeps a woken vCPU's
  latency down.  Keep the module default.
- **Guest `cpuidle-haltpoll`** (`cpuidle_haltpoll.force=1`): polls in
  the guest and turns host polling off through `MSR_KVM_POLL_CONTROL`.
  Sanity 231 s, but polling now counts as guest time and the host pays
  more for it (393 CPU-s).  With `nohz=off` too, 173 s for 322 CPU-s.
  Not a default: it costs CPU on every busy guest, and x86 KVM only.
- **One host core per vCPU** (vCPU threads pinned, QEMU's other threads
  on the SMT siblings): sanity 223 s for 339 CPU-s, 4K x1 1,354 RPC/s.
  With `nohz=off` as well, 135 s for 231 CPU-s and 3,338 RPC/s: the two
  compound.  The largest gain measured, and what a host-node placement
  option should do.  `ltvm create --pin` does it now; re-measured
  2026-12-13 with the performance governor, two rounds each, a pinned
  and an unpinned rocky9 guest side by side: 153 s pinned against 178 s
  on 4 vCPUs (251 host CPU-s against 300), and no difference on 2 vCPUs
  (185 s against 183 s, four rounds each).
- **`-overcommit cpu-pm=on`** on top: guest HLT and PAUSE no longer
  exit, and with them the reschedule IPIs.  Sanity 125 s, 4K x1 5,740,
  but each vCPU is a fully busy host CPU, idle or not (4.0 per idle
  4-vCPU guest).  Only for dedicated cores.
- **AVIC** (`kvm_amd avic=1`, a module reload): not tried, since
  Sookie's other VMs hold the module.  Zen 1 has no x2AVIC, so an
  x2APIC guest gets only hybrid AVIC: it would remove the interrupt
  window exits and the IPIs that kick a running vCPU, at most a fifth
  of the exits and about 0.1 host CPU per busy guest.  The TSC deadline
  and ICR writes stay.  It also needs `-global
  kvm-pit.lost_tick_policy=discard`, or the PIT's reinjection inhibits
  it.

## Method

Per QEMU: `perf stat -e task-clock --per-thread -p PID`; vCPU threads
(from QMP `query-cpus-fast`) split into guest mode and host side from
`/proc/PID/task/TID/stat`; halt polling and exit counts from KVM's
per-VM debugfs (`/sys/kernel/debug/kvm/PID-FD/`); exits by reason, MSR
by index and exit-to-entry time from `kvm:kvm_exit`, `kvm:kvm_entry`
and `kvm:kvm_msr` with bpftrace, in a separate window so its overhead
stays out of the CPU numbers.  Workloads: lnet_selftest over socklnd
on eth0 (1 MB write and read at 8 in flight, 4 KB write and ping at
1), the sanity subset `0a` to `27f` (72 tests) on a local llmount, and
two minutes idle.  Settings alternated within one session.
