// SPDX-License-Identifier: GPL-2.0
/* Idle time skipping for a single test guest: x86 under KVM or Hyper-V,
 * arm64 under any hypervisor that gives it the architected timer.
 */
#include <linux/blk-mq.h>
#include <linux/clocksource.h>
#include <linux/context_tracking_state.h>
#include <linux/hashtable.h>
#include <linux/hrtimer.h>
#if __has_include(<linux/hrtimer_bases.h>)
#include <linux/hrtimer_bases.h>
#endif
#include <linux/interrupt.h>
#include <linux/kprobes.h>
#include <linux/llist.h>
#include <linux/math64.h>
#include <linux/module.h>
#include <linux/netdevice.h>
#include <linux/tracepoint.h>
#include <net/ipv6.h>
#include <net/addrconf.h>
#include <net/route.h>
#include <net/sock.h>
#ifdef CONFIG_X86
#include <asm/apic.h>
#include <asm/cpufeature.h>
#include <asm/irq_vectors.h>
#if __has_include(<asm/cpuid/api.h>)
#include <asm/cpuid/api.h>
#define hypervisor_cpuid_base cpuid_base_hypervisor
#else
#include <asm/cpuid.h>
#endif
#include <asm/kvm_para.h>
#include <asm/msr.h>

#ifndef rdmsrl
#define rdmsrl(msr, val) rdmsrq(msr, val)
#define wrmsrl(msr, val) wrmsrq(msr, val)
#endif
#endif /* CONFIG_X86 */

static struct clocksource *base;
static ktime_t (*next_event)(void);
static unsigned int (*iowait)(void);
static unsigned int (*running)(void);
#if !defined(CT_RCU_WATCHING) && !defined(RCU_DYNTICKS_IDX)
#define LTVM_LEGACY_RCU_IDLE
static bool (*rcu_idle)(int cpu);
#endif

static DEFINE_RAW_SPINLOCK(idle_lock);
static struct llist_head __percpu *call_queue;
static struct llist_head __percpu *irq_work_queue;
static cpumask_t halted, pending_work;
static DEFINE_PER_CPU(ktime_t, deadline);
static DEFINE_PER_CPU(cpumask_t, stale_cpus);
static unsigned long vetoes, nudges;
static unsigned long jumps, skipped_ns, longest_ns, packets;
static unsigned long allowed, lease_end;
static unsigned int external_connects;
static bool selected;
#ifdef CONFIG_X86
static char *base_clock = "kvm-clock";
static unsigned int ns_per_cycle = 1;
static int timer_vector = LOCAL_TIMER_VECTOR;

static u64 real_ns(void)
{
	return base->read(base) * ns_per_cycle;
}

/* The timer vector stays pending through the local STI and HLT. */
static void raise_timers(void)
{
	apic->send_IPI_all(timer_vector);
}

static void wake_cpus(const struct cpumask *mask)
{
	apic->send_IPI_mask(mask, RESCHEDULE_VECTOR);
}
#else
static char *base_clock = "arch_sys_counter";
static void (*timer_broadcast)(const struct cpumask *mask);

static u64 real_ns(void)
{
	return mul_u64_u32_shr(base->read(base), base->mult, base->shift);
}

/*
 * The architected timer's own interrupt cannot be raised by software, and
 * its handler ignores one that comes before the programmed time.  The
 * kernel's timer broadcast IPI runs the same event handler on its target.
 * It stays pending through the local WFI.
 */
static void raise_timers(void)
{
	timer_broadcast(cpu_online_mask);
}

static void wake_cpus(const struct cpumask *mask)
{
	timer_broadcast(mask);
}
#endif

enum wall_reason {
	WALL_BUSY,
	WALL_JUMP,
	WALL_SOCKET,
	WALL_PACKET,
	WALL_LEASE,
	WALL_CONNECTING,
	WALL_OVERFLOW,
	WALL_REFRESH,
	WALL_RUNNABLE,
	WALL_IOWAIT,
	WALL_BLOCK,
	WALL_INTERRUPT,
	WALL_STALE,
	WALL_NO_EVENT,
	WALL_SHORT,
	WALL_BUDGET,
	WALL_REASONS,
};

