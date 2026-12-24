# 64K-page guests on Apple silicon

`rocky9-64k` and `rocky10-64k` run on a Mac's own CPU, about as fast as
guests with 4K or 16K pages. Apple's CPUs cannot use 64K pages, so before
this the only way was software emulation, 15 to 50 times slower.
`ltvm create <vm> rocky10-64k` is all it takes: ltvm sees the page size
in the kernel's own header and starts QEMU with
`-accel hvf,kernel-irqchip=off,shadow-64k=on`. The kernel is the stock
one. ltvm loads a small module into it that makes page faults cheap.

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

### Page faults without QEMU

A page fault used to stop the guest twice: once to find that the page was
missing, and once more to fill in the entry after the guest had mapped it.
Copying a page after a fork, unmapping one and switching processes each
took stops of their own. One stop costs 0.8 us, and starting a process
took 140 of them. That made it twice as slow as on 4K pages.

So QEMU shares its tables with the guest, and a module in the guest does
this work itself. [pt64k/ltvm_pt64k.c](../pt64k/ltvm_pt64k.c) hooks a few
functions of the stock kernel with ftrace and kprobes:

| Hook | What it does |
|---|---|
| `handle_mm_fault` | after a fault, fills the entry and its neighbors |
| `ptep_clear_flush`, `ptep_set_access_flags` | empties an entry after copy on write, and flushes it |
| `tlb_flush` | the same after an `munmap` or `mprotect` of up to 16 pages |
| `cpu_do_switch_mm` | switches processes with one call, not three register writes |
| `__purge_vmap_area_lazy` | flushes all freed kernel stacks at once, not page by page |

Starting a process now takes 27 stops. About 20 of those are vCPUs
interrupting each other, which a 4K guest on QEMU's GIC has too.

ltvm builds the module against the guest's kernel at the first `create` or
`start` (a few seconds, then it is cached) and the guest loads it at every
boot. One source serves both the 5.14 kernel of Rocky 9 and the 6.12 one of
Rocky 10. It only helps: without it, or with an older QEMU, the guest works
as before, and ltvm prints a warning. `rmmod ltvm_pt64k` is safe at any time,
and each hook has a switch in `/sys/module/ltvm_pt64k/parameters`, next to
`stats`.

The module takes no lock. These rules keep it right while QEMU and other
vCPUs change the same tables:

- **An entry is only ever filled if it is still the one that was read.**
  With the module, an empty entry for a user address is really invalid, so
  the fault goes straight to the guest. Its other 63 bits hold a number
  that is never used twice. A fill reads the entry, then the guest's own
  table, and then swaps the new entry in only if the number is still there.
  Whoever changes the guest's table puts in a new number afterwards, so a
  fill from the old table fails.
- **A table is counted as used before it goes into use.** QEMU gives each
  vCPU a few empty tables in advance, and the module only counts down how
  many are left. When QEMU takes everything from a process it looks at
  those counts, so it cannot miss a table.
- **QEMU never replaces a valid entry that the module may change.** Valid
  entries have no number. One could be emptied and filled with the same
  value again while the guest's table went through others. So QEMU empties
  it first, and fills it from what the guest has then.
- **A vCPU without a table of its own does not know.** Another vCPU may
  have one for the same process, as after a snapshot restore. The module
  then leaves the flush to QEMU.
- **A flush is announced before the entries are emptied.** Whoever finds
  an entry already empty then knows whether an old translation may still
  be around, and flushes it too.
- **A counter changes before a table is used for something else.** The
  module looks at it again after reading, and starts over if it moved.
- **QEMU trusts nothing that the guest writes.** A guest could write
  anything, and a snapshot can catch the module between any two steps, which
  then writes into a new QEMU's memory. QEMU keeps its own record of who has
  which table.

The one TLBI that QEMU leaves alone is `RVAALE1OS`, which Linux itself never
uses. The rest still stop the guest. The calls to QEMU are an `HVC` with a
number of its own in x0. A process cannot make them, and the guest's kernel
can harm only itself with them. The number stands for the layout of what
is shared, so change it with that. A module and a QEMU that disagree about
the layout corrupt the guest's memory. With different numbers the guest
runs without the module, until the next `start` brings a new one.

### An empty entry is not an invalid one

This is about kernel addresses, and all of them without the module. An
invalid entry would fault to the guest, not to QEMU. So an entry with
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
| Every EL1 TLBI, less `RVAALE1OS` for the module | remove entries |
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

