// SPDX-License-Identifier: GPL-2.0
/*
 * Memory management stress for 64K-page guests under HVF, whose page
 * tables QEMU shadows (docs/HVF_64K.md).  Run it in the guest:
 *
 *	gcc -O2 -pthread -o mm hvf_64k_mm.c && ./mm [SECONDS] [TESTS]
 *
 * TESTS is some of the letters "rcdtfm".  Each test changes a mapping and
 * then checks, on every CPU at once, that all of them see the change: a
 * stale or wrong translation in any 16K quarter of any page fails it.
 */
#define _GNU_SOURCE
#include <fcntl.h>
#include <pthread.h>
#include <sched.h>
#include <setjmp.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define PG 65536UL
#define QUARTER 16384UL
#define HUGE_PG (512UL << 20)
#define MAX_CPUS 64
#define RW (PROT_READ | PROT_WRITE)
#define ANON (MAP_PRIVATE | MAP_ANONYMOUS)

#define DIE(...) do {							\
	printf("FAIL %s:%d ", __func__, __LINE__);			\
	printf(__VA_ARGS__);						\
	puts("");							\
	fflush(stdout);							\
	_exit(1);							\
} while (0)
#define MUST(x) do { if (!(x)) DIE("%s: %m", #x); } while (0)

static int ncpus, skipped;
static double seconds;

static double now(void)
{
	struct timespec t;

	clock_gettime(CLOCK_MONOTONIC, &t);
	return t.tv_sec + t.tv_nsec / 1e9;
}

static void pin(int cpu)
{
	cpu_set_t set;

	CPU_ZERO(&set);
	CPU_SET(cpu % ncpus, &set);
	MUST(!sched_setaffinity(0, sizeof(set), &set));
}

static uint64_t pattern(uint64_t gen, size_t off)
{
	return gen * 0x9e3779b97f4a7c15ull ^ off;
}

static uint64_t get(const char *p)
{
	return *(const volatile uint64_t *)p;
}

static void put(char *p, uint64_t v)
{
	*(volatile uint64_t *)p = v;
}

static void write_pattern(char *p, size_t len, uint64_t gen)
{
	for (size_t off = 0; off < len; off += 8)
		put(p + off, pattern(gen, off));
}

/* Accesses that have to fault */
static __thread sigjmp_buf fault_env;
static __thread volatile sig_atomic_t fault_wanted;

static void on_fault(int sig, siginfo_t *info, void *ctx)
{
	if (fault_wanted) {
		fault_wanted = 0;
		siglongjmp(fault_env, 1);
	}
	DIE("signal %d, address %p, code %d", sig, info->si_addr,
	    info->si_code);
}

static int faults(char *p, int write)
{
	if (sigsetjmp(fault_env, 0))
		return 1;
	fault_wanted = 1;
	atomic_signal_fence(memory_order_seq_cst);
	if (write)
		put(p, 1);
	else
		get(p);
	atomic_signal_fence(memory_order_seq_cst);
	fault_wanted = 0;
	return 0;
}

/*
 * One checker per CPU.  check_all() has each of them check the area once
 * and returns when all have.
 */
enum check { PATTERN, ZERO, WRITE_FAULTS, READ_FAULTS, READ_OR_WRITE_FAULTS };

static struct {
	char *area;
	size_t len, step;
	size_t skip;		/* where in the pattern the area starts */
	uint64_t gen;
	enum check check;
	int stop;
	unsigned long first;
	atomic_ulong round, done;
	pthread_t threads[MAX_CPUS];
} job;

static void check_area(int cpu, unsigned long round, unsigned *seed)
{
	int n = 0;

	for (size_t off = 0; off < job.len;
	     off += (off + QUARTER) % PG ? QUARTER : job.step - PG + QUARTER) {
		size_t at = off + rand_r(seed) % (QUARTER / 8) * 8;
		enum check check = job.check;
		uint64_t want = 0, got;

		if (check == READ_OR_WRITE_FAULTS)
			check = (n++ + cpu + round) % 2 ? PATTERN : WRITE_FAULTS;
		if (check == WRITE_FAULTS || check == READ_FAULTS) {
			if (!faults(job.area + at, check == WRITE_FAULTS))
				DIE("no fault: check %d round %lu cpu %d offset %#zx",
				    check, round, cpu, at);
			continue;
		}
		if (check == PATTERN)
			want = pattern(job.gen, job.skip + at);
		got = get(job.area + at);
		if (got != want)
			DIE("round %lu cpu %d offset %#zx: %#lx, not %#lx",
			    round, cpu, at, got, want);
	}
}

