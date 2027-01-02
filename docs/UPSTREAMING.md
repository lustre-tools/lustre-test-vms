# Upstreaming candidates

ltvm carries patches to QEMU. This page lists which of them could go
to QEMU upstream, in what shape, and what a reviewer is likely to ask.
Nothing here has been sent. It is the starting point for that work.

The aim is to be a downstream of QEMU, not a fork: each patch that
lands upstream is one ltvm stops rebasing.

## State on 2026-12-22

- ltvm carries 29 QEMU patches: 23 for the Windows (WHPX) build, 4 for
  the macOS build, 1 for the Linux build and 1 for both of those.
- 9 of the Windows patches can be sent on their own. One more fix was
  dropped from the series because ltvm no longer needs it, and is
  still a valid upstream fix.
- 12 of the Windows patches need a design agreed with QEMU's
  maintainers first (snapshots of WHPX guests, Windows memory
  backends).
- 2 of the Windows patches stay downstream.
- Nothing has been sent to qemu-devel.

The Windows series is in `ltvm_pkg/host-config/whpx/qemu/` and applies
to QEMU v11.2.0. On 2026-12-21 it also applied cleanly to QEMU's
development branch (`efd08ac556`, the start of 12.0).

## QEMU's rules for these patches

QEMU's `docs/devel/llm-usage.rst` and `AGENTS.md` set the terms:

- Commit messages, cover letters and replies to reviewers are written
  by a person. An AI does not draft them. Every patch here has a
  working message that has to be replaced before it is sent.
- AI-assisted code is allowed in limited amounts: small bug fixes
  (their guide is under 10 lines) and helper parts of larger patches,
  disclosed with an `AI-used-for:` line before `Signed-off-by`. A large
  patch mostly written by an AI is not allowed.
- The sender has to understand the change and be able to explain its
  design.

Most of this series was written with AI help. So the small fixes can
go as they are with disclosure, and the large ones (snapshot state,
the shared memory device) need a person to rework or rewrite them, or
need to be raised as a design discussion before any code is posted.

Patches go to qemu-devel@nongnu.org with the maintainers that
`scripts/get_maintainer.pl` names. `git send-email` is set up on
Patrick's machine.

## Windows patches that can be sent on their own

These are ordered with the easiest first. "Area" is the section of
QEMU's `MAINTAINERS` that reviews it.

| Patch | Lines | What it fixes | Area | What a reviewer will ask |
|---|---|---|---|---|
| `0002` deliver external NMIs | +13 | `inject-nmi` did nothing on WHPX with the hypervisor's APIC: the callback was empty | WHPX CPUs | Delivery to the requested vCPU, xAPIC and x2APIC, hosts without the API |
| `0017` release rejected requests | +4 | A leak in native AIO when a request is refused at submission | raw, W32/W64 | Little. This is the smallest patch in the series |
| `0004` Windows file migration | +6 -2 | Migration to a file fails on Windows: the file is opened in text mode and a blocking-mode call is refused | I/O Channels, Migration | Split into two fixes (binary mode, blocking mode) and show regular files and pipes both work |
| `0011` bounce unaligned buffers | +64 -11 | `cache=none` and `directsync` fail on Windows when a buffer is not sector aligned | raw, Block layer core, W32/W64 | Tests for alignment and for a short read at end of file |
| `0003` suspend partition time when stopped | +18 | A paused WHPX guest's clock kept running | WHPX CPUs | Order against other run-state handlers, repeated pauses, several vCPUs, hosts without the API |
| `0014` WHP translation for MMIO operands | +60 | MMIO emulation used a software page walk that cannot resolve a nested guest's mappings | WHPX CPUs | That the ordinary (not nested) case stays as fast, operands crossing a page, the cost of the extra translation |
| `0012` ivshmem-plain on Windows | +29 -4 | `ivshmem-plain` needs no eventfd but is built only on Linux | PCI, Kconfig, Meson, qtest, W32/W64 | A clean split of the plain and doorbell devices in Kconfig and in the tests |
| `0023` sparse zero and discard (half of the patch) | about +90 | Raw files on NTFS never give space back: the Windows file driver has no discard or write-zeroes | raw, Block layer core, W32/W64 | Keeping allocation when the caller asks for it, end of file, file systems without sparse support |
| `0001` discard RAM on Windows | +42 | `ram_block_discard_range()` returns -ENOSYS on Windows, so the balloon's free page reporting gives nothing back | Memory API, Host Memory Backends, virtio-balloon | See below |

