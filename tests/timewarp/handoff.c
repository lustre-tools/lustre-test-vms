// SPDX-License-Identifier: GPL-2.0
/* Hold a call on CPU 0 between its idle trace callbacks. */
#include <linux/cpuidle.h>
#include <linux/module.h>
#include <linux/smp.h>
#include <linux/tracepoint.h>
#include <asm/tsc.h>

static unsigned long halted_addr;
module_param(halted_addr, ulong, 0400);

enum phase { OFF, REQUEST, READY, ARMED };
static int phase;
static unsigned int trials, published, resched, callbacks;
static struct tracepoint *idle_tp;
static unsigned long idle_irq_flags;

static bool wait_phase(int target)
{
	u64 end = rdtsc() + 10 * tsc_khz;

	while (smp_load_acquire(&phase) != target) {
		if (rdtsc() > end)
			return false;
		cpu_relax();
	}
	return true;
}

static void before(void *data, unsigned int state, unsigned int cpu)
{
	if (cpu != 0 || !state || state == (unsigned int)-1 ||
	    READ_ONCE(phase) != REQUEST)
		return;
	local_irq_save(idle_irq_flags);
	smp_store_release(&phase, READY);
	if (!wait_phase(ARMED)) {
		WRITE_ONCE(phase, OFF);
		local_irq_restore(idle_irq_flags);
	}
}

static void after(void *data, unsigned int state, unsigned int cpu)
{
	if (cpu != 0 || !state || state == (unsigned int)-1 ||
	    READ_ONCE(phase) != ARMED)
		return;
	if (cpumask_test_cpu(0, (const cpumask_t *)halted_addr))
		published++;
	if (need_resched())
		resched++;
	trials++;
	smp_store_release(&phase, OFF);
	local_irq_restore(idle_irq_flags);
}

static void called(void *data)
{
	callbacks++;
}

static void find_idle(struct tracepoint *tp, void *data)
{
	if (!strcmp(tp->name, "cpu_idle"))
		idle_tp = tp;
}

static __cpuidle int enter(struct cpuidle_device *dev,
			  struct cpuidle_driver *drv, int index)
{
	arch_cpu_idle();
	return index;
}

static struct cpuidle_driver driver = {
	.name = "handoff_test",
	.owner = THIS_MODULE,
	.state_count = 2,
	.states[1] = {
		.name = "handoff",
		.enter = enter,
		.exit_latency = 1,
		.target_residency = 1,
	},
};

static int __init handoff_init(void)
{
	int rc, i;

	if (raw_smp_processor_id() != 1 || !halted_addr)
		return -EINVAL;
	for_each_kernel_tracepoint(find_idle, NULL);
	if (!idle_tp)
		return -ENOENT;
	cpuidle_poll_state_init(&driver);
	rc = cpuidle_register(&driver, NULL);
	if (rc)
		return rc;
	rc = tracepoint_probe_register_prio(idle_tp, before, NULL,
					     TRACEPOINT_DEFAULT_PRIO + 1);
	if (rc)
		goto unreg_driver;
	rc = tracepoint_probe_register_prio(idle_tp, after, NULL,
					     TRACEPOINT_DEFAULT_PRIO - 1);
	if (rc)
		goto unreg_before;
	for (i = 0; i < 500; i++) {
		WRITE_ONCE(phase, REQUEST);
		if (!wait_phase(READY))
			break;
		rc = smp_call_function_single(0, called, NULL, 0);
		if (rc)
			break;
		smp_store_release(&phase, ARMED);
		if (!wait_phase(OFF))
			break;
		smp_call_function_single(0, called, NULL, 1);
	}
	WRITE_ONCE(phase, OFF);
	tracepoint_probe_unregister(idle_tp, after, NULL);
unreg_before:
	tracepoint_probe_unregister(idle_tp, before, NULL);
	tracepoint_synchronize_unregister();
unreg_driver:
	cpuidle_unregister(&driver);
	pr_info("handoff: trials=%u published_queued=%u resched=%u callbacks=%u\n",
		trials, published, resched, callbacks);
	return rc ?: (trials ? 0 : -ENODATA);
}

static void __exit handoff_exit(void)
{
}
module_init(handoff_init);
module_exit(handoff_exit);
MODULE_LICENSE("GPL");
