// SPDX-License-Identifier: GPL-2.0
/*
 * The guest's half of ltvm's 64K page support on hosts whose CPUs have only
 * 4K and 16K pages.  QEMU runs such a guest on shadow tables with 16K pages;
 * this fills and empties the user part of them, so that page faults, copy on
 * write and context switches need fewer exits, or none.
 *
 * A level 3 shadow entry is valid, poison (valid, but the access exits to
 * QEMU) or invalid: bit 0 clear, and a number that is never used twice.  An
 * entry may only be filled by cmpxchg from an invalid value that was read
 * before the guest's own PTE.  Whoever changes that PTE replaces the entry
 * afterwards, so a fill from the old PTE fails.
 */
#define pr_fmt(fmt) KBUILD_MODNAME ": " fmt

#include <linux/cpuhotplug.h>
#include <linux/delay.h>
#include <linux/ftrace.h>
#include <linux/io.h>
#include <linux/kprobes.h>
#include <linux/ktime.h>
#include <linux/mm.h>
#include <linux/mm_inline.h>
#include <linux/mmu_notifier.h>
#include <linux/module.h>
#include <linux/percpu.h>
#include <linux/rcupdate.h>
#include <linux/sched/mm.h>
#include <asm/mmu_context.h>
#include <asm/tlb.h>
#include <asm/tlbflush.h>
#include <asm/virt.h>

/* Another number for each layout of struct shared: see QEMU's HELPER_CALL */
#define CALL_ID		0xc6006402UL
enum { HELLO, BYE, FILL, SWITCH, NOP, FLUSH };

#define PAGES		4096	/* of 16K in the pool */
#define SLOTS		511

struct slot {
	u64 root;		/* shadow of this CPU's TTBR0, 0 for none */
	u64 ready;		/* 0 after a snapshot restore */
	u32 stashed;		/* so many of stash[] are left */
	u32 stash[24];		/* pages full of one invalid entry */
	u32 pad[3];
};

/* The start of the pool of shadow tables */
struct shared {
	u64 gen;		/* changes before a table is used again */
	u32 on;
	u32 emptying;		/* QEMU took tables away, but did not yet flush */
	/*
	 * Entries emptied, but not yet flushed: a count in the low 16 bits.
	 * The rest is new after a reset or a snapshot restore.
	 */
	atomic64_t flushing;
	u32 pad[26];
	struct slot cpu[SLOTS];
};

#define FLUSHING_COUNT	0xffff

#define DESC_TABLE	PTE_TYPE_PAGE
#define DESC_ADDR	GENMASK_ULL(47, 14)
#define DESC_ATTRS	(GENMASK_ULL(11, 2) | PTE_GP | PTE_PXN | PTE_UXN)
#define TABLE_NO_EL0	BIT_ULL(61)
#define TABLE_RDONLY	BIT_ULL(62)
#define SW_BLOCK	BIT_ULL(55)	/* L3 table filled from a guest block */
#define SW_USER		BIT_ULL(56)	/* L3 table of user addresses */

#define PARTS		4		/* shadow entries of a page */
#define AROUND		16		/* pages looked at in a fault */
#define TRIES		4

static bool fault = true, cow = true, access = true, sw = true;
module_param(fault, bool, 0644);
MODULE_PARM_DESC(fault, "Fill entries here after a page fault, not in QEMU");
module_param(cow, bool, 0644);
MODULE_PARM_DESC(cow, "Handle ptep_clear_flush()");
module_param(access, bool, 0644);
MODULE_PARM_DESC(access, "Handle ptep_set_access_flags()");
module_param(sw, bool, 0644);
MODULE_PARM_DESC(sw, "Switch address spaces with one call");

/*
 * CALLS: QEMU may have made invalid entries, so every fault has to end in a
 * fill, but by a call.  Only in FULL may the shared memory be used, and with
 * preemption off, so that synchronize_rcu() waits for it.
 */
static enum { OFF, CALLS, FULL } mode;

static struct shared *shared;
static u64 pool_pa, pool_size;

struct stats {
	u64 fills, neighbours, tables, calls, drops, fallbacks, restarts,
	    hellos, purges;
};
#define count(what)	this_cpu_inc(my->stats.what)

/*
 * Not DEFINE_PER_CPU: all modules together get 8 KB for that, and ltvm's
 * timewarp module did not fit any more with this one loaded at boot.
 */
static struct cpu_data {
	struct slot *slot;
	u64 version;
	long inside;		/* hook_fault(), which may sleep */
	struct stats stats;
} __percpu *my;

