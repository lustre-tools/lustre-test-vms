# 64K-page guests on Apple silicon

`rocky9-64k` runs on a Mac's own CPU, at the speed of `rocky9` for most
work and for Lustre. Starting many small processes takes about twice as
long. Apple's CPUs cannot use 64K pages, so before this the only way was
software emulation, about ten times slower.
`ltvm create <vm> rocky9-64k` is all it takes: ltvm sees the page size
in the kernel's own header and starts QEMU with
`-accel hvf,kernel-irqchip=off,shadow-64k=on`. The kernel is the stock
one.

It needs ltvm's own QEMU for macOS (`./ltvm install`), and does not work
with nested virtualization. `LTVM_FORCE_TCG=1` still emulates.

## How it works

Apple's CPUs translate addresses with 4K or 16K pages only, and a 64K
kernel writes page tables in a format they cannot read. So the CPU never
sees those tables. QEMU keeps a second set in the 16K format, where one
64K page is four consecutive 16K entries, and points the CPU at that.
This is shadow paging, as KVM did on x86 before the hardware had a second
stage of translation. Here the second stage still does its usual job
underneath.

QEMU has to notice when the guest changes its tables. On arm64 a kernel
must issue a TLB invalidate (TLBI) before it can rely on a changed or
removed translation, so the second set is treated as a big TLB:

- **Miss.** An address with no entry yet stops the guest. QEMU walks the
  guest's tables, then either fills in the entry, with every other valid
  one in the same 32 MB, or gives the guest the page fault it would have
  had.
- **Invalidate.** A TLBI stops the guest too. QEMU removes the entries it
  names and flushes the real TLB.
- The guest's tables are never write-protected or watched. An entry that
  is invalid, or has its access flag clear, is not remembered, because
  the kernel may change those without a TLBI.

The code is one file, `target/arm/hvf/shadow64k.c`, with small hooks in
QEMU's HVF code. The patch is
[shmrdma/macos/qemu-hvf-shadow-64k.patch](../shmrdma/macos/qemu-hvf-shadow-64k.patch).

### An empty entry is not an invalid one

An invalid entry would fault to the guest, not to QEMU. So an entry with
nothing in it is a valid descriptor whose address has no second stage
mapping. Using it exits to QEMU with the address, whatever the guest was
doing. The tables and that address sit just above the guest's physical
address space, which makes the VM's address space one bit larger.

The CPU caches such placeholders like any other entry. When a guest
faults on an entry that is already filled, QEMU flushes that address and
lets it try again. Changing one valid descriptor into another without
making it invalid first is outside what the architecture promises
(break-before-make). A CPU that uses either the old or the new entry is
fine here: the old one can only be the placeholder, or a translation
whose TLBI has not finished yet. But the architecture also allows a mix
of the two, or a TLB conflict abort, which Linux would treat as fatal.
Doing it by the book would mean stopping every vCPU for each miss. The
M5 has done neither in any test, and `hvf_64k_mm.c` has a test that
would catch a mix: some CPUs read untouched read-only pages while others
try to write to them.

### When the traps are on

Only while the guest's `TCR_EL1` selects 64K pages. Until then only
writes to that register are trapped.

| Trapped | Why |
|---|---|
| Writes of TTBR0, TTBR1, TCR | pick the tables; the guest's values are kept aside |
| Reads of the same three | return the guest's values |
| Every EL1 TLBI | remove entries |
| `AT S1E1R` and friends | answered from the guest's tables |

The second set is kept per guest table root, ASID and address size, so a
switch back to a process finds what it had. Kernel tables are shared by
all processes. All of it comes from a 64 MB pool, and when that runs out
everything is dropped and fills again.

Snapshots, `dump-guest-memory` and the gdb stub see the guest's own
registers. The second set is never saved.

### What Hypervisor.framework is asked for

The traps need calls that the framework exports but does not document.
QEMU looks them up by name and refuses the option when one is missing,
since any macOS release may change them. They need no entitlement beyond
the ordinary one.

| Call | Use |
|---|---|
| `_hv_vcpu_config_set_fgt_enabled` | allow fine-grained traps |
| `_hv_vcpu_set_control_field` | HCR_EL2 (field 0), HFGRTR, HFGWTR, HFGITR_EL2 (11, 12, 13) |
| `_hv_vm_stage1_tlb_op` | flush the TLB, on every CPU |

With Apple's in-kernel GIC the control fields read back as set but
nothing traps, so these guests use QEMU's GIC. A trap costs about 0.8 us
and a flush 0.7 us (M5, macOS 26.6.2).

### What it costs

Computing and moving data cost nothing extra. Starting processes does:
each fork takes about 100 misses and 20 TLBIs, and a page fault costs two
exits, one to find that the page is missing and one to fill it in after
the guest has mapped it. Milliseconds on an M5 with 4 vCPUs, the medians
of 8 runs for 64K and 4 for 4K, with Lustre's default debug log on:

| | 64K | 4K, `--nesting` | 4K |
|---|---|---|---|
| Shell loop, 1,000,000 rounds | 1050 | 1060 | 1030 |
| Compile a small C program | 58 | 68 | 33 |
| 400 fork and exec | 108 | 66 | 54 |
| The same in 4 shells at once | 172 | 86 | 70 |
| 20,000 pipe round trips | 199 | 919 | 326 |
| Lustre: write 512 MB | 148 | 1172 | 388 |
| Lustre: read it back | 40 | 160 | 78 |
| Lustre: create 3000 files | 378 | 932 | 452 |
| Lustre: untar /etc | 646 | 1672 | 748 |