static void *checker(void *arg)
{
	int cpu = (long)arg;
	unsigned long round, last = job.first;
	unsigned seed = cpu + 1;

	pin(cpu);
	for (;;) {
		while ((round = atomic_load(&job.round)) == last) {
			if (job.stop)
				return NULL;
			sched_yield();
		}
		last = round;
		check_area(cpu, round, &seed);
		atomic_fetch_add(&job.done, 1);
	}
}

/* One page in every @step bytes */
static void check_steps(char *area, size_t len, size_t step, size_t skip,
			enum check check, uint64_t gen)
{
	job.area = area;
	job.len = len;
	job.step = step;
	job.skip = skip;
	job.check = check;
	job.gen = gen;
	atomic_store(&job.done, 0);
	atomic_fetch_add(&job.round, 1);
	while (atomic_load(&job.done) < ncpus)
		sched_yield();
}

static void check_all(char *area, size_t len, enum check check, uint64_t gen)
{
	check_steps(area, len, PG, 0, check, gen);
}

static void start_checkers(void)
{
	job.stop = 0;
	job.first = job.round;
	for (long i = 0; i < ncpus; i++)
		MUST(!pthread_create(&job.threads[i], NULL, checker,
				     (void *)i));
}

static void stop_checkers(void)
{
	job.stop = 1;
	for (int i = 0; i < ncpus; i++)
		pthread_join(job.threads[i], NULL);
}

static void check_read_only(char *area, size_t len, uint64_t gen)
{
	MUST(!mprotect(area, len, PROT_READ));
	check_all(area, len, WRITE_FAULTS, 0);
	check_all(area, len, PATTERN, gen);
	MUST(!mprotect(area, len, RW));
	check_all(area, len, PATTERN, gen);
	/* In a wrong page, this shows when that one is checked */
	write_pattern(area, len, gen);
}

/* The same addresses mapped to other pages, made read-only, unmapped */
static void test_remap(void)
{
	enum { FILES = 8, PAGES = 32 };
	size_t len = PAGES * PG;
	char *area = mmap(NULL, len, PROT_NONE, ANON, -1, 0);
	double end = now() + seconds;
	int fd[FILES];
	long k;

	MUST(area != MAP_FAILED);
	for (int i = 0; i < FILES; i++) {
		char *p;

		fd[i] = memfd_create("mm", 0);
		MUST(fd[i] >= 0 && !ftruncate(fd[i], len));
		p = mmap(NULL, len, RW, MAP_SHARED, fd[i], 0);
		MUST(p != MAP_FAILED);
		write_pattern(p, len, i);
		munmap(p, len);
	}
	start_checkers();
	for (k = 0; now() < end; k++) {
		int i = k % FILES, other = (k + 1) % FILES;
		size_t page = k % PAGES * PG;

		MUST(mmap(area, len, RW, MAP_SHARED | MAP_FIXED, fd[i], 0) ==
		     area);
		check_all(area, len, PATTERN, i);
		if (k % 3 == 0)
			check_read_only(area, len, i);
		if (k % 7 == 0) {
			/* One page, its neighbours left alone */
			MUST(mmap(area + page, PG, RW, MAP_SHARED | MAP_FIXED,
				  fd[other], page) != MAP_FAILED);
			check_steps(area + page, PG, PG, page, PATTERN, other);
			check_steps(area, page, PG, 0, PATTERN, i);
			check_steps(area + page + PG, len - page - PG, PG,
				    page + PG, PATTERN, i);
		}
		if (k % 5 == 0) {
			MUST(!munmap(area, len));
			check_all(area, len, READ_FAULTS, 0);
			MUST(mmap(area, len, PROT_NONE, ANON | MAP_FIXED, -1,
				  0) == area);
		}
	}
	stop_checkers();
	munmap(area, len);
	for (int i = 0; i < FILES; i++)
		close(fd[i]);
	printf("remap: %ld rounds\n", k);
}

/*
 * Read-only pages that no CPU has touched since they were mapped, one in
 * each 32M that QEMU fills at a time.  All CPUs go for them at once, some
 * reading and some writing: no write may land while an entry is made.
 */