static const char * const wall_names[WALL_REASONS] = {
	[WALL_BUSY] = "busy",
	[WALL_JUMP] = "jump_to_idle_hook",
	[WALL_SOCKET] = "socket",
	[WALL_PACKET] = "packet",
	[WALL_LEASE] = "lease",
	[WALL_CONNECTING] = "connecting",
	[WALL_OVERFLOW] = "overflow",
	[WALL_REFRESH] = "refresh",
	[WALL_RUNNABLE] = "runnable",
	[WALL_IOWAIT] = "iowait",
	[WALL_BLOCK] = "block",
	[WALL_INTERRUPT] = "interrupt",
	[WALL_STALE] = "stale",
	[WALL_NO_EVENT] = "no_event",
	[WALL_SHORT] = "short",
	[WALL_BUDGET] = "budget",
};

static cpumask_t in_idle;
static u64 wall_ns[WALL_REASONS], wall_last, idle_lock_cpu_ns;
static enum wall_reason wall_reason, no_grant = WALL_LEASE;

static void wall_update(u64 now, enum wall_reason reason)
{
	if (wall_last && now >= wall_last)
		wall_ns[wall_reason] += now - wall_last;
	wall_last = now;
	wall_reason = reason;
}

static int wall_get(char *buf, const struct kernel_param *kp)
{
	u64 ns[WALL_REASONS], lock_ns;
	unsigned long flags;
	int i, len = 0;

	raw_spin_lock_irqsave(&idle_lock, flags);
	memcpy(ns, wall_ns, sizeof(ns));
	lock_ns = idle_lock_cpu_ns;
	raw_spin_unlock_irqrestore(&idle_lock, flags);
	for (i = 0; i < WALL_REASONS; i++)
		len += sysfs_emit_at(buf, len, "%s %llu\n", wall_names[i], ns[i]);
	return len + sysfs_emit_at(buf, len, "idle_lock_cpu_ns %llu\n", lock_ns);
}

static const struct kernel_param_ops wall_ops = { .get = wall_get };
module_param_cb(wall_ns, &wall_ops, NULL, 0444);

module_param(jumps, ulong, 0444);
module_param(skipped_ns, ulong, 0444);
module_param(longest_ns, ulong, 0444);
module_param(packets, ulong, 0444);
module_param(vetoes, ulong, 0444);
module_param(nudges, ulong, 0444);
module_param(base_clock, charp, 0);

static u64 clock_read(struct clocksource *cs)
{
	unsigned long before;
	u64 now;

	/* Also safe from NMI readers interrupting the offset writer. */
	do {
		before = smp_load_acquire(&skipped_ns);
		now = real_ns();
		smp_rmb();
	} while (before != READ_ONCE(skipped_ns));
	return now + before;
}

static int clock_enable(struct clocksource *cs)
{
	WRITE_ONCE(selected, true);
	return 0;
}

static void clock_disable(struct clocksource *cs)
{
	unsigned long flags;

	raw_spin_lock_irqsave(&idle_lock, flags);
	wall_update(real_ns(), WALL_BUSY);
	wall_last = 0;
	selected = false;
	lease_end = 0;
	raw_spin_unlock_irqrestore(&idle_lock, flags);
}

static struct clocksource source = {
	.name = "ltvm",
	.owner = THIS_MODULE,
	.read = clock_read,
	.enable = clock_enable,
	.disable = clock_disable,
	.rating = 1,
	.mask = CLOCKSOURCE_MASK(64),
	.flags = CLOCK_SOURCE_IS_CONTINUOUS,
};

/* Only a fresh scan of the guest's sockets can release a network hold. */
static int grant(const char *val, const struct kernel_param *kp)
{
	unsigned long flags, seq = 0;
	enum wall_reason refusal = WALL_LEASE;
	int rc = 0;

	if (sysfs_streq(val, "socket"))
		refusal = WALL_SOCKET;
	else if (sysfs_streq(val, "packet"))
		refusal = WALL_PACKET;
	else
		rc = kstrtoul(val, 10, &seq);

	if (rc)
		return rc;
	raw_spin_lock_irqsave(&idle_lock, flags);
	no_grant = refusal;
	allowed = seq;
	lease_end = seq && selected ? real_ns() + 3 * NSEC_PER_SEC : 0;
	raw_spin_unlock_irqrestore(&idle_lock, flags);
	return 0;
}