static vm_fault_t (*orig_fault)(struct vm_area_struct *vma, unsigned long addr,
				unsigned int flags, struct pt_regs *regs);
static pte_t (*orig_clear)(struct vm_area_struct *vma, unsigned long addr,
			   pte_t *ptep);
static int (*orig_access)(struct vm_area_struct *vma, unsigned long addr,
			  pte_t *ptep, pte_t entry, int dirty);
static void (*orig_switch)(phys_addr_t pgd_phys, struct mm_struct *mm);

/* Calls to QEMU */

struct result {
	u64 x1, x2, x3;
};

static notrace bool call(u64 op, u64 arg2, u64 arg3, struct result *res)
{
	register u64 x0 asm("x0") = CALL_ID;
	register u64 x1 asm("x1") = op;
	register u64 x2 asm("x2") = arg2;
	register u64 x3 asm("x3") = arg3;

	asm volatile("hvc #0" : "+r" (x0), "+r" (x1), "+r" (x2), "+r" (x3)
		     : : "memory");
	if (res)
		*res = (struct result){ x1, x2, x3 };
	return x0 == 1;
}

static notrace struct slot *say_hello(void)
{
	struct slot *slot = NULL;
	struct result res;

	count(hellos);
	if (call(HELLO, 0, 0, &res) && res.x1 == pool_pa &&
	    res.x2 == pool_size && res.x3 < SLOTS)
		slot = &shared->cpu[res.x3];
	__this_cpu_write(my->slot, slot);
	return slot;
}

/* This CPU's slot, if the shadow tables may be used.  Preemption is off. */
static notrace struct slot *live(void)
{
	struct slot *slot;

	if (READ_ONCE(mode) != FULL)
		return NULL;
	slot = __this_cpu_read(my->slot);
	if (likely(slot && READ_ONCE(shared->on) && READ_ONCE(slot->ready)))
		return slot;
	return say_hello();
}

/* Shadow tables */

static notrace u64 new_invalid(void)
{
	return ((u64)(smp_processor_id() + 1) << 48 |
		this_cpu_inc_return(my->version)) << 1;
}

static notrace bool in_pool(u64 desc)
{
	return (desc & DESC_TABLE) == DESC_TABLE &&
	       (desc & DESC_ADDR) - pool_pa < pool_size;
}

static notrace bool is_poison(u64 desc)
{
	return (desc & PTE_VALID) && (desc & DESC_ADDR) >= pool_pa + pool_size;
}

enum walk { FOUND, MISSING, EXITS, ODD };

/*
 * Find the first level 3 entry for @va.  MISSING: there is no table yet, and
 * @entry, which was @was, is where one goes; it covers 1 << @shift.
 * EXITS: there is none, and an access will exit.  ODD: not a table for user
 * pages, or not a table at all, or this CPU does not know: others may have
 * entries for an address space whose root it did not get.
 */
static notrace enum walk shadow_walk(struct slot *slot, u64 va, u64 **entry,
				     u64 *was, int *at)
{
	u64 desc = READ_ONCE(slot->root);
	int shift;

	if (!desc)
		return ODD;
	desc = (desc & DESC_ADDR) | DESC_TABLE;
	for (shift = 47; ; shift -= 11) {
		u64 *table;

		if (!in_pool(desc))
			return is_poison(desc) ? EXITS : ODD;
		table = (void *)shared + ((desc & DESC_ADDR) - pool_pa);
		*entry = &table[(va >> shift) & (shift == 47 ? 1 : 2047)];
		if (shift == 14)
			break;
		desc = READ_ONCE(**entry);
		if (!(desc & PTE_VALID)) {
			*was = desc;
			*at = shift;
			return MISSING;
		}
	}
	return (desc & (SW_USER | SW_BLOCK)) == SW_USER ? FOUND : ODD;
}

/*
 * Whether what was read since @gen came from tables still in use.  A restore
 * from a snapshot, after which there are other tables, clears ready.
 */
static notrace bool unchanged(struct slot *slot, u64 gen)
{
	smp_rmb();	/* what was read, before gen */
	return READ_ONCE(shared->gen) == gen && READ_ONCE(slot->ready);
}

/* Guest tables */

/*
 * The guest's level 3 table for @va.  *@above gets the descriptors that led
 * there, or without a table the one where it ended.  Each is read once, as
 * they may change.
 */
