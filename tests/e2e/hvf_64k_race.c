// SPDX-License-Identifier: GPL-2.0
/*
 * Races between filling the entries of a page and changing the page, for a
 * 64K-page guest on a Mac (docs/HVF_64K.md).  Threads read and write a few
 * pages as fast as they can while others change the mappings.  There are more
 * threads than CPUs, so that fills get cut in half.
 *
 *	gcc -O2 -pthread -o race hvf_64k_race.c && ./race [SECONDS_PER_TEST]
 *
 * It works with any page size.  In the last test a guest with 64K pages has
 * up to 1 GB of page tables waiting to be freed.
 */
#define _GNU_SOURCE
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

#define N 8
#define RW (PROT_READ | PROT_WRITE)
#define DIE(...) do { printf("FAIL %s:%d ", __func__, __LINE__); printf(__VA_ARGS__); puts(""); fflush(stdout); _exit(1); } while (0)

static unsigned long PG;
static char *area;
static _Atomic int stop;
static _Atomic uint64_t gen[N];		/* no reader may see less than this */
static _Atomic int writable[N];		/* 0 for certain: a write has to fault */
static _Atomic unsigned long reads, faults, changes;
static __thread sigjmp_buf env;
static __thread volatile sig_atomic_t armed;

static void segv(int sig, siginfo_t *si, void *c)
{
	if (!armed)
		DIE("signal %d at %p", sig, si->si_addr);
	siglongjmp(env, 1);
}

static double now(void)
{
	struct timespec t;

	clock_gettime(CLOCK_MONOTONIC, &t);
	return t.tv_sec + t.tv_nsec / 1e9;
}

/* Every page holds its generation in each quarter */
static void *reader(void *arg)
{
	unsigned seed = (uintptr_t)arg;

	while (!stop) {
		int p = rand_r(&seed) % N, q = rand_r(&seed) % 4;
		_Atomic uint64_t *w = (void *)(area + p * PG + q * PG / 4);
		uint64_t least = gen[p], v;

		armed = 1;
		if (sigsetjmp(env, 1)) {
			faults++;
			armed = 0;
			continue;
		}
		v = *w;
		armed = 0;
		if (v < least)
			DIE("page %d quarter %d: %lu, but %lu was there before", p, q, v, least);
		reads++;
	}
	return NULL;
}

static void put(char *m, uint64_t v)
{
	for (int q = 0; q < 4; q++)
		*(_Atomic uint64_t *)(m + q * PG / 4) = v;
}

/* mprotect and back, unmap and map again, with a new generation in new memory */
static void *remapper(void *arg)
{
	unsigned seed = (uintptr_t)arg * 77;
	int p = (uintptr_t)arg % N;
	char *m = area + p * PG;

	for (uint64_t g = gen[p] + 1; !stop; g++, changes++) {
		char *n = mmap(NULL, PG, RW, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);

		put(n, g);
		switch (rand_r(&seed) % 3) {
		case 0:
			mprotect(m, PG, PROT_NONE);
			break;
		case 1:
			/* no hole, which another thread's mapping could take */
			mmap(m, PG, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED, -1, 0);
			break;
		}
		if (mremap(n, PG, PG, MREMAP_MAYMOVE | MREMAP_FIXED, m) != m)
			DIE("mremap: %m");
		gen[p] = g;
		if (rand_r(&seed) % 4 == 0)
			sched_yield();
	}
	return NULL;
}

/* A page that has gone read-only must not take a write */
static void *writer(void *arg)
{
	unsigned seed = (uintptr_t)arg * 13;

	while (!stop) {
		int p = rand_r(&seed) % N, q = rand_r(&seed) % 4;
		_Atomic uint64_t *w = (void *)(area + p * PG + q * PG / 4 + 64);
		uint64_t at = gen[p];
		int ok = writable[p];

		armed = 1;
		if (sigsetjmp(env, 1)) {
			faults++;
			armed = 0;
			continue;
		}
		(*w)++;
		armed = 0;
		if (!ok && gen[p] == at && !writable[p])
			DIE("page %d took a write while read-only", p);
		reads++;
	}
	return NULL;
}

static void *protector(void *arg)
{
	int p = (uintptr_t)arg % N;
	char *m = area + p * PG;

	for (; !stop; changes++) {
		mprotect(m, PG, PROT_READ);
		writable[p] = 0;
		for (int i = 0; i < 300; i++)
			__asm__ volatile("yield");
		uint64_t before = *(volatile uint64_t *)(m + 64);
		for (int i = 0; i < 300; i++)
			__asm__ volatile("yield");
		if (*(volatile uint64_t *)(m + 64) != before)
			DIE("page %d changed while read-only", p);
		writable[p] = 1;
		gen[p]++;
		mprotect(m, PG, RW);
	}
	return NULL;
}

/*
 * The kernel changes nothing above while a fault is being handled.  In the
 * next two tests it does: they hold the lock that faults hold too.
 */

/* Throw the page away and write a new one.  Until then it reads as 0 */
static _Atomic uint64_t begun[N], thrown[N];