static void test_cold(void)
{
	enum { PAGES = 32 };
	const size_t step = 32UL << 20;
	char *area = mmap(NULL, PAGES * step, PROT_NONE, ANON | MAP_NORESERVE,
			  -1, 0);
	double end = now() + seconds;
	int fd = memfd_create("mm", 0);
	char *m;
	long k;

	MUST(area != MAP_FAILED && fd >= 0 && !ftruncate(fd, PAGES * PG));
	m = mmap(NULL, PAGES * PG, RW, MAP_SHARED, fd, 0);
	MUST(m != MAP_FAILED);
	for (size_t i = 0; i < PAGES; i++)
		for (size_t off = 0; off < PG; off += 8)
			put(m + i * PG + off, pattern(7, i * step + off));
	start_checkers();
	for (k = 0; now() < end; k++) {
		for (size_t i = 0; i < PAGES; i++)
			MUST(mmap(area + i * step, PG, PROT_READ,
				  MAP_SHARED | MAP_FIXED | MAP_POPULATE, fd,
				  i * PG) != MAP_FAILED);
		check_steps(area, PAGES * step, step, 0, READ_OR_WRITE_FAULTS,
			    7);
		for (size_t i = 0; k % 16 == 0 && i < PAGES; i++)
			for (size_t off = 0; off < PG; off += 8)
				MUST(get(m + i * PG + off) ==
				     pattern(7, i * step + off));
	}
	stop_checkers();
	munmap(area, PAGES * step);
	munmap(m, PAGES * PG);
	close(fd);
	printf("cold: %ld rounds\n", k);
}

/* Discarded memory reads as zero on every CPU */
static void test_dontneed(void)
{
	size_t len = 64 * PG;
	char *area = mmap(NULL, len, RW, ANON, -1, 0);
	double end = now() + seconds;
	long k;

	MUST(area != MAP_FAILED);
	start_checkers();
	for (k = 0; now() < end; k++) {
		write_pattern(area, len, k);
		check_all(area, len, PATTERN, k);
		MUST(!madvise(area, len, MADV_DONTNEED));
		check_all(area, len, ZERO, 0);
	}
	stop_checkers();
	munmap(area, len);
	printf("discard: %ld rounds\n", k);
}

static int is_huge(void)
{
	FILE *f = fopen("/proc/self/smaps", "r");
	unsigned long kb, max = 0;
	char line[256];

	while (fgets(line, sizeof(line), f))
		if (sscanf(line, "AnonHugePages: %lu", &kb) == 1 && kb > max)
			max = kb;
	fclose(f);
	return max >= HUGE_PG >> 10;
}

/* A 512M huge page, one block in the guest's tables, split and dropped */
static void test_huge(void)
{
	size_t len = 64 * PG;
	char *map = mmap(NULL, 2 * HUGE_PG, RW, ANON | MAP_NORESERVE, -1, 0);
	char *huge = (char *)(((uintptr_t)map + HUGE_PG - 1) & -HUGE_PG);
	double end = now() + seconds;
	long k, got = 0;

	MUST(map != MAP_FAILED);
	MUST(!madvise(huge, HUGE_PG, MADV_HUGEPAGE));
	start_checkers();
	for (k = 0; now() < end || k < 2; k++) {
		char *first = huge, *middle = huge + HUGE_PG / 2;
		char *last = huge + HUGE_PG - len;
		int status;
		pid_t pid;

		put(huge, 1);
		got += is_huge();
		write_pattern(first, len, k);
		write_pattern(middle, len, k + 1);
		write_pattern(last, len, k + 2);
		check_all(first, len, PATTERN, k);
		check_all(middle, len, PATTERN, k + 1);
		check_all(last, len, PATTERN, k + 2);

		/* Split it, in the way this run or round picks */
		if ((k + getpid()) & 1) {
			MUST(!madvise(middle, len, MADV_DONTNEED));
			check_all(middle, len, ZERO, 0);
		} else {
			check_read_only(middle, len, k + 1);
		}
		check_all(first, len, PATTERN, k);

		pid = fork();
		if (!pid) {
			write_pattern(last, len, ~k);
			_exit(0);
		}
		MUST(waitpid(pid, &status, 0) == pid && !status);
		check_all(last, len, PATTERN, k + 2);

		MUST(!madvise(huge, HUGE_PG, MADV_DONTNEED));
		check_all(first, len, ZERO, 0);
		MUST(!madvise(huge, HUGE_PG, MADV_DONTNEED));
	}
	stop_checkers();
	munmap(map, 2 * HUGE_PG);
	printf("huge: %ld rounds, %ld with a huge page\n", k, got);
	skipped += !got;
}

enum { FORK_PAGES = 24 };

static void expect(char *m, size_t page, uint64_t want)
{
	for (size_t off = 0; off < PG; off += QUARTER) {
		uint64_t got = get(m + page * PG + off);

		if (got != want)
			DIE("pid %d page %zu: %#lx, not %#lx", getpid(), page,
			    got, want);
	}
}