static notrace pte_t *guest_table(struct mm_struct *mm, u64 va, u64 *above)
{
	pud_t pud = READ_ONCE(*pud_offset(p4d_offset(pgd_offset(mm, va), va),
					  va));
	pmd_t pmd;

	*above = pud_val(pud);
	if ((pud_val(pud) & DESC_TABLE) != DESC_TABLE)
		return NULL;
	pmd = READ_ONCE(((pmd_t *)__va(pud_page_paddr(pud)))[pmd_index(va)]);
	if ((pmd_val(pmd) & DESC_TABLE) != DESC_TABLE) {
		*above = pmd_val(pmd);
		return NULL;
	}
	*above |= pmd_val(pmd);
	return __va(pmd_page_paddr(pmd));
}

/* The shadow of a valid PTE, 0 if it is not for a user table */
static notrace u64 shadow_desc(u64 pte, u64 above)
{
	u64 pa = pte & GENMASK_ULL(47, 16);
	u64 attrs = pte & DESC_ATTRS;

	if (above & PMD_TABLE_PXN)
		attrs |= PTE_PXN;
	if (above & PMD_TABLE_UXN)
		attrs |= PTE_UXN;
	if (above & TABLE_NO_EL0)
		attrs &= ~PTE_USER;
	if (above & TABLE_RDONLY)
		attrs |= PTE_RDONLY;

	if (pa >= pool_pa || !(attrs & PTE_NG) ||
	    (!(attrs & PTE_USER) && (attrs & (PTE_PXN | PTE_UXN)) != PTE_PXN))
		return 0;
	return pa | attrs | DESC_TABLE;
}

/*
 * Make @entry, which was @was, lead to a new table, whose entries are all
 * @inside.  NULL if that did not work.
 */
static notrace u64 *link_table(struct slot *slot, u64 *entry, u64 was,
			       bool last, u64 *inside)
{
	u32 n = READ_ONCE(slot->stashed), page;
	u64 desc;

	if (!n || n > ARRAY_SIZE(slot->stash))
		return NULL;
	page = READ_ONCE(slot->stash[n - 1]);
	if (page >= PAGES)
		return NULL;
	*inside = READ_ONCE(*(u64 *)((void *)shared + page * SZ_16K));
	/*
	 * By this QEMU knows that the page is in use, and may take it back.  So
	 * read it before, and link it after.
	 */
	smp_store_release(&slot->stashed, n - 1);

	desc = (pool_pa + page * SZ_16K) | DESC_TABLE | (last ? SW_USER : 0);
	/*
	 * Fully ordered: a drop() that does not see the table has changed the
	 * PTE before it is read for this one.
	 */
	if (cmpxchg(entry, was, desc) != was)
		return NULL;		/* the page is wasted for now */
	return (void *)shared + page * SZ_16K;
}

/*
 * Fill a new level 3 table with everything that the guest maps there.  Its
 * entries were all @was before the guest's tables are read here, all of them:
 * mremap() can move one while a fault holds no lock any more.
 */
static notrace void fill_table(u64 *table, u64 was, struct mm_struct *mm,
			       u64 va)
{
	u64 above;
	pte_t *ptes = guest_table(mm, va, &above);
	int i, j;

	if (!ptes)
		return;
	ptes += pte_index(va & ~(SZ_32M - 1));
	for (i = 0; i < SZ_32M / PAGE_SIZE; i++) {
		u64 pte = pte_val(READ_ONCE(ptes[i])), desc;

		if ((pte & (DESC_TABLE | PTE_AF)) != (DESC_TABLE | PTE_AF))
			continue;
		desc = shadow_desc(pte, above);
		if (!desc)
			continue;
		for (j = 0; j < PARTS; j++, desc += SZ_16K)
			cmpxchg_relaxed(&table[i * PARTS + j], was, desc);
		count(neighbours);
	}
}

/*
 * Fill the page at @va and those around it from the guest's table.  Returns
 * false if QEMU has to do it.  Interrupts are off, which keeps the guest's
 * tables from being freed, as in get_user_pages_fast().
 */