Notes on single patches:

- **`0001` discard.** This is the one ltvm needs most and the hardest
  of the nine to get in. Three known problems. Microsoft documents the
  contents of a discarded page as undefined, even when it was zeroed
  first, and QEMU's callers expect zeroes. The call is slow on WHPX
  guest memory and runs in the main loop: while a 2 GB guest freed 700
  MB at a time, about 8% of pings took over 50 ms, against none
  without the patch (about 2% with 2 MB reports). And Windows keeps the
  commit charge, so only resident memory drops. A version for upstream
  should move the discard off the main loop, put the call in a Win32
  helper, and be limited to private anonymous RAM. Two earlier
  versions exist (decommit and recommit; a direct call without the
  run-time lookup) and are worse on the first point.
- **`0012` and the macOS patch.** `shmrdma/macos/qemu-ivshmem-non-linux.patch`
  makes the same change for macOS. Send one patch that builds
  `ivshmem-plain` on every host without eventfd.
- **`0011` and `0017`** came from one fix and touch the same code.
  `0017` can go first.
- **`0023`** holds two changes. The sparse half stands alone. The
  other half sends each threaded request as one read or write instead
  of one per buffer; it needs its own measurement across buffer counts
  and cache modes before anyone is asked to take it.

The fix that was dropped from the series: `-netdev socket,listen=...`
does not set `TCP_NODELAY` on a connection it accepts, while the
connecting side does. With two QEMUs joined directly this added about
4 ms to any exchange with more than one frame in flight. The bug is
also present on Linux. The fix is one line in `net_socket_accept()` in
`net/socket.c`, before `s->fd = fd`:

```c
    socket_set_nodelay(fd);
```

It goes to Network device backends. A reviewer will want the
measurement, and may point at `-netdev stream` as the replacement for
the legacy backend.

## Windows patches that need a design first

**Snapshots of WHPX guests** (`0005` to `0010`, `0018`, about 800
lines). These track dirty RAM, save processor state, the Hyper-V
clock and SynIC state, MTRRs and nested state, report whether a guest
can be snapshotted, and hide the PMU from guests that will be.

Upstream has its own work here. Mohamed Mediouni posted an
experimental WHPX migration series for x86 on 2026-10-27 (v2). Its bug
fixes were merged in November and the migration part was not; QEMU
11.2.0 and the development branch still block migration of a WHPX
guest. That series excludes nested guests and Hyper-V enlightenments
and has no dirty tracking, which are the parts ltvm's patches add. So
the route is to work with that series: offer dirty tracking (`0005`)
and the Hyper-V state (`0007`) on top of it, and drop ltvm's own
processor state code (`0006`) for theirs where they overlap. `0008`
(reporting availability through QOM) should become whatever interface
upstream settles on.

**Windows memory backends** (`0015`, `0021`, `0022`, about 300 lines).
`0015` adds a memory backend that allocates a Windows shared section,
`0021` lets a file back it, and `0022` adds a preferred NUMA node.
Stock QEMU has no file or shared memory backend on Windows. Reviewers
(Host Memory Backends, QOM, QAPI) will want one generic Windows
section backend with defined mapping and handle ownership, separate
from ltvm's daemon protocol. For `0022`, split private RAM from shared
and file-backed RAM and send the private part first.