static const struct kernel_param_ops grant_ops = { .set = grant };
module_param_cb(grant, &grant_ops, NULL, 0200);

/* Jumps stop once skipped_ns reaches skip_limit_ns. */
static unsigned long skip_limit_ns = ULONG_MAX;
module_param(skip_limit_ns, ulong, 0444);

/* Allow this many more skipped nanoseconds from now; 0 removes the limit. */
static int budget(const char *val, const struct kernel_param *kp)
{
	unsigned long flags, ns;
	int rc = kstrtoul(val, 10, &ns);

	if (rc)
		return rc;
	raw_spin_lock_irqsave(&idle_lock, flags);
	if (!ns || ns > ULONG_MAX - skipped_ns)
		skip_limit_ns = ULONG_MAX;
	else
		skip_limit_ns = skipped_ns + ns;
	raw_spin_unlock_irqrestore(&idle_lock, flags);
	return 0;
}

static const struct kernel_param_ops budget_ops = { .set = budget };
module_param_cb(budget, &budget_ops, NULL, 0200);

static bool overflow;
module_param(overflow, bool, 0444);

static void network_activity(void)
{
	unsigned long flags;

	if (unlikely(in_nmi())) {
		WRITE_ONCE(overflow, true);
		return;
	}
	raw_spin_lock_irqsave(&idle_lock, flags);
	packets++;
	raw_spin_unlock_irqrestore(&idle_lock, flags);
}

static void packet(void *data, struct sk_buff *skb)
{
	if (skb->dev && !(skb->dev->flags & IFF_LOOPBACK))
		network_activity();
}

struct connecting {
	struct hlist_node link;
	const struct sock *sk;
};

static DEFINE_HASHTABLE(connecting, 8);

/* A connection to any of the guest's own addresses goes through lo and
 * never leaves it, even when two NICs hold the two addresses.
 */
static bool external_peer(const struct sock *sk)
{
	if (!sk->sk_dport)
		return false;
	if (sk->sk_family == AF_INET)
		return sk->sk_rcv_saddr != sk->sk_daddr &&
		       inet_addr_type(sock_net(sk), sk->sk_daddr) != RTN_LOCAL;
#if IS_ENABLED(CONFIG_IPV6)
	if (sk->sk_family == AF_INET6) {
		const struct in6_addr *peer = &sk->sk_v6_daddr;

		if (ipv6_addr_equal(&sk->sk_v6_rcv_saddr, peer))
			return false;
		if (ipv6_addr_v4mapped(peer))
			return inet_addr_type(sock_net(sk),
					      peer->s6_addr32[3]) != RTN_LOCAL;
#if IS_BUILTIN(CONFIG_IPV6)
		return !ipv6_chk_addr(sock_net(sk), peer, NULL, 0);
#else
		return true;
#endif
	}
#endif
	return false;
}

static void tcp_state(void *data, const struct sock *sk, int old, int new)
{
	struct connecting *p;
	unsigned long flags;
	bool external, tracked = false;
	bool was_connecting = old == TCP_SYN_SENT || old == TCP_SYN_RECV;
	bool is_connecting = new == TCP_SYN_SENT || new == TCP_SYN_RECV;

	if (sk->sk_protocol != IPPROTO_TCP)
		return;
	if (unlikely(in_nmi())) {
		WRITE_ONCE(overflow, true);
		return;
	}
	external = external_peer(sk);
	raw_spin_lock_irqsave(&idle_lock, flags);
	hash_for_each_possible(connecting, p, link, (unsigned long)sk) {
		if (p->sk == sk) {
			tracked = true;
			break;
		}
	}
	if (external || tracked)
		packets++;
	if (is_connecting && external && !tracked) {
		p = kmalloc(sizeof(*p), GFP_ATOMIC | __GFP_NOWARN);
		if (p) {
			p->sk = sk;
			hash_add(connecting, &p->link, (unsigned long)sk);
			external_connects++;
		} else {
			WRITE_ONCE(overflow, true);
		}
	} else if (was_connecting && !is_connecting && tracked) {
		hash_del(&p->link);
		kfree(p);
		external_connects--;
	}
	raw_spin_unlock_irqrestore(&idle_lock, flags);
}