static notrace bool fill(struct slot *slot, struct mm_struct *mm, u64 va)
{
	u64 first = va & ~(AROUND * PAGE_SIZE - 1);
	u64 old[AROUND * PARTS], gen, above, *entry, was;
	int i, j, try, shift;
	bool ok = true;
	pte_t *ptes;

	for (try = 0; ; try++) {
		enum walk found;

		if (try == TRIES)
			return false;
		if (try)
			count(restarts);
again:
		gen = smp_load_acquire(&shared->gen);	/* before the walk */
		found = shadow_walk(slot, first, &entry, &was, &shift);
		for (i = 0; found == FOUND && i < ARRAY_SIZE(old); i++)
			old[i] = READ_ONCE(entry[i]);
		/* This also puts reading old[] before the guest's tables */
		if (!unchanged(slot, gen))
			continue;
		if (found == MISSING) {
			u64 *table;

			if (!guest_table(mm, va, &above))
				return !(above & PTE_VALID);
			table = link_table(slot, entry, was, shift == 25, &was);
			if (!table)
				continue;
			count(tables);
			if (shift == 25)
				fill_table(table, was, mm, va);
			goto again;
		}
		if (found != FOUND)
			return found == EXITS;
		break;
	}

	ptes = guest_table(mm, va, &above);
	if (!ptes)
		return !(above & PTE_VALID);
	ptes += pte_index(first);

	for (i = 0; i < AROUND; i++) {
		u64 *was = &old[i * PARTS], pte, desc;
		bool faulted = i == (va - first) / PAGE_SIZE, filled = false;

		if (!faulted && (was[0] & was[1] & was[2] & was[3] & PTE_VALID))
			continue;
		pte = pte_val(READ_ONCE(ptes[i]));
		if ((pte & (DESC_TABLE | PTE_AF)) != (DESC_TABLE | PTE_AF))
			continue;
		desc = shadow_desc(pte, above);
		if (!desc) {
			ok &= !faulted;
			continue;
		}
		/*
		 * Each part by itself: a CPU that stops half way must not
		 * keep others from filling the rest.  The new value depends
		 * on the PTE, so that is read first without a barrier.  A
		 * walk that misses the new entry only faults once more.
		 */
		for (j = 0; j < PARTS; j++, desc += SZ_16K) {
			if (!(was[j] & PTE_VALID))
				filled |= cmpxchg_relaxed(&entry[i * PARTS + j],
							  was[j], desc) == was[j];
			else if (faulted && was[j] != desc && !is_poison(was[j]))
				ok = false;	/* out of date, needs a flush */
		}
		if (filled && faulted)
			count(fills);
		else if (filled)
			count(neighbours);
	}
	return ok;
}

/* TLBI RVAALE1OS, the one that QEMU does not trap, for @n pages at @va */
static notrace void flush_range(u64 va, int n)
{
	u64 num = n * PARTS / 2 - 1;	/* of pairs of 16K pages, less one */

	asm volatile("sys #0, c8, c5, #7, %0" : :
		     "r" (2UL << 46 | num << 39 | (va >> 14 & GENMASK(36, 0))));
}

/*
 * Empty the entries for @n pages at @va, whose PTEs have just changed, and
 * flush them on all CPUs.  They are in the same 32 MB, and few.  Returns
 * false if that is still to be done.
 */
static notrace bool drop(u64 va, int n)
{
	u64 old[AROUND * PARTS], gen, *entry, was;
	s64 counted, now;
	bool done = false, seen;
	struct slot *slot;
	enum walk found;
	int j, try, shift;

	va &= PAGE_MASK;
	preempt_disable_notrace();
	slot = live();
	if (!slot)
		goto out;

	/* From here QEMU flushes even where it finds nothing to empty */
	counted = atomic64_inc_return(&shared->flushing);
	smp_mb();		/* that and the PTEs, before the entries */

	for (try = 0; ; try++) {
		if (try == TRIES)
			goto dec;
		if (try)
			count(restarts);
		gen = smp_load_acquire(&shared->gen);	/* before the walk */
		found = shadow_walk(slot, va, &entry, &was, &shift);
		if (found == ODD)
			goto dec;
		for (j = 0; found == FOUND && j < n * PARTS; j++)
			old[j] = READ_ONCE(entry[j]);
		if (unchanged(slot, gen))
			break;
	}

	seen = found != FOUND;
	/* Invalid and poison too: someone may be filling them from the old PTE */
	for (j = 0; found == FOUND && j < n * PARTS; j++) {
		u64 new = new_invalid(), cur;

		while ((cur = cmpxchg(&entry[j], old[j], new)) != old[j]) {
			/* Not if it is in some other table by now */
			if (!unchanged(slot, gen))
				goto reused;
			old[j] = cur;
		}
		seen |= old[j] & PTE_VALID;
	}
	if (!unchanged(slot, gen))
		goto reused;

	/* What is invalid already may still have to be flushed by another CPU */
	if (seen || (atomic64_read(&shared->flushing) & FLUSHING_COUNT) != 1) {
		dsb(ishst);
		flush_range(va, n);
		dsb(osh);	/* as far as the TLBI goes */
		isb();
	}
	/*
	 * While QEMU has yet to flush tables that it took away, a CPU can still
	 * read an old entry in one.  A TLBI that traps waits for that.
	 */
	done = !READ_ONCE(shared->emptying);
	goto dec;

reused:
	/*
	 * An entry of another address space may have looked the same.  No
	 * table shows any more that CPUs can have it cached.
	 */
	call(FLUSH, 0, 0, NULL);
dec:
	/* After a restore it is another count, without this one */
	now = atomic64_read(&shared->flushing);
	do {
		if ((now ^ counted) & ~(s64)FLUSHING_COUNT)
			break;
	} while (!atomic64_try_cmpxchg(&shared->flushing, &now, now - 1));
out:
	if (done)
		count(drops);
	else
		count(fallbacks);
	preempt_enable_notrace();
	return done;
}

