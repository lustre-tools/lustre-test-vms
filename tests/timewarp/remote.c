// SPDX-License-Identifier: GPL-2.0
/* Pin insmod to CPU 1 so each timer on CPU 0 is a remote insertion. */
#include <linux/completion.h>
#include <linux/cpuidle.h>
#include <linux/ktime.h>
#include <linux/module.h>
#include <linux/timer.h>
#include <linux/tracepoint.h>
#include <asm/tsc.h>

#define TRIALS 3000

/* Hold CPU 0 on either side of the clock probe for a remote arm. */
static bool force;
module_param(force, bool, 0444);
enum phase { OFF, REQUEST, READY, ARMED, DELAY };
static int phase;
static unsigned int forced, pending;
static u64 before;
static unsigned int jumps_past;

static void request(void *unused)
{
	WRITE_ONCE(phase, REQUEST);
}

static bool wait_phase(int target)
{
	u64 end = rdtsc() + tsc_khz;

	while (smp_load_acquire(&phase) != target) {
		if (rdtsc() > end)
			return false;
		cpu_relax();
	}
	return true;
}

/* Delay in the real RCU idle section, before STI can deliver the IPI. */
static __cpuidle int delayed_idle(struct cpuidle_device *dev,
				  struct cpuidle_driver *drv, int index)
{
	if (!dev->cpu && READ_ONCE(phase) == ARMED) {
		u64 end = rdtsc() + tsc_khz / 2;

		forced++;
		smp_store_release(&phase, DELAY);
		while (rdtsc() < end)
			cpu_relax();
		WRITE_ONCE(phase, OFF);
	}
	arch_cpu_idle();
	return index;
}

static struct cpuidle_driver driver = {
	.name = "remote_test",
	.owner = THIS_MODULE,
	.state_count = 2,
	.states[1] = {
		.name = "delayed",
		.enter = delayed_idle,
		.exit_latency = 1,
		.target_residency = 1,
	},
};

/* This probe runs after ltvm on CPU 1, still before CPU 0 handles the IPI. */
static void check_jump(void *data, unsigned int state, unsigned int cpu)
{
	if (cpu == 1 && state && state != (unsigned int)-1 &&
	    READ_ONCE(phase) == DELAY && ktime_get_ns() - before > 6 * NSEC_PER_MSEC)
		jumps_past++;
}

static bool idle;
static DECLARE_COMPLETION(done);
static struct timer_list remote_timer;
static struct tracepoint *tp;
static u64 start, max_ns;
static unsigned int late, late10, wrong, early;
static unsigned long max_ticks;

static void observe(void *data, unsigned int state, unsigned int cpu)
{
	if (cpu) {
		if (force && cpu == 1 && state && state != (unsigned int)-1)
			before = ktime_get_ns();
		return;
	}
	WRITE_ONCE(idle, state && state != (unsigned int)-1);
	if (force && idle && cmpxchg(&phase, REQUEST, READY) == REQUEST &&
	    wait_phase(ARMED) && need_resched())
		pending++;
}

static void find_idle(struct tracepoint *candidate, void *unused)
{
	if (!strcmp(candidate->name, "cpu_idle"))
		tp = candidate;
}

static void fire(struct timer_list *timer)
{
	u64 elapsed = ktime_get_ns() - start;
	long ticks = jiffies - timer->expires;

	max_ns = max(elapsed, max_ns);
	if (ticks > 0)
		max_ticks = max((unsigned long)ticks, max_ticks);
	if (ticks < 0)
		early++;
	if (elapsed > 6 * NSEC_PER_MSEC)
		late++;
	if (elapsed > 10 * NSEC_PER_MSEC)
		late10++;
	if (raw_smp_processor_id())
		wrong++;
	complete(&done);
}

static int __init remote_init(void)
{
	int rc, i = 0, halted = 0;

	if (raw_smp_processor_id() != 1 || HZ != 1000)
		return -EINVAL;
	for_each_kernel_tracepoint(find_idle, NULL);
	if (!tp)
		return -ENOENT;
	if (force) {
		cpuidle_poll_state_init(&driver);
		rc = cpuidle_register(&driver, NULL);
		if (rc)
			return rc;
		rc = tracepoint_probe_register_prio(tp, check_jump, NULL, 0);
		if (rc)
			goto unregister;
	}
	rc = tracepoint_probe_register_prio(tp, observe, NULL,
					    TRACEPOINT_DEFAULT_PRIO + 1);
	if (rc)
		goto out;
	timer_setup(&remote_timer, fire, TIMER_PINNED);
	for (i = 0; i < TRIALS; i++) {
		reinit_completion(&done);
		if (force) {
			rc = smp_call_function_single(0, request, NULL, 1);
			if (rc)
				break;
			wait_phase(READY);
		}
		if (READ_ONCE(idle))
			halted++;
		start = ktime_get_ns();
		remote_timer.expires = jiffies + 3;
		add_timer_on(&remote_timer, 0);
		if (force && cmpxchg(&phase, READY, ARMED) == READY)
			wait_phase(DELAY);
		if (!wait_for_completion_timeout(&done, HZ)) {
			rc = -ETIMEDOUT;
			break;
		}
		WRITE_ONCE(phase, OFF);
		timer_delete_sync(&remote_timer);
	}
	timer_delete_sync(&remote_timer);
	tracepoint_probe_unregister(tp, observe, NULL);
out:
	if (force)
		tracepoint_probe_unregister(tp, check_jump, NULL);
	tracepoint_synchronize_unregister();
unregister:
	if (force) {
		cpuidle_unregister(&driver);
		pr_info("remote: delayed=%u need_resched=%u jumps_past_6ms=%u\n",
			forced, pending, jumps_past);
		if (!rc && (!forced || !pending))
			rc = -ENODATA;
	}
	pr_info("remote: trials=%d halted=%d wrong=%u early=%u late6=%u late10=%u max_ns=%llu max_ticks=%lu rc=%d\n",
		i, halted, wrong, early, late, late10, max_ns, max_ticks, rc);
	return rc;
}

static void __exit remote_exit(void)
{
}
module_init(remote_init);
module_exit(remote_exit);
MODULE_LICENSE("GPL");