/* Reissue of a requeued request must not take another reference. */
struct pending {
	struct hlist_node link;
	struct request *rq;
};

static DEFINE_HASHTABLE(requests, 10);
static DEFINE_SPINLOCK(rq_lock);
static atomic_t inflight;

static void submit(void *data, struct request *rq)
{
	struct pending *p;
	unsigned long flags;

	if (unlikely(in_nmi())) {
		WRITE_ONCE(overflow, true);
		return;
	}
	spin_lock_irqsave(&rq_lock, flags);
	hash_for_each_possible(requests, p, link, (unsigned long)rq)
		if (p->rq == rq)
			goto out;
	atomic_inc(&inflight);
	p = kmalloc(sizeof(*p), GFP_ATOMIC | __GFP_NOWARN);
	if (!p) {
		/* Leave the count elevated for the rest of this run. */
		WRITE_ONCE(overflow, true);
		goto out;
	}
	p->rq = rq;
	hash_add(requests, &p->link, (unsigned long)rq);
out:
	spin_unlock_irqrestore(&rq_lock, flags);
}

static void retire(void *data, struct request *rq)
{
	struct pending *p;
	unsigned long flags;

	if (unlikely(in_nmi())) {
		WRITE_ONCE(overflow, true);
		return;
	}
	spin_lock_irqsave(&rq_lock, flags);
	hash_for_each_possible(requests, p, link, (unsigned long)rq) {
		if (p->rq == rq) {
			hash_del(&p->link);
			kfree(p);
			atomic_dec(&inflight);
			break;
		}
	}
	spin_unlock_irqrestore(&rq_lock, flags);
}

static void finish(void *data, struct request *rq, blk_status_t error,
		   unsigned int bytes)
{
	if (bytes >= blk_rq_bytes(rq))
		retire(data, rq);
}

#ifdef CONFIG_KVM_GUEST
/*
 * The tasks asleep until the host has read a page of the guest's RAM back,
 * from its swap or a file: async_pf_sleepers of arch/x86/kernel/kvm.c.  The
 * guest sees no I/O of it, only a CPU with nothing to do.
 */
#define PAGE_WAIT_BUCKETS 256

static struct page_waits {
	raw_spinlock_t lock;
	struct hlist_head list;
} *page_waits;

static bool host_reads_page(void)
{
	int i;

	for (i = 0; i < PAGE_WAIT_BUCKETS; i++)
		if (!hlist_empty(&page_waits[i].list))
			return true;
	return false;
}
#else
static bool host_reads_page(void) { return false; }
#endif

/* IRQ work can trace an IPI from an NMI, even inside advance(). */
static void activity(unsigned int cpu)
{
	if (cpu != raw_smp_processor_id() || cpumask_test_cpu(cpu, &halted))
		cpumask_set_cpu(cpu, &pending_work);
}

static void timer_armed(void *data, struct timer_list *timer, unsigned long expiry)
{
	activity(timer->flags & TIMER_CPUMASK);
}

static void hrtimer_armed(void *data, struct hrtimer *timer, enum hrtimer_mode mode)
{
	activity(timer->base->cpu_base->cpu);
}

static void ipi_cpu(void *data, unsigned int cpu, unsigned long site, void *fn)
{
	cpumask_set_cpu(cpu, &pending_work);
}

static void ipi_mask(void *data, const struct cpumask *mask, unsigned long site,
		     void *fn)
{
	unsigned int cpu;

	for_each_cpu(cpu, mask)
		cpumask_set_cpu(cpu, &pending_work);
}

#ifdef CONFIG_X86
static void vector_entry(void *data, int vector)
{
	cpumask_set_cpu(raw_smp_processor_id(), &pending_work);
}
#else
static void ipi_raised(void *data, const struct cpumask *mask, const char *reason)
{
	ipi_mask(data, mask, 0, NULL);
}

/*
 * Newer kernels handle the interrupt that ended a WFI after the idle exit
 * tracepoint, which is what clears the flag, so only a halted CPU sets it.
 */