/* Hooks */

static notrace void fill_after_fault(struct mm_struct *mm, u64 va)
{
	struct slot *slot;
	unsigned long flags;

	raw_local_irq_save(flags);
	slot = READ_ONCE(fault) ? live() : NULL;
	if (!slot || !fill(slot, mm, va)) {
		count(calls);
		call(FILL, va & PAGE_MASK, 0, NULL);
	}
	raw_local_irq_restore(flags);
}

static notrace vm_fault_t hook_fault(struct vm_area_struct *vma,
				     unsigned long addr, unsigned int flags,
				     struct pt_regs *regs)
{
	struct mm_struct *mm = vma->vm_mm;	/* it may be gone afterwards */
	vm_fault_t ret;

	this_cpu_inc(my->inside);
	ret = orig_fault(vma, addr, flags, regs);
	if (!(ret & (VM_FAULT_ERROR | VM_FAULT_RETRY)) && mm == current->mm &&
	    addr < TASK_SIZE_MAX)
		fill_after_fault(mm, addr);
	this_cpu_dec(my->inside);
	return ret;
}

/* Huge pages come here too, with a pointer to a PMD */
static notrace bool can_drop(struct vm_area_struct *vma, unsigned long addr,
			     pte_t *ptep)
{
	struct mm_struct *mm = vma->vm_mm;
	pte_t *ptes;
	u64 above;

	if (mm != current->mm || mm_has_notifiers(mm) || addr >= TASK_SIZE_MAX)
		return false;
	ptes = guest_table(mm, addr, &above);
	return ptes && ptep == ptes + pte_index(addr);
}

/* flush_tlb_page() calls what modules may not, for mm_has_notifiers() */
static notrace void flush_page(struct mm_struct *mm, unsigned long addr)
{
	dsb(ishst);
	__tlbi(vale1is, __TLBI_VADDR(addr, ASID(mm)));
	dsb(ish);
}

static notrace pte_t hook_clear(struct vm_area_struct *vma, unsigned long addr,
				pte_t *ptep)
{
	struct mm_struct *mm = vma->vm_mm;
	pte_t pte;

	if (!can_drop(vma, addr, ptep))
		return orig_clear(vma, addr, ptep);

	pte = ptep_get_and_clear(mm, addr, ptep);
	if (pte_accessible(mm, pte) && !drop(addr, 1))
		flush_page(mm, addr);
	return pte;
}

static notrace int hook_access(struct vm_area_struct *vma, unsigned long addr,
			       pte_t *ptep, pte_t entry, int dirty)
{
	int changed;

	if (!dirty || !can_drop(vma, addr, ptep))
		return orig_access(vma, addr, ptep, entry, dirty);

	changed = orig_access(vma, addr, ptep, entry, 0);	/* no flush */
	if (changed && !drop(addr, 1))
		flush_page(vma->vm_mm, addr);
	return changed;
}

/*
 * cpu_do_switch_mm() writes three registers that trap.  Not for the identity
 * map or the EFI tables: QEMU would give us the faults there, as for a
 * process, but the kernel does not expect any.
 */
static notrace void hook_switch(phys_addr_t pgd_phys, struct mm_struct *mm)
{
	u64 ttbr0 = phys_to_ttbr(pgd_phys), asid = ASID(mm);
	bool done;

	if (system_supports_cnp())
		ttbr0 |= TTBR_CNP_BIT;
	preempt_disable_notrace();
	done = asid && READ_ONCE(mm->map_count) && live() &&
	       call(SWITCH, ttbr0, asid, NULL);
	if (done)
		isb();
	else
		orig_switch(pgd_phys, mm);
	preempt_enable_notrace();
}

