// SPDX-License-Identifier: GPL-2.0
/* Queue local IRQ work immediately before the clock's idle probe. */
#include <linux/cpuidle.h>
#include <linux/irq_work.h>
#include <linux/module.h>
#include <linux/percpu.h>
#include <linux/delay.h>
#include <linux/tracepoint.h>
#include <asm/tsc.h>

struct sample {
	struct irq_work work;
	atomic_t busy;
	u64 start_ns;
	u64 start_tsc;
	u64 longest_jump_ns;
	unsigned long irq_flags;
	bool irq_saved;
	unsigned int attempts;
	unsigned int jumped;
};

static DEFINE_PER_CPU(struct sample, samples);
static struct tracepoint *idle_tp;

static void finish(struct irq_work *work)
{
	struct sample *s = container_of(work, struct sample, work);
	u64 virtual_ns = ktime_get_ns() - s->start_ns;
	u64 real_ns = div64_u64((rdtsc() - s->start_tsc) * NSEC_PER_MSEC,
				  tsc_khz);

	if (virtual_ns > real_ns + 6 * NSEC_PER_MSEC) {
		s->jumped++;
		s->longest_jump_ns = max(s->longest_jump_ns,
					virtual_ns - real_ns);
	}
	atomic_set(&s->busy, 0);
}

static void before(void *data, unsigned int state, unsigned int cpu)
{
	struct sample *s;

	if (cpu != 0 || !state || state == (unsigned int)-1)
		return;
	s = this_cpu_ptr(&samples);
	if (atomic_cmpxchg(&s->busy, 0, 1))
		return;
	local_irq_save(s->irq_flags);
	s->irq_saved = true;
	s->start_ns = ktime_get_ns();
	s->start_tsc = rdtsc();
	if (irq_work_queue(&s->work))
		s->attempts++;
	else
		atomic_set(&s->busy, 0);
}

static void after(void *data, unsigned int state, unsigned int cpu)
{
	struct sample *s;

	if (cpu != 0 || !state || state == (unsigned int)-1)
		return;
	s = this_cpu_ptr(&samples);
	if (s->irq_saved) {
		s->irq_saved = false;
		local_irq_restore(s->irq_flags);
	}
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
	.name = "self_ipi_test",
	.owner = THIS_MODULE,
	.state_count = 2,
	.states[1] = {
		.name = "self_ipi",
		.enter = enter,
		.exit_latency = 1,
		.target_residency = 1,
	},
};

static int __init self_ipi_init(void)
{
	struct sample *s;
	int cpu, rc;

	for_each_possible_cpu(cpu) {
		s = per_cpu_ptr(&samples, cpu);
		init_irq_work(&s->work, finish);
		atomic_set(&s->busy, 0);
	}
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
		goto unregister_driver;
	rc = tracepoint_probe_register_prio(idle_tp, after, NULL,
					     TRACEPOINT_DEFAULT_PRIO - 1);
	if (rc)
		goto unregister_before;
	msleep(30000);

	tracepoint_probe_unregister(idle_tp, after, NULL);
unregister_before:
	tracepoint_probe_unregister(idle_tp, before, NULL);
	tracepoint_synchronize_unregister();
unregister_driver:
	cpuidle_unregister(&driver);
	for_each_possible_cpu(cpu) {
		s = per_cpu_ptr(&samples, cpu);
		irq_work_sync(&s->work);
		pr_info("self_ipi: cpu=%d attempts=%u jumped=%u longest_jump_ns=%llu\n",
			cpu, s->attempts, s->jumped, s->longest_jump_ns);
	}
	return rc;
}

static void __exit self_ipi_exit(void)
{
}

module_init(self_ipi_init);
module_exit(self_ipi_exit);
MODULE_LICENSE("GPL");