static void ipi_entered(void *data, const char *reason)
{
	activity(raw_smp_processor_id());
}
#endif

static void irq_entry(void *data, int irq, struct irqaction *action)
{
	activity(raw_smp_processor_id());
}

static void softirq_entry(void *data, unsigned int vec)
{
	activity(raw_smp_processor_id());
}

static bool cpu_rcu_watching(int cpu)
{
#ifdef CT_RCU_WATCHING
	return ct_rcu_watching_cpu_acquire(cpu) & CT_RCU_WATCHING;
#elif defined(RCU_DYNTICKS_IDX)
	return ct_dynticks_cpu_acquire(cpu) & RCU_DYNTICKS_IDX;
#else
	return !rcu_idle(cpu);
#endif
}

static enum wall_reason advance(unsigned int cpu, struct cpumask *stale)
{
	ktime_t first = KTIME_MAX;
	s64 delta;
	int c;

	if (!cpumask_equal(&in_idle, cpu_online_mask))
		return WALL_BUSY;
	if (skipped_ns >= skip_limit_ns)
		return WALL_BUDGET;
	if (!lease_end)
		return no_grant;
	if (allowed != packets)
		return external_connects ? WALL_CONNECTING : WALL_PACKET;
	if (real_ns() >= lease_end)
		return WALL_LEASE;
	if (READ_ONCE(overflow))
		return WALL_OVERFLOW;
	if (external_connects)
		return WALL_CONNECTING;
	if (!cpumask_equal(&halted, cpu_online_mask))
		return WALL_REFRESH;
	if (need_resched() || running())
		return WALL_RUNNABLE;
	if (iowait())
		return WALL_IOWAIT;
	if (atomic_read(&inflight))
		return WALL_BLOCK;
	if (host_reads_page())
		return WALL_IOWAIT;

	/*
	 * An interrupt that finishes I/O between these checks must show up in
	 * one of them, so read the counts above before the CPUs' states.
	 */
	smp_rmb();
	for_each_online_cpu(c) {
		/* An interrupt can run before the idle exit tracepoint. */
		if (c != cpu && cpu_rcu_watching(c))
			return WALL_INTERRUPT;
	}
	for_each_online_cpu(c) {
		/* Another interrupt can end idle before the wake IPI arrives. */
		if (cpumask_test_cpu(c, &pending_work) ||
		    !llist_empty(per_cpu_ptr(call_queue, c)) ||
		    !llist_empty(per_cpu_ptr(irq_work_queue, c)))
			cpumask_set_cpu(c, stale);
		first = min(first, per_cpu(deadline, c));
	}
	if (!cpumask_empty(stale)) {
		cpumask_andnot(&halted, &halted, stale);
		vetoes++;
		nudges += cpumask_weight(stale);
		return WALL_STALE;
	}
	if (running() || need_resched())
		return WALL_RUNNABLE;
	if (first == KTIME_MAX)
		return WALL_NO_EVENT;

	delta = first - ktime_get();
	if (delta < 100 * NSEC_PER_USEC)
		return WALL_SHORT;
	delta = min_t(s64, delta, NSEC_PER_SEC);
	delta = min_t(u64, delta, skip_limit_ns - skipped_ns);
	smp_store_release(&skipped_ns, skipped_ns + delta);
	longest_ns = max_t(unsigned long, longest_ns, delta);
	jumps++;
	cpumask_clear(&halted);
	return WALL_JUMP;
}