Little is left. Computing and moving data cost nothing extra, and with the
module neither does starting processes, except for many at once. Milliseconds
on an M5 with 4 vCPUs, medians of 5 runs, for the guest as ltvm sets it up,
the same guest without the module, and a 4K guest without `--nesting`:

| | 64K | 64K, no module | 4K |
|---|---|---|---|
| Shell loop, 1,000,000 rounds | 840 | 830 | 815 |
| Compile a small C program | 94 | 95 | 99 |
| 400 forks | 39 | 71 | 44 |
| 400 fork and exec | 62 | 108 | 65 |
| The same in 4 shells at once | 78 | 181 | 71 |
| Start Python 10 times | 80 | 83 | 85 |
| 20,000 pipe round trips | 201 | 205 | 356 |

Lustre in one VM with 2 MDTs and 4 OSTs, its debug log off:

| | 64K | 4K |
|---|---|---|
| Write 512 MB | 140 | 250 |
| Read it back | 50 | 90 |
| Create 3000 files | 190 | 320 |
| Untar /etc | 450 | 640 |

The write times vary by a factor of 3 on both. Now and then a write or an
untar stalls for 3 to 11 s, in either guest and without the module too. The
one that was looked at waited for an OST with little space left.

The 4K guest uses Apple's GIC, which makes waking another vCPU slower than
QEMU's does. Lustre in one VM is mostly such wakeups, so that is probably
why 64K comes out ahead there.

`rocky10-64k` against `rocky10-16k`, measured the same way (3 runs for
Lustre), both on 6.12 kernels of RHEL 10.2:

| | 64K | 64K, no module | 16K |
|---|---|---|---|
| Shell loop, 1,000,000 rounds | 707 | 699 | 704 |
| Compile a small C program | 103 | 108 | 105 |
| 400 forks | 43 | 78 | 39 |
| 400 fork and exec | 69 | 121 | 62 |
| The same in 4 shells at once | 77 | 184 | 61 |
| Start Python 10 times | 94 | 101 | 101 |
| 20,000 pipe round trips | 127 | 104 | 237 |
| Lustre: create 3000 files | 200 | | 300 |
| Lustre: untar /etc | 650 | | 740 |

### Fewer faults on files

At a fault on a file, Linux also maps the pages around it that are in the
page cache, 64 KB in all. That is 16 pages of 4K, but only one of 64K, so
a 64K kernel does without. ltvm sets `fault_around_bytes` to 1 MB in these
guests at create and start, which is 16 pages again. On a quiet Mac 600
forks went from 117 to 94 ms; on a busy one starting processes got 11 to
16% faster.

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
- `--kdump` is untested here.
- With the module, kernel code that reads user memory with page faults off
  (`copy_from_user_nofault`, as BPF and perf use) can fail although the
  page is there, when nothing has touched it since its entry was emptied.
  Such code has to expect that anyway.
- A 64K kernel's page tables are 64 KB each and wait for RCU before they
  are freed. A program that does nothing but fork, 20,000 times a second,
  can have 1 GB of them waiting. That was so before, but it could not fork
  that fast.

- Do not restore a memory snapshot of such a guest with QEMU 11.2.0-3 if
  -4 or later saved it. The module in it would take the old QEMU's tables
  for its own data, and ltvm cannot tell the two apart by their version.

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

[tests/e2e/hvf_64k_race.c](../tests/e2e/hvf_64k_race.c) goes after the
module: more threads than CPUs read and write a few pages while others
remap them, protect them, throw them away and share them with forked
processes. Every value is a counter, so an old translation shows:

```bash
gcc -O2 -pthread -o race hvf_64k_race.c && ./race 5
```

On a 6.12 kernel its first two tests count millions of faults, where 5.14
has thousands. That is the kernel: a 16K guest has them too.

The races are nanoseconds wide, so passing once says little. Two changes
for a test build make them common: random pauses of up to 10 us between
the steps of `fill()`, `drop()` and `link_table()`, and only 400 free
tables in QEMU instead of 4096 (`hvf_shadow_64k_init()`), so that it takes
tables away all the time. Then break something on purpose, to see that the
tests notice. They found a missing flush, a fill without its check and a
number used twice. They did not find a missing check of `flushing`,
`emptying` or `gen`: those take two or three rare events on one page, and
rest on the reasoning above.

[tests/e2e/hvf_64k_restore.c](../tests/e2e/hvf_64k_restore.c) is for
snapshots: save and restore the guest while it runs. It found a flush that
was left out on a vCPU that had no table yet, which went wrong after every
second restore. None of the other tests noticed.

After a change, also try `rmmod` and `modprobe` in a loop, a CPU offline
and online, and `kexec` while the tests run.