static bool purge = true;
module_param(purge, bool, 0644);
MODULE_PARM_DESC(purge, "One flush for all lazily freed vmalloc areas");

/*
 * tlb_flush(), after mprotect() and munmap().  There is one in each file that
 * uses it, and ftrace can hook none of them.
 */
static bool flush = true;
module_param(flush, bool, 0644);
MODULE_PARM_DESC(flush, "Handle small flushes by tlb_flush()");

static notrace int hook_flush(struct kprobe *kp, struct pt_regs *regs)
{
	struct mmu_gather *tlb = (void *)regs->regs[0];
	struct slot *slot;
	pte_t *ptes;
	u64 above;
	u64 start = tlb->start & PAGE_MASK, end = PAGE_ALIGN(tlb->end);

	/* QEMU may be reading a table that is to be freed */
	if (!READ_ONCE(flush) || READ_ONCE(mode) != FULL || tlb->fullmm ||
	    tlb->freed_tables || !tlb->cleared_ptes || tlb->cleared_pmds ||
	    tlb->cleared_puds || tlb->cleared_p4ds || tlb->mm != current->mm ||
	    mm_has_notifiers(tlb->mm) || start >= end || end > TASK_SIZE_MAX ||
	    end - start > AROUND * PAGE_SIZE ||
	    (start ^ (end - 1)) & ~(SZ_32M - 1UL) ||
	    !drop(start, (end - start) / PAGE_SIZE))
		return 0;
	/* After mprotect() the pages are still there: save a fault */
	ptes = guest_table(tlb->mm, start, &above);
	slot = live();
	if (ptes && slot && pte_valid(READ_ONCE(ptes[pte_index(start)])))
		fill(slot, tlb->mm, start);
	regs->pc = regs->regs[30];
	return 1;
}
NOKPROBE_SYMBOL(hook_flush);

static struct kprobe flush_probes[16];
static int nr_flush_probes;

static int __init add_flush_probe(void *data, unsigned long addr)
{
	struct kprobe *kp = &flush_probes[nr_flush_probes];

	if (nr_flush_probes == ARRAY_SIZE(flush_probes))
		return 1;
	kp->addr = (void *)addr;
	kp->pre_handler = hook_flush;
	nr_flush_probes += !register_kprobe(kp);
	return 0;
}

/* Good to have, but it works without */
static void __init add_flush_probes(void)
{
	struct kprobe kp = {
		.symbol_name = "kallsyms_on_each_match_symbol",
		.flags = KPROBE_FLAG_DISABLED,
	};
	int (*each)(int (*fn)(void *, unsigned long), const char *name,
		    void *data);

	if (register_kprobe(&kp))
		return;
	each = (void *)kp.addr;
	unregister_kprobe(&kp);
	each(add_flush_probe, "tlb_flush", NULL);
}

static struct hook {
	const char *name;
	const char *new_name;	/* in later kernels, if it has another one */
	void *to;		/* NULL: redirect() changes the arguments */
	void *orig;		/* where to keep the address of the original */
	bool *on;		/* NULL: as long as there are invalid entries */
	unsigned long addr;
} hooks[] = {
	{ "handle_mm_fault", NULL, hook_fault, &orig_fault, NULL },
	{ "ptep_clear_flush", NULL, hook_clear, &orig_clear, &cow },
	{ "ptep_set_access_flags", "__ptep_set_access_flags", hook_access,
	  &orig_access, &access },
	{ "cpu_do_switch_mm", NULL, hook_switch, &orig_switch, &sw },
	{ "__purge_vmap_area_lazy", NULL, NULL, NULL, &purge },
};

/* Kernels from 6.2 on save only the registers with arguments, not all */
#ifdef CONFIG_DYNAMIC_FTRACE_WITH_REGS
#define SAVE_REGS	FTRACE_OPS_FL_SAVE_REGS
#define SAVED(fregs)	ftrace_get_regs(fregs)
#else
#define SAVE_REGS	0
#ifdef arch_ftrace_regs
#define SAVED(fregs)	arch_ftrace_regs(fregs)
#else
#define SAVED(fregs)	(fregs)
#endif
#endif

static notrace void redirect(unsigned long ip, unsigned long parent_ip,
			     struct ftrace_ops *op, struct ftrace_regs *fregs)
{
	int i, now = READ_ONCE(mode);
	typeof(SAVED(fregs)->regs[0]) *args = SAVED(fregs)->regs;