static void idle(void *data, unsigned int state, unsigned int cpu)
{
	struct cpumask *stale = per_cpu_ptr(&stale_cpus, cpu);
	unsigned long flags;
	u64 before = READ_ONCE(selected) ? real_ns() : 0;
	u64 now;
	enum wall_reason reason = WALL_BUSY;

	raw_spin_lock_irqsave(&idle_lock, flags);
	now = selected ? real_ns() : 0;
	if (before && now >= before)
		idle_lock_cpu_ns += now - before;
	if (state == (unsigned int)-1 || !state)
		cpumask_clear_cpu(cpu, &in_idle);
	else
		cpumask_set_cpu(cpu, &in_idle);
	if (state == (unsigned int)-1)
		cpumask_clear_cpu(cpu, &pending_work);
	if (state == (unsigned int)-1 || !state || need_resched() ||
	    !llist_empty(per_cpu_ptr(call_queue, cpu)) ||
	    !llist_empty(per_cpu_ptr(irq_work_queue, cpu))) {
		cpumask_clear_cpu(cpu, &halted);
		if (cpumask_equal(&in_idle, cpu_online_mask))
			reason = need_resched() ? WALL_RUNNABLE : WALL_REFRESH;
		if (now)
			wall_update(now, reason);
		raw_spin_unlock_irqrestore(&idle_lock, flags);
		return;
	}
	per_cpu(deadline, cpu) = next_event();
	cpumask_set_cpu(cpu, &halted);
	cpumask_clear(stale);
	reason = advance(cpu, stale);
	if (now)
		wall_update(now, reason);
	raw_spin_unlock_irqrestore(&idle_lock, flags);

	if (reason == WALL_JUMP)
		raise_timers();
	else if (!cpumask_empty(stale))
		wake_cpus(stale);
}

static struct hook {
	const char *name;
	void *probe;
	struct tracepoint *tp;
	bool optional;
} hooks[] = {
	{ "block_rq_complete", finish },
	{ "block_rq_merge", retire },
	{ "block_rq_insert", submit },
	{ "block_rq_issue", submit },
	{ "net_dev_queue", packet },
	{ "netif_receive_skb", packet },
	{ "timer_start", timer_armed },
	{ "hrtimer_start", hrtimer_armed },
	{ "inet_sock_set_state", tcp_state },
	{ "irq_handler_entry", irq_entry },
	{ "softirq_entry", softirq_entry },
#ifdef CONFIG_X86
	{ "call_function_entry", vector_entry, NULL, true },
	{ "call_function_single_entry", vector_entry, NULL, true },
	{ "reschedule_entry", vector_entry, NULL, true },
	{ "irq_work_entry", vector_entry, NULL, true },
	{ "ipi_send_cpu", ipi_cpu },
	{ "ipi_send_cpumask", ipi_mask },
#else
	/* Every IPI passes ipi_raise. */
	{ "ipi_raise", ipi_raised },
	{ "ipi_entry", ipi_entered },
	{ "ipi_send_cpu", ipi_cpu, NULL, true },
	{ "ipi_send_cpumask", ipi_mask, NULL, true },
#endif
	{ "cpu_idle", idle },
};

static void find_hook(struct tracepoint *tp, void *unused)
{
	int i;

	for (i = 0; i < ARRAY_SIZE(hooks); i++)
		if (!strcmp(hooks[i].name, tp->name))
			hooks[i].tp = tp;
}

static void unhook(int count)
{
	struct pending *p;
	struct hlist_node *tmp;
	int bkt;

	while (count--) {
		struct hook *h = &hooks[count];

		if (h->tp)
			tracepoint_probe_unregister(h->tp, h->probe, NULL);
	}
	tracepoint_synchronize_unregister();
	hash_for_each_safe(requests, bkt, tmp, p, link) {
		hash_del(&p->link);
		kfree(p);
	}
	{
		struct connecting *conn;

		hash_for_each_safe(connecting, bkt, tmp, conn, link) {
			hash_del(&conn->link);
			kfree(conn);
		}
	}
}

#ifdef CONFIG_X86
static DEFINE_PER_CPU(u64, saved_poll_control);
static bool poll_control;

static bool host_has_poll_control(void)
{
	u32 leaf = hypervisor_cpuid_base(KVM_SIGNATURE, 1);

	return leaf && (cpuid_eax(leaf | KVM_CPUID_FEATURES) &
			BIT(KVM_FEATURE_POLL_CONTROL));
}

static void disable_host_haltpoll(void *unused)
{
	u64 control;

	rdmsrl(MSR_KVM_POLL_CONTROL, control);
	this_cpu_write(saved_poll_control, control);
	wrmsrl(MSR_KVM_POLL_CONTROL, 0);
}

static void restore_host_haltpoll(void *unused)
{
	wrmsrl(MSR_KVM_POLL_CONTROL, this_cpu_read(saved_poll_control));
}