**Nested virtualization opt-out** (`0013`). An accelerator property
for this was posted upstream before and reviewers asked for CPU flags
instead (`-cpu host,vmx=off,svm=off`). Do not send it. Retire it once
upstream's CPU flags are shown to turn off nesting in the partition
and not only hide it from the guest.

**Recording discarded shared pages** (`0019`). It depends on `0001`
and on the shared memory backend, and tells ltvm's daemon which pages
were dropped. The generic part can follow those two.

## Windows patches that stay downstream

- `0016`, the virtio device that shares RDMA and Ethernet queues with
  ltvm's daemon over a named pipe (604 lines). It is specific to
  `shmrdmad`. The upstream form of this would be vhost-user on
  Windows, which is a separate project.
- `0020`, a QMP stop that leaves the guest's clock running. It exists
  for one failover test.

## macOS and Linux patches

These belong to the macOS and Linux QEMU builds and were not audited
with the Windows series.

- `shmrdma/macos/qemu-ivshmem-non-linux.patch`: see `0012` above.
- `shmrdma/macos/qemu-vhost-user-non-linux.patch`: lets vhost-user
  build and start where there is no eventfd (a Linux-only header in
  `hw/net/vhost_net.c`, and a kick written to the read end of a pipe).
  A candidate, not yet assessed.
- `shmrdma/macos/qemu-migration-zero-pages.patch` and
  `qemu-hvf-release-ram.patch`: not assessed.
- `shmrdma/macos/qemu-hvf-cpu-on.patch`: a bug fix for HVF on arm64. A
  vCPU that the guest switches off and on again (PSCI CPU_OFF, CPU_ON)
  goes on after its CPU_OFF call, and a Linux guest stops with "kernel
  BUG at arch/arm64/kernel/smp.c". Plain QEMU has had it since 10.2.0. A
  candidate that stands on its own.
- `scripts/qemu/`, applied to the Linux build in the order of the
  numbers:
  - `0001-virtio-balloon-reclaim-private-file-RAM.patch`: gives a forked
    guest's reported pages back to the host. Not assessed.
  - `0002-net-stream-let-NICs-offload-checksums-and-segmentati.patch`:
    `-netdev stream,vnet-hdr=on` puts a virtio-net header on each packet,
    so guests can use checksum offload and TSO. The macOS build applies
    it too. A candidate, as two patches: the option, and the fix it
    contains for a packet that the socket takes in parts (a NIC reset
    then broke the stream's framing), which stands on its own. A
    reviewer will ask about NICs that do not accept TSO, whose large
    packets are dropped rather than segmented, about `-netdev dgram`, and
    for a qtest.
  - `0003-file-posix-inline-max.patch`: an opt-in option of the file
    driver, `inline-max`, that does small page cache I/O without a worker
    thread. A candidate. A reviewer will ask about a write that blocks
    after all (dirty page throttling) and for numbers on fast storage.

## Order of work

1. Rebase the series on QEMU's development branch and check each
   candidate still fixes something there.
2. Send `0002` and `0017`, each alone. They are small enough for the
   AI rule and establish the sender on the list.
3. Send `0004`, `0011`, `0003` and `0014`.
4. Send `ivshmem-plain` for Windows and macOS as one patch, and the
   sparse half of `0023`.
5. Rework `0001` (discard off the main loop), then send it.
6. Write to the WHPX maintainers about snapshots before posting any of
   that code.

QEMU has no automated test that runs WHPX, and its policy asks for
more testing of AI-assisted patches. Each submission should say what
was run on Windows by hand.

## Where the detail is

The per-patch audit this page summarises (what stock QEMU does, how
often upstream changed each touched function, alternatives for ltvm)
is `plans/ltvm-whpx/codex/simplify-qemu/REPORT.md` in the
`lustre_design_docs` repository. It numbers the patches as they were
before the series was folded from 28 to 23; match them by subject.
[WHPX.md](WHPX.md#ltvms-qemu) describes the build and what each patch
is for.