static void *discarder(void *arg)
{
	int p = (uintptr_t)arg % N;
	char *m = area + p * PG;

	for (uint64_t g = gen[p] + 1; !stop; g++, changes++) {
		begun[p] = g;
		if (madvise(m, PG, MADV_DONTNEED))
			DIE("madvise: %m");
		thrown[p] = g;
		put(m, g);
		gen[p] = g;
	}
	return NULL;
}

static void *discard_reader(void *arg)
{
	unsigned seed = (uintptr_t)arg;

	while (!stop) {
		int p = rand_r(&seed) % N, q = rand_r(&seed) % 4;
		uint64_t old = thrown[p], written = gen[p];
		uint64_t v = *(_Atomic uint64_t *)(area + p * PG + q * PG / 4);

		if (v && v < old)
			DIE("page %d quarter %d: %lu, after %lu was thrown away", p, q, v, old - 1);
		if (!v && begun[p] == written)
			DIE("page %d quarter %d: 0, but %lu was written", p, q, written);
		reads++;
	}
	return NULL;
}

/* Copy on write by one thread while others read the page */
static void *sharer(void *arg)
{
	int p = (uintptr_t)arg;

	if (p == N) {
		while (!stop) {
			pid_t c = fork();

			if (!c) {
				usleep(200);
				_exit(0);
			}
			waitpid(c, NULL, 0);
			changes++;
		}
		return NULL;
	}
	for (uint64_t g = gen[p] + 1; !stop; g++) {
		put(area + p * PG, g);
		gen[p] = g;
		for (int i = 0; i < 100; i++)
			__asm__ volatile("yield");
	}
	return NULL;
}

/* Copy on write from many processes: nobody may see another's */
static void cow(double secs)
{
	int cpus = sysconf(_SC_NPROCESSORS_ONLN);
	pid_t pid[64];

	for (int i = 0; i < cpus; i++) {
		if ((pid[i] = fork()))
			continue;
		double end = now() + secs;
		uint64_t mine = (uint64_t)(i + 1) << 32;

		for (; now() < end; mine++) {
			for (int p = 0; p < N; p++)
				put(area + p * PG, mine + p);
			pid_t c = fork();

			if (!c) {
				for (int p = 0; p < N; p++)
					for (int q = 0; q < 4; q++)
						if (*(uint64_t *)(area + p * PG + q * PG / 4) != mine + p)
							_exit(1);
				for (int p = 0; p < N; p++)
					put(area + p * PG, ~mine);
				_exit(0);
			}
			for (int p = 0; p < N; p += 2)
				put(area + p * PG, mine + p + 1000);
			int st;

			waitpid(c, &st, 0);
			if (st)
				DIE("a child saw another's page (%x)", st);
			for (int p = 0; p < N; p++)
				for (int q = 0; q < 4; q++)
					if (*(uint64_t *)(area + p * PG + q * PG / 4) != mine + p + (p % 2 ? 0 : 1000))
						DIE("a parent saw another's page");
		}
		_exit(0);
	}
	for (int i = 0; i < cpus; i++) {
		int st;

		waitpid(pid[i], &st, 0);
		if (st)
			DIE("a process failed (%x)", st);
	}
}

static void run(const char *name, void *(*look)(void *), int nl, void *(*change)(void *), int nc, double secs)
{
	pthread_t t[256];
	int n = 0;

	stop = 0;
	reads = faults = changes = 0;
	mmap(area, N * PG, RW, MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED, -1, 0);
	for (int p = 0; p < N; p++) {
		gen[p] = 1;
		writable[p] = 1;
		begun[p] = 1;
		thrown[p] = 1;
		put(area + p * PG, 1);
	}
	for (int i = 0; i < nc; i++)
		pthread_create(&t[n++], NULL, change, (void *)(uintptr_t)i);
	for (int i = 0; i < nl; i++)
		pthread_create(&t[n++], NULL, look, (void *)(uintptr_t)(i + 100));
	usleep(secs * 1e6);
	stop = 1;
	while (n)
		pthread_join(t[--n], NULL);
	printf("%-8s ok: %lu accesses, %lu faults, %lu changes\n", name, reads, faults, changes);
	fflush(stdout);
}

int main(int argc, char **argv)
{
	double secs = argc > 1 ? atof(argv[1]) : 5;
	int cpus = sysconf(_SC_NPROCESSORS_ONLN);
	struct sigaction sa = { .sa_sigaction = segv, .sa_flags = SA_SIGINFO | SA_NODEFER };

	sigaction(SIGSEGV, &sa, NULL);
	sigaction(SIGBUS, &sa, NULL);
	PG = sysconf(_SC_PAGESIZE);
	area = mmap(NULL, N * PG, RW, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	run("remap", reader, cpus * 2, remapper, N, secs);
	run("protect", writer, cpus * 2, protector, N, secs);
	run("discard", discard_reader, cpus * 2, discarder, N, secs);
	run("share", reader, cpus * 2, sharer, N + 1, secs);
	double a = now();
	cow(secs);
	printf("cow      ok: %.1f s\n", now() - a);
	return 0;
}