static void host_haltpoll_off(void)
{
	poll_control = host_has_poll_control();
	if (poll_control)
		on_each_cpu(disable_host_haltpoll, NULL, 1);
}

static void host_haltpoll_restore(void)
{
	if (poll_control)
		on_each_cpu(restore_host_haltpoll, NULL, 1);
}

static int __init find_base(unsigned long (*lookup)(const char *))
{
	if (!strcmp(base_clock, "kvm-clock")) {
		base = (void *)lookup("kvm_clock");
#ifdef HYPERV_STIMER0_VECTOR
	} else if (!strcmp(base_clock, "hyperv_clocksource_tsc_page")) {
		void (**handler)(void) = (void *)lookup("hv_stimer0_handler");

		/* Set only while the synthetic timer has its own vector. */
		if (!handler || !READ_ONCE(*handler)) {
			pr_err("ltvm_timewarp: no direct Hyper-V timer interrupt\n");
			return -EOPNOTSUPP;
		}
		base = (void *)lookup("hyperv_cs_tsc");
		ns_per_cycle = 100;
		timer_vector = HYPERV_STIMER0_VECTOR;
#endif
	}
	return 0;
}
#else
static void host_haltpoll_off(void) { }
static void host_haltpoll_restore(void) { }

static int __init find_base(unsigned long (*lookup)(const char *))
{
	base = (void *)lookup("clocksource_counter");
	timer_broadcast = (void *)lookup("tick_broadcast");
	return timer_broadcast ? 0 : -ENODEV;
}
#endif

static int __init clock_init(void)
{
	struct kprobe kp = { .symbol_name = "kallsyms_lookup_name" };
	unsigned long (*lookup)(const char *);
	int i, rc;

#ifdef X86_FEATURE_IBT
	if (cpu_feature_enabled(X86_FEATURE_IBT)) {
		pr_err("ltvm_timewarp: kernel IBT is enabled, boot with ibt=off\n");
		return -EOPNOTSUPP;
	}
#endif
	rc = register_kprobe(&kp);
	if (rc)
		return rc;
	lookup = (void *)kp.addr;
	unregister_kprobe(&kp);
#ifdef LTVM_LEGACY_RCU_IDLE
	rcu_idle = (void *)lookup("rcu_is_idle_cpu");
	if (!rcu_idle) {
		pr_err("ltvm_timewarp: kernel lacks a cross-CPU RCU idle query\n");
		return -ENODEV;
	}
#endif
	rc = find_base(lookup);
	if (rc)
		return rc;
	next_event = (void *)lookup("tick_nohz_get_next_hrtimer");
	iowait = (void *)lookup("nr_iowait");
	running = (void *)lookup("nr_running");
	call_queue = (typeof(call_queue))lookup("call_single_queue");
	irq_work_queue = (typeof(irq_work_queue))lookup("raised_list");
#ifdef CONFIG_KVM_GUEST
	page_waits = (typeof(page_waits))lookup("async_pf_sleepers");
	if (!page_waits) {
		pr_err("ltvm_timewarp: cannot see waits for the host's pages\n");
		return -ENODEV;
	}
#endif
	if (!base || strcmp(base->name, base_clock) || !next_event ||
	    !iowait || !running || !call_queue || !irq_work_queue)
		return -ENODEV;

	packets = 1;
	for_each_kernel_tracepoint(find_hook, NULL);
	for (i = 0; i < ARRAY_SIZE(hooks); i++) {
		struct hook *h = &hooks[i];

		if (!h->tp && h->optional)
			continue;
		rc = h->tp ? tracepoint_probe_register(h->tp, h->probe, NULL) :
			     -ENOENT;
		if (rc)
			goto fail;
	}
	rc = clocksource_register_hz(&source, NSEC_PER_SEC);
	if (!rc) {
		host_haltpoll_off();
		return 0;
	}
fail:
	unhook(i);
	return rc;
}

static void __exit clock_exit(void)
{
	host_haltpoll_restore();
	unhook(ARRAY_SIZE(hooks));
	clocksource_unregister(&source);
}

module_init(clock_init);
module_exit(clock_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("ltvm single guest timewarp");