static void set_page(char *m, size_t page, uint64_t v)
{
	for (size_t off = 0; off < PG; off += QUARTER)
		put(m + page * PG + off, v);
}

static void forker(int cpu)
{
	char *m = mmap(NULL, FORK_PAGES * PG, RW, ANON, -1, 0);
	double end = now() + seconds;

	pin(cpu);
	MUST(m != MAP_FAILED);
	for (uint64_t gen = (uint64_t)getpid() << 32; now() < end; gen++) {
		int status;
		pid_t pid;

		for (size_t p = 0; p < FORK_PAGES; p++)
			set_page(m, p, gen + p);
		pid = fork();
		MUST(pid >= 0);
		if (!pid) {
			for (size_t p = 0; p < FORK_PAGES; p++)
				expect(m, p, gen + p);
			for (size_t p = 0; p < FORK_PAGES; p += 2)
				set_page(m, p, ~gen);
			for (size_t p = 0; p < FORK_PAGES; p++)
				expect(m, p, p & 1 ? gen + p : ~gen);
			_exit(0);
		}
		for (size_t p = 1; p < FORK_PAGES; p += 3)
			set_page(m, p, gen * 3);
		MUST(waitpid(pid, &status, 0) == pid && !status);
		for (size_t p = 0; p < FORK_PAGES; p++)
			expect(m, p, p % 3 == 1 ? gen * 3 : gen + p);
	}
	_exit(0);
}

/* Processes never see each other's private pages, with ASIDs reused */
static void test_fork(void)
{
	pid_t pids[2 * MAX_CPUS];

	for (int i = 0; i < 2 * ncpus; i++) {
		pids[i] = fork();
		MUST(pids[i] >= 0);
		if (!pids[i])
			forker(i);
	}
	for (int i = 0; i < 2 * ncpus; i++) {
		int status;

		MUST(waitpid(pids[i], &status, 0) == pids[i] && !status);
	}
	puts("fork: ok");
}

/* A file written through memory reads back the same, across writeback */
static void test_file(void)
{
	char name[] = "./mm.XXXXXX";
	size_t len = 128 * PG;
	int fd = mkstemp(name);
	double end = now() + seconds;
	char *m, *copy = malloc(len);
	long k;

	MUST(fd >= 0 && !unlink(name) && !ftruncate(fd, len) && copy);
	m = mmap(NULL, len, RW, MAP_SHARED, fd, 0);
	MUST(m != MAP_FAILED);
	for (k = 0; now() < end; k++) {
		size_t first = k % (QUARTER / 8) * 8;

		for (size_t off = first; off < len; off += QUARTER)
			put(m + off, pattern(k, off));
		if (k % 4 == 0)
			MUST(!fsync(fd));
		if (k % 8 == 1) {
			MUST(!msync(m, len, MS_SYNC));
			MUST(!madvise(m, len, MADV_DONTNEED));
			posix_fadvise(fd, 0, 0, POSIX_FADV_DONTNEED);
		}
		MUST(pread(fd, copy, len, 0) == (ssize_t)len);
		for (size_t off = first; off < len; off += QUARTER)
			if (get(copy + off) != pattern(k, off) ||
			    get(m + off) != pattern(k, off))
				DIE("round %ld offset %#zx", k, off);
	}
	munmap(m, len);
	free(copy);
	close(fd);
	printf("file: %ld rounds\n", k);
}

int main(int argc, char **argv)
{
	struct sigaction act = {
		.sa_sigaction = on_fault,
		.sa_flags = SA_SIGINFO | SA_NODEFER,
	};

	ncpus = sysconf(_SC_NPROCESSORS_ONLN);
	seconds = argc > 1 ? atof(argv[1]) : 5;
	MUST(ncpus <= MAX_CPUS && sysconf(_SC_PAGESIZE) == PG);
	setvbuf(stdout, NULL, _IOLBF, 0);
	sigaction(SIGSEGV, &act, NULL);
	sigaction(SIGBUS, &act, NULL);
	sigaction(SIGILL, &act, NULL);

	for (const char *t = argc > 2 ? argv[2] : "rcdtfm"; *t; t++) {
		switch (*t) {
		case 'r':
			test_remap();
			break;
		case 'c':
			test_cold();
			break;
		case 'd':
			test_dontneed();
			break;
		case 't':
			test_huge();
			break;
		case 'f':
			test_fork();
			break;
		case 'm':
			test_file();
			break;
		default:
			DIE("no test '%c'", *t);
		}
	}
	puts(skipped ? "OK, but SKIPPED the huge page: none to be had" :
	     "ALL OK");
	return skipped ? 77 : 0;
}
