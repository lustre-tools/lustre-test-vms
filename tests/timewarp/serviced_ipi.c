// SPDX-License-Identifier: GPL-2.0
#include <linux/completion.h>
#include <linux/cpumask.h>
#include <linux/delay.h>
#include <linux/kthread.h>
#include <linux/module.h>
#include <linux/smp.h>
#include <linux/tracepoint.h>
#include <asm/tsc.h>

static unsigned long jumps_addr, nudges_addr, pending_addr;
module_param(jumps_addr, ulong, 0400);
module_param(nudges_addr, ulong, 0400);
module_param(pending_addr, ulong, 0400);

static DECLARE_COMPLETION(busy);
static DECLARE_COMPLETION(finished);
static bool release;
static bool armed;
static unsigned int callbacks;
static unsigned int injections;
static struct tracepoint *idle_tp;

static void find_idle(struct tracepoint *tp, void *data)
{
	if (!strcmp(tp->name, "cpu_idle"))
		idle_tp = tp;
}

static void before_idle(void *data, unsigned int state, unsigned int cpu)
{
	if (cpu != 0 || !state || state == (unsigned int)-1 ||
	    !READ_ONCE(armed))
		return;
	cpumask_set_cpu(cpu, (cpumask_t *)pending_addr);
	WRITE_ONCE(armed, false);
	injections++;
}

static int busy_cpu(void *unused)
{
	complete(&busy);
	while (!READ_ONCE(release))
		cpu_relax();
	complete(&finished);
	return 0;
}

static void serviced(void *unused)
{
	callbacks++;
}

static int __init serviced_ipi_init(void)
{
	struct task_struct *task;
	unsigned long jumps, nudges;
	unsigned long early_jumps, early_nudges;
	u64 start_ns, start_tsc, real_ns;
	int rc;

	if (raw_smp_processor_id() != 1 || !jumps_addr || !nudges_addr ||
	    !pending_addr)
		return -EINVAL;
	for_each_kernel_tracepoint(find_idle, NULL);
	if (!idle_tp)
		return -ENOENT;
	task = kthread_create(busy_cpu, NULL, "ltvm_ipi_busy");
	if (IS_ERR(task))
		return PTR_ERR(task);
	kthread_bind(task, 0);
	wake_up_process(task);
	if (!wait_for_completion_timeout(&busy, HZ)) {
		WRITE_ONCE(release, true);
		return -ETIMEDOUT;
	}
	rc = tracepoint_probe_register_prio(idle_tp, before_idle, NULL,
					     TRACEPOINT_DEFAULT_PRIO + 1);
	if (rc) {
		WRITE_ONCE(release, true);
		return rc;
	}
	rc = smp_call_function_single(0, serviced, NULL, 1);
	jumps = READ_ONCE(*(unsigned long *)jumps_addr);
	nudges = READ_ONCE(*(unsigned long *)nudges_addr);
	start_ns = ktime_get_ns();
	start_tsc = rdtsc();
	WRITE_ONCE(armed, true);
	WRITE_ONCE(release, true);
	wait_for_completion_timeout(&finished, HZ);
	usleep_range(2000, 2500);
	early_jumps = READ_ONCE(*(unsigned long *)jumps_addr) - jumps;
	early_nudges = READ_ONCE(*(unsigned long *)nudges_addr) - nudges;
	msleep(1500);
	tracepoint_probe_unregister(idle_tp, before_idle, NULL);
	tracepoint_synchronize_unregister();
	real_ns = div64_u64((rdtsc() - start_tsc) * NSEC_PER_MSEC,
			      tsc_khz);
	pr_info("serviced_ipi: callbacks=%u injections=%u early_jumps=%lu early_nudges=%lu jumps=%lu nudges=%lu virtual_ns=%llu real_ns=%llu\n",
		callbacks, injections, early_jumps, early_nudges,
		READ_ONCE(*(unsigned long *)jumps_addr) - jumps,
		READ_ONCE(*(unsigned long *)nudges_addr) - nudges,
		ktime_get_ns() - start_ns, real_ns);
	return rc;
}

static void __exit serviced_ipi_exit(void)
{
}

module_init(serviced_ipi_init);
module_exit(serviced_ipi_exit);
MODULE_LICENSE("GPL");