	if (now == OFF || within_module(parent_ip, THIS_MODULE))
		return;
	for (i = 0; i < ARRAY_SIZE(hooks); i++) {
		/* The call to ftrace is the second instruction */
		if (ip != hooks[i].addr + AARCH64_INSN_SIZE)
			continue;
		if (hooks[i].on && !(now == FULL && READ_ONCE(*hooks[i].on)))
			return;
		if (hooks[i].to) {
			SAVED(fregs)->pc = (unsigned long)hooks[i].to;
		} else if (args[0] == ULONG_MAX && !args[1]) {
			/*
			 * It flushes from the lowest to the highest address
			 * that was freed, a page at a time, but all at once if
			 * that is far.  Each fork frees a stack.
			 */
			args[0] = VMALLOC_START;
			args[1] = VMALLOC_END;
			count(purges);
		}
		return;
	}
}

static struct ftrace_ops ops = {
	.func = redirect,
	.flags = SAVE_REGS | FTRACE_OPS_FL_IPMODIFY | FTRACE_OPS_FL_PERMANENT,
};

/* Parameters */

static int nop_set(const char *val, const struct kernel_param *kp)
{
	unsigned int i, n;
	ktime_t start;
	u64 ns;
	int rc = kstrtouint(val, 0, &n);

	if (rc)
		return rc;
	if (READ_ONCE(mode) == OFF)
		return -ENODEV;
	if (!n || n > 10000000)
		return -EINVAL;
	start = ktime_get();
	for (i = 0; i < n; i++)
		call(NOP, 0, 0, NULL);
	ns = ktime_to_ns(ktime_sub(ktime_get(), start));
	pr_info("%u calls, %llu ns each\n", n, ns / n);
	return 0;
}

static const struct kernel_param_ops nop_ops = { .set = nop_set };
module_param_cb(nop_loops, &nop_ops, NULL, 0200);
MODULE_PARM_DESC(nop_loops, "Time this many empty calls to QEMU");

static int stats_get(char *buf, const struct kernel_param *kp)
{
	struct stats sum = {};
	int cpu;

	/* Not started yet, or stopped */
	if (!my)
		return -ENODEV;
	for_each_possible_cpu(cpu) {
		struct stats *s = &per_cpu_ptr(my, cpu)->stats;

		sum.fills += READ_ONCE(s->fills);
		sum.neighbours += READ_ONCE(s->neighbours);
		sum.tables += READ_ONCE(s->tables);
		sum.purges += READ_ONCE(s->purges);
		sum.calls += READ_ONCE(s->calls);
		sum.drops += READ_ONCE(s->drops);
		sum.fallbacks += READ_ONCE(s->fallbacks);
		sum.restarts += READ_ONCE(s->restarts);
		sum.hellos += READ_ONCE(s->hellos);
	}
	return sysfs_emit(buf,
			  "fills %llu\nneighbour_fills %llu\ntables %llu\n"
			  "fill_calls %llu\n"
			  "drops %llu\ndrop_fallbacks %llu\nrestarts %llu\n"
			  "hellos %llu\npurges %llu\n",
			  sum.fills, sum.neighbours, sum.tables, sum.calls,
			  sum.drops, sum.fallbacks, sum.restarts, sum.hellos,
			  sum.purges);
}

static const struct kernel_param_ops stats_ops = { .get = stats_get };
module_param_cb(stats, &stats_ops, NULL, 0444);
MODULE_PARM_DESC(stats, "What was done, summed over the CPUs");

/* Start and stop */

static int cpu_online_hello(unsigned int cpu)
{
	preempt_disable();
	if (!say_hello())
		pr_warn("no answer on CPU %u\n", cpu);
	preempt_enable();
	return 0;
}

static int __init find_hooks(void)
{
	int i, rc;

	for (i = 0; i < ARRAY_SIZE(hooks); i++) {
		/* Only to look up the symbol: it is never armed */
		struct kprobe kp = {
			.symbol_name = hooks[i].name,
			.flags = KPROBE_FLAG_DISABLED,
		};

		rc = register_kprobe(&kp);
		if (rc == -ENOENT && hooks[i].new_name) {
			kp = (struct kprobe){
				.symbol_name = hooks[i].new_name,
				.flags = KPROBE_FLAG_DISABLED,
			};
			rc = register_kprobe(&kp);
		}
		if (rc && !hooks[i].to)
			continue;	/* not needed, only good to have */
		if (rc) {
			pr_err("%s not found: %d\n", hooks[i].name, rc);
			return rc;
		}
		hooks[i].addr = (unsigned long)kp.addr;
		if (hooks[i].orig)
			*(void **)hooks[i].orig = kp.addr;
		unregister_kprobe(&kp);

		rc = ftrace_set_filter_ip(&ops, hooks[i].addr, 0, !i);
		if (rc) {
			pr_err("%s cannot be hooked: %d\n", hooks[i].name, rc);
			return rc;
		}
	}
	return 0;
}