The Lustre rows are one VM with 2 MDTs and 4 OSTs. The last column is
what ltvm gives a 4K guest. Nested virtualization makes every wakeup
slower, and a 64K guest never has it.

### Fewer faults on files

At a fault on a file, Linux also maps the pages around it that are in the
page cache, 64 KB in all. That is 16 pages of 4K, but only one of 64K, so
a 64K kernel does without. ltvm sets `fault_around_bytes` to 1 MB in these
guests at create and start, which is 16 pages again. On a quiet Mac 600
forks went from 117 to 94 ms; on a busy one starting processes got 11 to
16% faster. The table above is from before it.

The setting is in the guest's `/etc/tmpfiles.d/ltvm-fault-around.conf`.
ltvm keeps a file it finds there, so write 65536 in it for the kernel's
own default.

### Waking up other vCPUs

Lustre in one VM is mostly threads waking each other on other vCPUs, and
with QEMU's GIC each wakeup went through the host's scheduler twice: the
woken vCPU's thread had to start running, and then slept again on QEMU's
main lock, which the waking thread still held.
[qemu-hvf-wakeups.patch](../shmrdma/macos/qemu-hvf-wakeups.patch) has an
idle vCPU thread watch for work for up to 20 us before it sleeps, and try
that lock for up to 10 us. An untar on Lustre went from 825 to 577 ms,
for no more host CPU time. It works for any guest on QEMU's GIC.

### QEMU's GIC for 4K guests

`[host] gic = qemu` in /etc/ltvm.conf gives 4K and 16K guests QEMU's GIC
and with it the faster wakeups. It is not the default, because it is not
faster where it counts. Parts of four suites, in three rocky9 guests side
by side (4 vCPUs, M5, seconds of time and of host CPU):

| | `--nesting` | Apple's GIC | QEMU's GIC |
|---|---|---|---|
| sanity to 33j | 528, CPU 333 | 375, CPU 107 | 374, CPU 134 |
| sanityn to 20 | 374, CPU 448 | 307, CPU 256 | 214, CPU 335 |
| replay-single to 12 | 226, CPU 27 | 223, CPU 23 | 220, CPU 29 |
| recovery-small to 19c | 859, CPU 147 | 822, CPU 89 | 854, CPU 103 |

The times for sanityn differ by chance. Its test 18 takes 8 or 9 s in most
runs and about 110 in some, on Apple's GIC as well (2 of 6 runs in one
guest). It took 109 s in the first two guests here and 9 in the third.
Without it they took 265, 198 and 205 s.

### Tried, and not used

| Idea | Result |
|---|---|
| Fill an entry again at the TLBI that emptied it, if the page is still mapped | fork 3-4% faster, too little for its 30 lines |
| Read a process's tables again when its whole ASID is flushed | fork 8% slower: half of those tables are gone for good |
| A guest that never halts (`nohlt`) | no faster than the wakeup patch, with every vCPU at 100% |
| Exact timers in QEMU's main loop | a 20 us sleep in the guest takes 0.15 ms and not 1.3, but nothing on Lustre changes |

## Alternatives

Two other models reviewed the design (Claude Fable and GPT-6 Astra), and
both would keep it. What was considered:

- **Real hardware with 64K pages.** Ampere and Graviton have them. It is
  the reference for anything found here, but it is not on the desk.
- **Tables per vCPU instead of shared.** Avoids changing a descriptor
  another CPU may be reading, at the price of filling every entry once
  per CPU. The flush and retry above covers the same case, and the tests
  below were written to break it.
- **A small hypervisor inside the VM, at EL2.** No QEMU change, but a trap
  to it takes 2.5 us through Apple's nested virtualization, against 0.7 us
  out to QEMU, and M1 and M2 do not have it.
- **A kernel that uses four 16K entries per 64K page itself.** The
  fastest, with no traps. But it is a patch to the core of arm64 memory
  management for every kernel ltvm builds, and no longer the kernel that
  customers run.
- **Write-protecting the guest's tables.** Every page table write exits,
  and the pages have to be found and tracked.

## Limits

- 48-bit addresses at most. The CPU does not report 52-bit support, so
  kernels fall back.
- A NULL pointer in the kernel can carry the wrong first line in its
  oops: "access to user memory outside uaccess routines" or "execution
  of user memory", with a permission fault. This happens when the running
  program has something mapped below 32 MB, as one built without PIE
  does. The address, the instruction and the stack are right, so read an
  address near 0 as a NULL pointer whatever the line says.
- `SCTLR_EL1.WXN` with a missing entry would give the guest a wrong
  permission fault. Linux does not set it.
- With page table isolation (KPTI) kernel entries are per process, and
  each process exit drops them all. Apple's CPUs report that they do not
  need KPTI, so Linux leaves it off.
- `AT` instructions are answered for what Linux uses them for, with the
  MMU on. The result leaves out the shareability and non-secure bits.
- Give a long sanity run `--mem 4096`. At 2560 MB the guest ran out of
  memory in 56Em, after a few hundred other tests.
- `--kdump` and timewarp are untested here.

## Testing a change to it

[tests/e2e/hvf_64k_mm.c](../tests/e2e/hvf_64k_mm.c) runs in the guest. On
every vCPU at once it checks that remapped, protected, unmapped and
discarded memory is seen as such in all four quarters of each page, that
no write lands on a read-only page while its entry is being made, that
512 MB huge pages survive being split, and that forked processes and
file mappings keep their own data. It says so when it got no huge page
to split. It does not cover remapped code, or show that ASIDs were
reused:

```bash
gcc -O2 -pthread -o mm hvf_64k_mm.c && ./mm 5
```

A pool of 120 tables instead of 4096 (`POOL_PAGES`) makes it run out
hundreds of times in that test.