static int hp_state;

/* The parameters are still there when the module has stopped */
static void free_data(void)
{
	void __percpu *old = my;

	kernel_param_lock(THIS_MODULE);
	my = NULL;
	kernel_param_unlock(THIS_MODULE);
	free_percpu(old);
}

static void stop(void)
{
	long left;
	int cpu;

	if (hp_state > 0)
		cpuhp_remove_state_nocalls(hp_state);
	/*
	 * No HELLO after the BYE, and no drop() that still makes an invalid
	 * entry.  Until the BYE has removed them all, faults go on filling.
	 */
	WRITE_ONCE(mode, CALLS);
	synchronize_rcu();
	call(BYE, 0, 0, NULL);
	WRITE_ONCE(mode, OFF);
	while (nr_flush_probes)
		unregister_kprobe(&flush_probes[--nr_flush_probes]);
	/* This waits for the hooks that do not sleep, and for new ones */
	unregister_ftrace_function(&ops);
	for (;;) {
		left = 0;
		for_each_possible_cpu(cpu)
			left += READ_ONCE(per_cpu_ptr(my, cpu)->inside);
		if (!left)
			break;
		msleep(20);
	}
	synchronize_rcu_tasks();	/* the last instructions of hook_fault() */
	ftrace_free_filter(&ops);
	if (shared)
		memunmap(shared);
	free_data();
}

static int __init pt64k_init(void)
{
	struct result res;
	int rc;

	BUILD_BUG_ON(sizeof(struct shared) != 4 * SZ_16K);

	if (PAGE_SIZE != SZ_64K || VA_BITS != 48 ||
	    CONFIG_ARM64_PA_BITS != 48) {
		pr_err("only for 64K pages and 48 bit addresses\n");
		return -EOPNOTSUPP;
	}
	if (is_kernel_in_hyp_mode()) {
		pr_err("the kernel runs at EL2 and cannot call QEMU\n");
		return -EOPNOTSUPP;
	}
	/* User space would run on the shadow of another ASID than the kernel */
	if (arm64_kernel_unmapped_at_el0()) {
		pr_err("does not work with kpti: boot with kpti=off\n");
		return -EOPNOTSUPP;
	}

	my = alloc_percpu(struct cpu_data);
	if (!my)
		return -ENOMEM;
	rc = find_hooks();
	if (!rc)
		rc = register_ftrace_function(&ops);
	if (rc) {
		ftrace_free_filter(&ops);
		free_data();
		return rc;
	}

	/*
	 * The first HELLO lets QEMU make invalid entries, for all CPUs.  From
	 * then on a fault that nobody fills repeats for ever, so the hook has
	 * to be there before.
	 */
	WRITE_ONCE(mode, CALLS);
	rc = -ENODEV;
	if (!call(HELLO, 0, 0, &res)) {
		pr_err("this QEMU has no support for it\n");
		goto fail;
	}
	pool_pa = res.x1;
	pool_size = res.x2;
	if (!IS_ALIGNED(pool_pa, SZ_64K) || pool_size != PAGES * SZ_16K) {
		pr_err("bad pool: %#llx, size %#llx\n", pool_pa, pool_size);
		goto fail;
	}
	rc = -ENOMEM;
	shared = memremap(pool_pa, pool_size, MEMREMAP_WB);
	if (!shared)
		goto fail;
	rc = cpuhp_setup_state(CPUHP_AP_ONLINE_DYN, "ltvm/pt64k:online",
			       cpu_online_hello, NULL);
	if (rc < 0)
		goto fail;
	hp_state = rc;
	WRITE_ONCE(mode, FULL);
	add_flush_probes();
	pr_info("using %llu MB of shadow tables at %#llx\n", pool_size >> 20,
		pool_pa);
	return 0;
fail:
	stop();
	return rc;
}

static void __exit pt64k_exit(void)
{
	stop();
}

module_init(pt64k_init);
module_exit(pt64k_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Fills QEMU's 16K shadow of 64K page tables");
